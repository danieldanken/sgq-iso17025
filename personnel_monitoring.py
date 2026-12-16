"""Supervisão, monitoramento, conferência de requisitos e eficácia, com histórico aditivo."""
from datetime import date, timedelta
from hashlib import sha256
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from .database import get_db
from .models import User
from .personnel_models import LaboratoryPerson, CompetencyActivity, PersonnelActivityPlan, PersonnelQualification
from .personnel_workflow_models import PersonnelSupervisor, PersonnelEvaluation
from .personnel_workflow import is_manager, assignment
from .personnel_requirements import FIELDS, split_requirements
from .personnel_monitoring_models import CompetencyFollowup as Followup, TrainingEffectivenessReview as Review
from .training_center_models import TrainingEvent, TrainingEventScope
from .personnel_numbering import excluded_training_ids

KINDS={'supervision':'Supervisão','monitoring':'Monitoramento','reassessment':'Reavaliação programada','requirement':'Conferência de requisito'}
OUTCOMES={'planned':'Programado','satisfactory':'Satisfatório','attention':'Requer ação','met':'Atendido','not_met':'Não atendido','na':'Não aplicável','cancelled':'Cancelado'}
EFFECT={'effective':'Eficaz','ineffective':'Não eficaz','partial':'Parcialmente eficaz'}

def clean(value, label, limit=3000, required=True):
    v=(value or '').strip()
    if (required and not v) or len(v)>limit:raise HTTPException(400,f'{label}: preenchimento inválido')
    return v

def parse_date(value, future=False):
    try:d=date.fromisoformat(value)
    except (TypeError,ValueError):raise HTTPException(400,'Data inválida')
    if not future and d>date.today():raise HTTPException(400,'Data futura não permitida para realização')
    return d

def visible_people(db,user,has):
    if not has(db,user,'personnel'):raise HTTPException(403,'Módulo não autorizado')
    q=db.query(LaboratoryPerson).filter_by(org_id=user.org_id)
    if is_manager(db,user,has):return q.order_by(LaboratoryPerson.name).all()
    ids={r.person_id for r in db.query(PersonnelSupervisor).filter_by(org_id=user.org_id,user_id=user.id,active=True).all()}
    return [p for p in q.filter_by(active=True).order_by(LaboratoryPerson.name).all() if p.linked_user_id==user.id or p.id in ids]

def qualification_alerts(db,oid,pids):
    return db.query(PersonnelQualification).filter(PersonnelQualification.org_id==oid,PersonnelQualification.person_id.in_(pids),PersonnelQualification.withdrawn_at.is_(None),PersonnelQualification.expires_on.is_not(None),PersonnelQualification.expires_on<=date.today()+timedelta(days=30)).order_by(PersonnelQualification.expires_on).all()

def effectiveness_rows(db,oid):
    events=db.query(TrainingEvent,TrainingEventScope).join(TrainingEventScope,TrainingEventScope.event_id==TrainingEvent.id).filter(TrainingEvent.org_id==oid,TrainingEventScope.org_id==oid,TrainingEventScope.effectiveness=='planned',TrainingEvent.id.notin_(excluded_training_ids(db,oid))).order_by(TrainingEventScope.effectiveness_due).all()
    latest={}
    for r in db.query(Review).filter_by(org_id=oid).order_by(Review.id.desc()).all():latest.setdefault(r.event_id,r)
    return [(e,s,latest.get(e.id)) for e,s in events]

def dashboard_tasks(db,user,has,my_tasks,team_tasks):
    people=visible_people(db,user,has);ids=[p.id for p in people if p.active];oid=user.org_id
    rows=db.query(Followup).filter_by(org_id=oid).filter(Followup.person_id.in_(ids)).all();closed={r.plan_id for r in rows if r.plan_id}
    active_pairs={(p.person_id,p.activity_id) for p in db.query(PersonnelActivityPlan).filter_by(org_id=oid,active=True).all()};active_acts={a.id for a in db.query(CompetencyActivity).filter_by(org_id=oid,active=True).all()}
    pending=[r for r in rows if r.outcome=='planned' and r.id not in closed and (r.person_id,r.activity_id) in active_pairs and r.activity_id in active_acts and r.event_date<=date.today()+timedelta(days=30)]
    def add(queue,title,items,href,urgent):
        if items:queue.append(dict(title=title,detail=f'{len(items)} item(ns) a acompanhar',href=href,module='Pessoal',count=len(items),urgent=urgent))
    mine=[r for r in pending if r.responsible_id==user.id and assignment(db,user,r.person_id) and not any(p.id==r.person_id and p.linked_user_id==user.id for p in people)]
    add(my_tasks,'Realizar acompanhamentos programados',mine,'/personnel-monitoring',any(r.event_date<date.today() for r in mine))
    if is_manager(db,user,has):
        other=[r for r in pending if r not in mine];add(team_tasks,'Acompanhar supervisão e monitoramento',other,'/personnel-monitoring',any(r.event_date<date.today() for r in other))
        latest={}
        for r in sorted(rows,key=lambda r:r.id,reverse=True):
            if r.outcome in ('satisfactory','attention') and (r.person_id,r.activity_id) in active_pairs and r.activity_id in active_acts:latest.setdefault((r.person_id,r.activity_id,r.kind),r)
        attention=[r for r in latest.values() if r.outcome=='attention'];add(team_tasks,'Revisar resultados de acompanhamento',attention,'/personnel-monitoring',True)
        quals=qualification_alerts(db,oid,ids);add(team_tasks,'Verificar validades das qualificações',quals,'/personnel-monitoring?tab=validity',any(q.expires_on<date.today() for q in quals))
        eff=[(e,s,r) for e,s,r in effectiveness_rows(db,oid) if (not r and s.effectiveness_due and s.effectiveness_due<=date.today()+timedelta(days=30)) or (r and r.outcome!='effective')];add(team_tasks,'Acompanhar eficácia dos treinamentos',eff,'/personnel-monitoring?tab=effectiveness',any((r and r.outcome!='effective') or (s.effectiveness_due and s.effectiveness_due<date.today()) for e,s,r in eff))

def register_monitoring_routes(app,require_user,ctx,render,has,log):
    def person_activity(db,user,pid,aid):
        p=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=pid,active=True).first()
        a=db.query(CompetencyActivity).filter_by(org_id=user.org_id,id=aid,active=True).first()
        pl=db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,person_id=pid,activity_id=aid,active=True).first()
        if not p or not a or not pl:raise HTTPException(404,'Atribuição ativa não localizada')
        return p,a
    def supervisor(db,user,p):
        return bool(has(db,user,'personnel') and assignment(db,user,p.id) and p.linked_user_id!=user.id)
    @app.get('/personnel-monitoring',response_class=HTMLResponse)
    def center(request:Request,person_id:int|None=None,activity_id:int|None=None,tab:str='followup',db:Session=Depends(get_db),user:User=Depends(require_user)):
        people=visible_people(db,user,has);manager=is_manager(db,user,has);oid=user.org_id
        if person_id is not None:
            people=[p for p in people if p.id==person_id]
            if not people:raise HTTPException(404,'Colaborador não localizado')
        if tab not in ('followup','requirements','validity','effectiveness'):tab='followup'
        if tab in ('validity','effectiveness') and not manager:raise HTTPException(403)
        pmap={p.id:p for p in people};amap={a.id:a for a in db.query(CompetencyActivity).filter_by(org_id=oid).all()}
        plans=db.query(PersonnelActivityPlan).filter_by(org_id=oid,active=True).filter(PersonnelActivityPlan.person_id.in_(pmap)).all()
        pairs=[(pmap[r.person_id],amap[r.activity_id]) for r in plans if r.activity_id in amap and pmap[r.person_id].active and amap[r.activity_id].active]
        rows=db.query(Followup).filter_by(org_id=oid).filter(Followup.person_id.in_(pmap)).order_by(Followup.created_at.desc(),Followup.id.desc()).all()
        closed={r.plan_id:r for r in rows if r.plan_id};pselected=pmap.get(person_id);aselected=amap.get(activity_id) if any(p.id==person_id and a.id==activity_id for p,a in pairs) else None
        allowed=bool(pselected and aselected and pselected.linked_user_id!=user.id and (manager or supervisor(db,user,pselected)))
        can_perform=bool(pselected and aselected and supervisor(db,user,pselected))
        qualified=[];responsibles=[];reqs=[];reviews={}
        if pselected and aselected:
            reqs=[(k,label,v) for k,label in FIELDS if (v:=split_requirements(aselected.requirements).get(k))]
            for r in rows:
                if r.kind=='requirement' and r.activity_id==aselected.id:reviews.setdefault(r.requirement_key,r)
            qualified=db.query(PersonnelQualification).filter_by(org_id=oid,person_id=pselected.id,withdrawn_at=None).order_by(PersonnelQualification.title).all()
            if manager:
                ids=[r.user_id for r in db.query(PersonnelSupervisor).filter_by(org_id=oid,person_id=pselected.id,active=True).all()]
                responsibles=[u for u in db.query(User).filter(User.org_id==oid,User.active.is_(True),User.id.in_(ids)).all() if u.id!=pselected.linked_user_id and has(db,u,'personnel')]
        users={u.id:u.name for u in db.query(User).filter_by(org_id=oid).all()}
        quals=qualification_alerts(db,oid,[p.id for p in people if p.active]) if manager else []
        monitor_dashboard={'programs':[],'results':[]}
        open_rows=[]
        if manager and tab=='followup':
            active_pairs={(p.id,a.id) for p,a in pairs}
            open_rows=[r for r in rows if r.outcome=='planned' and r.id not in closed and (r.person_id,r.activity_id) in active_pairs]
            open_rows.sort(key=lambda r:(r.event_date,r.id))
            latest={}
            for r in rows:
                if r.kind!='requirement' and r.outcome in ('satisfactory','attention') and (r.person_id,r.activity_id) in active_pairs:
                    latest.setdefault((r.person_id,r.activity_id,r.kind),r)
            today=date.today()
            monitor_dashboard={'programs':[('Vencidas',sum(r.event_date<today for r in open_rows),'bad',None),('Hoje a 30 dias',sum(today<=r.event_date<=today+timedelta(days=30) for r in open_rows),'warn',None),('Após 30 dias',sum(r.event_date>today+timedelta(days=30) for r in open_rows),'blue',None)],'results':[('Satisfatório',sum(r.outcome=='satisfactory' for r in latest.values()),'good',None),('Requer ação',sum(r.outcome=='attention' for r in latest.values()),'bad',None)]}
        return render('personnel_monitoring.html',ctx(request,db,monitor_dashboard=monitor_dashboard,open_rows=open_rows,tab=tab,manager=manager,pmap=pmap,amap=amap,pairs=pairs,rows=rows,closed=closed,selected=pselected,activity=aselected,allowed=allowed,can_perform=can_perform,responsibles=responsibles,qualified=qualified if manager or (pselected and pselected.linked_user_id==user.id) else [],can_view_qualification_names=bool(manager or (pselected and pselected.linked_user_id==user.id)),qualified_map={q.id:q for q in qualified},requirements_hash=sha256(aselected.requirements.encode()).hexdigest() if aselected else "",reqs=reqs,reviews=reviews,users=users,quals=quals,eff=effectiveness_rows(db,oid) if tab=='effectiveness' else [],kinds=KINDS,outcomes=OUTCOMES,effects=EFFECT,fields=dict(FIELDS)))
    @app.post('/personnel-monitoring')
    def save(request:Request,person_id:int=Form(...),activity_id:int=Form(...),kind:str=Form(...),operation:str=Form(...),event_date:str=Form(...),method:str=Form(...),findings:str=Form(''),outcome:str=Form(''),evidence_reference:str=Form(''),responsible_id:int|None=Form(None),plan_id:int|None=Form(None),requirement_key:str=Form(''),requirements_hash:str=Form(''),qualification_id:int|None=Form(None),db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not has(db,user,'personnel'):raise HTTPException(403)
        p,a=person_activity(db,user,person_id,activity_id);manager=is_manager(db,user,has);performed=supervisor(db,user,p)
        if kind not in KINDS or operation not in ('plan','record','cancel'):raise HTTPException(400,'Operação inválida')
        if plan_id and operation=='plan':raise HTTPException(400,'Programação não pode encerrar outra programação')
        method=clean(method,'Método / objetivo');findings=clean(findings,'Resultado / justificativa',required=operation!='plan');evidence=clean(evidence_reference,'Evidência',required=False)
        plan=None;qualified=None
        if plan_id:
            plan=db.query(Followup).filter_by(org_id=user.org_id,id=plan_id,person_id=p.id,activity_id=a.id,outcome='planned').first()
            if not plan or plan.kind!=kind:raise HTTPException(404,'Programação não localizada')
            if db.query(Followup).filter_by(org_id=user.org_id,plan_id=plan.id).first():raise HTTPException(409,'Programação já encerrada')
        d=parse_date(event_date,operation=='plan')
        if plan and operation=='record' and d<plan.created_at.date():raise HTTPException(400,'Realização anterior ao registro da programação')
        if operation=='plan':
            if not manager:raise HTTPException(403)
            if plan or kind=='requirement' or d<date.today():raise HTTPException(400,'Programação inválida')
            responsible=db.query(User).filter_by(org_id=user.org_id,id=responsible_id,active=True).first()
            if not responsible or responsible.deleted_at is not None or not supervisor(db,responsible,p) or (kind=='reassessment' and not assignment(db,responsible,p.id).can_assess):raise HTTPException(400,'Responsável deve estar designado e ter acesso ao módulo')
            outcome='planned';rid=responsible.id
        elif operation=='cancel':
            if not manager:raise HTTPException(403)
            if not plan:raise HTTPException(400,'Informe a programação')
            outcome='cancelled';rid=plan.responsible_id
        else:
            if kind=='requirement':
                if not (manager or performed) or p.linked_user_id==user.id:raise HTTPException(403)
                if requirements_hash!=sha256(a.requirements.encode()).hexdigest():raise HTTPException(409,'Requisitos alterados; atualize a consulta')
                if plan or outcome not in ('met','not_met','na') or not split_requirements(a.requirements).get(requirement_key):raise HTTPException(400,'Conferência inválida')
                if qualification_id:
                    if not manager:raise HTTPException(403,"Vínculo de qualificações restrito à gestão")
                    qualified=db.query(PersonnelQualification).filter_by(org_id=user.org_id,person_id=p.id,id=qualification_id,withdrawn_at=None).first()
                    if not qualified:raise HTTPException(400,'Qualificação não localizada ou retirada')
                    if outcome=='met' and qualified.expires_on and qualified.expires_on<date.today():raise HTTPException(400,'Qualificação vencida não pode comprovar atendimento atual')
                if outcome=='met' and not (qualified or evidence):raise HTTPException(400,'Informe evidência de atendimento')
            else:
                if not performed or (plan and plan.responsible_id!=user.id):raise HTTPException(403,'Somente responsável designado pode registrar realização')
                if kind=='reassessment':
                    if not plan:raise HTTPException(400,'Selecione uma reavaliação programada')
                    if not assignment(db,user,p.id).can_assess:raise HTTPException(403,'Avaliador não designado')
                    ev=db.query(PersonnelEvaluation).filter_by(org_id=user.org_id,person_id=p.id,activity_id=a.id,evaluator_id=user.id).order_by(PersonnelEvaluation.id.desc()).first()
                    from .personnel_authorizations import evaluation_is_current
                    if not ev or ev.created_at<plan.created_at or ev.evaluated_on!=d or not evaluation_is_current(db,user.org_id,a.id,ev,p.id):raise HTTPException(400,'Registre primeiro a reavaliação formal na ficha, com a mesma data e responsável')
                    outcome='satisfactory' if ev.outcome=='demonstrated' else 'attention';evidence=f'Avaliação formal #{ev.id} — '+evidence
                if outcome not in ('satisfactory','attention') or not evidence:raise HTTPException(400,'Informe conclusão e referência da evidência')
            rid=user.id
        row=Followup(org_id=user.org_id,person_id=p.id,activity_id=a.id,kind=kind,event_date=d,responsible_id=rid,recorded_by_id=user.id,method=method,findings=findings,outcome=outcome,evidence_reference=evidence,qualification_id=qualified.id if qualified else None,requirements_snapshot=a.requirements,requirement_key=requirement_key if kind=='requirement' else None,plan_id=plan.id if plan else None)
        try:
            db.add(row);db.flush();log(db,user.org_id,user.id,'Acompanhamento de competência registrado','competency_followup',row.id,f'{kind}; {outcome}; pessoa {p.id}; atividade {a.id}');db.commit()
        except IntegrityError:db.rollback();raise HTTPException(409,'Registro conflitante; atualize a consulta')
        return RedirectResponse(f'/personnel-monitoring?person_id={p.id}&activity_id={a.id}&tab='+('requirements' if kind=='requirement' else 'followup'),303)
    @app.post('/trainings/{event_id}/effectiveness')
    def effect(event_id:int,request:Request,reviewed_on:str=Form(...),outcome:str=Form(...),method:str=Form(...),findings:str=Form(...),evidence_reference:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not is_manager(db,user,has):raise HTTPException(403)
        e=db.query(TrainingEvent).filter_by(org_id=user.org_id,id=event_id).filter(TrainingEvent.id.notin_(excluded_training_ids(db,user.org_id))).first();s=db.query(TrainingEventScope).filter_by(org_id=user.org_id,event_id=event_id,effectiveness='planned').first()
        if not e or not s:raise HTTPException(404,'Avaliação posterior não programada')
        d=parse_date(reviewed_on)
        if d<e.event_date or outcome not in EFFECT:raise HTTPException(400,'Data ou conclusão inválida')
        r=Review(org_id=user.org_id,event_id=e.id,reviewed_on=d,outcome=outcome,method=clean(method,'Método'),findings=clean(findings,'Resultado'),evidence_reference=clean(evidence_reference,'Evidência'),recorded_by_id=user.id);db.add(r);db.flush();log(db,user.org_id,user.id,'Eficácia de treinamento avaliada','training_effectiveness',r.id,f'Evento {e.id}; {outcome}');db.commit()
        return RedirectResponse(f'/trainings/{e.id}',303)
