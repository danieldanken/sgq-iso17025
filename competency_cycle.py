""".40 — fluxo integrado e agenda derivada; nenhum acompanhamento é inventado.
A matriz segue usando avaliações, participações e autorizações oficiais da .39.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta
from uuid import uuid4, UUID
import json
from fastapi import Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from .database import get_db
from .models import User, Document, DocumentRevision, EvidenceRecord, EvidenceEvent, EvidenceRetentionPolicy, TrainingRequirement
from .personnel_models import LaboratoryPerson as Person, CompetencyActivity as Activity, PersonnelActivityPlan as Plan, PersonnelActivityDocument as Link, CompetencyActivityRevision, PersonnelStatusEvent
from .personnel_workflow_models import PersonnelEvaluation, PersonnelSupervisor, PersonnelTraining
from .personnel_authorization_models import PersonnelTechnicalAuthorization as Authorization
from .personnel_monitoring_models import CompetencyFollowup as Followup
from .training_center_models import TrainingEvent, TrainingEventScope, TrainingAttendance, TrainingRequirementCompletion
from .competency_cycle_models import CyclePolicy, RevisionImpact, CycleReceipt
from .personnel_workflow import is_manager, can_record_training, can_evaluate, assignment
from .personnel_function_evaluators import function_evaluation_scope
from .personnel_authorizations import authority_activity_ids, issue_authorization, latest_evaluation, evaluation_is_current, authorization_status, technical_revision_at
from .personnel_numbering import training_code, excluded_training_ids
from .services import add_months, user_can_access_document

KINDS={'supervision':'Supervisão','monitoring':'Monitoramento'}
METHODS={'pratica':'Avaliação prática','observacao':'Observação','entrevista':'Entrevista','documental':'Evidências documentais','outro':'Outro'}
RESULTS={'pending':'Não avaliado','demonstrated':'Apto','development_required':'Requer desenvolvimento','inapt':'Inapto'}

def txt(v,label,minimum=1,maximum=3000):
    v=(v or '').strip()
    if not minimum<=len(v)<=maximum:raise HTTPException(400,f'{label}: informe de {minimum} a {maximum} caracteres.')
    return v

def day(v):
    try:d=date.fromisoformat(v)
    except (TypeError,ValueError):raise HTTPException(400,'Data inválida.')
    if d>date.today():raise HTTPException(400,'Informe a data efetiva, não futura.')
    return d

def read_json(v):
    if len(v)>180000:raise HTTPException(400,'Seleção muito extensa.')
    try:r=json.loads(v)
    except (TypeError,ValueError):raise HTTPException(400,'Seleção inválida.')
    if not isinstance(r,list) or not 1<=len(r)<=300:raise HTTPException(400,'Selecione de 1 a 300 itens.')
    if any(not isinstance(x,dict) for x in r):raise HTTPException(400,'Item inválido.')
    return r

def int_id(v):
    if type(v) is not int or v<1 or v>2**63-1:raise HTTPException(400,'Identificador inválido.')
    return v

def check_user(db,user,has):
    if not user.active or user.deleted_at is not None or user.role not in ('master','manager','user') or not has(db,user,'personnel'):
        raise HTTPException(403,'Acesso à gestão de competências não autorizado.')

def policy(db,org):
    r=db.query(CyclePolicy).filter_by(org_id=org).order_by(CyclePolicy.id.desc()).first()
    return (r.supervision_months,r.monitoring_months) if r else (6,12)

def document_allowed(db,user,doc,has):
    return doc.org_id==user.org_id and doc.status=='active' and has(db,user,'documents') and user_can_access_document(db,user,doc)

def procedure(db,user,doc_id,has):
    doc=db.query(Document).filter_by(org_id=user.org_id,id=doc_id,status='active').first()
    if not doc or not document_allowed(db,user,doc,has):raise HTTPException(404,'Procedimento não disponível.')
    rev=db.query(DocumentRevision).filter_by(id=doc.current_revision_id,document_id=doc.id,status='published').first()
    if not rev:raise HTTPException(409,'Procedimento sem revisão vigente publicada.')
    acts=db.query(Activity).join(Link,Link.activity_id==Activity.id).filter(Activity.org_id==user.org_id,Activity.active.is_(True),Link.org_id==user.org_id,Link.document_id==doc.id).order_by(Activity.code).all()
    return doc,rev,acts

def pair_scope(db,user,has,people,acts):
    scope=function_evaluation_scope(db,user,has)
    granted=authority_activity_ids(db,user,has)
    grants={a.id:a.id in granted for a in acts}
    aid={a.id for a in acts};pid={p.id for p in people}
    plans=db.query(Plan).filter(Plan.org_id==user.org_id,Plan.active.is_(True),Plan.person_id.in_(pid),Plan.activity_id.in_(aid)).all()
    pairs=defaultdict(dict);pm={p.id:p for p in people}
    for pl in plans:
        p=pm[pl.person_id];a=pl.activity_id
        ev=can_evaluate(db,user,p,has) or a in scope.get(p.id,set())
        tr=can_record_training(db,user,p,has) or a in scope.get(p.id,set())
        au=grants[a] and p.linked_user_id!=user.id
        if ev or tr or au:pairs[p.id][a]={'evaluate':bool(ev),'train':bool(tr),'authorize':bool(au)}
    return dict(pairs)

def qualification_documents(db,user,has):
    if not user.active or user.deleted_at is not None or user.role not in ('master','manager','user') or not has(db,user,'personnel') or not has(db,user,'documents'):return []
    people=db.query(Person).filter_by(org_id=user.org_id,active=True).all()
    acts=db.query(Activity).filter_by(org_id=user.org_id,active=True).all()
    allowed={aid for pairs in pair_scope(db,user,has,people,acts).values() for aid,s in pairs.items() if s['train'] or s['evaluate']}
    if not allowed:return []
    docs=db.query(Document).join(Link,Link.document_id==Document.id).join(DocumentRevision,DocumentRevision.id==Document.current_revision_id).filter(Document.org_id==user.org_id,Link.org_id==user.org_id,Link.activity_id.in_(allowed),Document.status=='active',DocumentRevision.status=='published',DocumentRevision.document_id==Document.id).distinct().order_by(Document.code).all()
    return [d for d in docs if document_allowed(db,user,d,has)]

def receipt(db,user,token,kind):
    try:token=str(UUID(token))
    except (TypeError,ValueError):raise HTTPException(400,'Confirmação inválida; reabra a tela.')
    r=CycleReceipt(org_id=user.org_id,user_id=user.id,token=token,kind=kind)
    db.add(r)
    try:db.flush()
    except IntegrityError:db.rollback();raise HTTPException(409,'Operação já registrada. Atualize a consulta.')
    return r

def evidence(db,user,d,title,category,notes):
    r=EvidenceRecord(org_id=user.org_id,code='CYC-TMP-'+uuid4().hex[:20].upper(),title=title[:300],category=category,event_date=d,created_by_id=user.id,notes=notes[:3000]);db.add(r);db.flush()
    r.code=training_code(db,user.org_id) if category=='treinamento' else f'PES-COM-{r.id:07d}'
    retention=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category=category).first()
    if retention:
        r.retention_until=add_months(d,retention.months)
        db.add(EvidenceEvent(org_id=user.org_id,record_id=r.id,user_id=user.id,action='retention_policy_applied',details=f'Política #{retention.id} - {retention.months} meses'))
    db.add(EvidenceEvent(org_id=user.org_id,record_id=r.id,user_id=user.id,action='created',details='Registro integrado de qualificação .40'))
    return r

def queue_revision_impact(db,doc,rev,previous_id):
    """A publicação não conclui a análise de impacto nem muda datas."""
    if not previous_id or previous_id==rev.id:return
    acts=db.query(Activity).join(Link,Link.activity_id==Activity.id).filter(Activity.org_id==doc.org_id,Activity.active.is_(True),Link.org_id==doc.org_id,Link.document_id==doc.id).all()
    existing={r.activity_id for r in db.query(RevisionImpact).filter_by(org_id=doc.org_id,revision_id=rev.id).all()}
    for a in acts:
        if a.id not in existing:db.add(RevisionImpact(org_id=doc.org_id,revision_id=rev.id,activity_id=a.id,state='pending'))

def impacts(db,user,has):
    if not is_manager(db,user,has):return []
    rows=db.query(RevisionImpact,DocumentRevision,Document,Activity).join(DocumentRevision,DocumentRevision.id==RevisionImpact.revision_id).join(Document,Document.id==DocumentRevision.document_id).join(Activity,Activity.id==RevisionImpact.activity_id).filter(RevisionImpact.org_id==user.org_id,Document.org_id==user.org_id,Activity.org_id==user.org_id,Activity.active.is_(True),Document.status=='active',Document.current_revision_id==DocumentRevision.id,DocumentRevision.status=='published').order_by(Document.code,Activity.code).all()
    return [r for r in rows if document_allowed(db,user,r[2],has)]

def revision_updates(db,user,has):
    from .training_center_module import event_activity_map
    rows=[r for r in impacts(db,user,has) if r[0].state=='training']
    if not rows:return []
    org=user.org_id
    attendance=defaultdict(set)
    events=db.query(TrainingEvent).filter(TrainingEvent.org_id==org,TrainingEvent.id.notin_(excluded_training_ids(db,org))).all()
    amap=event_activity_map(db,org,events)
    scopes={s.event_id:json.loads(s.revision_ids) for s in db.query(TrainingEventScope).filter_by(org_id=org).all()}
    for e in events:
        for v in scopes.get(e.id,[e.document_revision_id] if e.document_revision_id else []):
            for a in amap.get(e.id,[]):
                attendance[(v,a)].add(e.id)
    attendees=defaultdict(set)
    for a in db.query(TrainingAttendance).filter_by(org_id=org).all():
        if a.person_id:attendees[a.event_id].add(a.person_id)
    active={p.id for p in db.query(Person).filter_by(org_id=org,active=True).all()}
    applicable=defaultdict(set)
    for p in db.query(Plan).filter_by(org_id=org,active=True).all():
        if p.person_id in active:applicable[p.activity_id].add(p.person_id)
    out=[]
    for r,rev,doc,a in rows:
        trained=set().union(*(attendees[e] for e in attendance[(rev.id,a.id)]))
        missing=applicable[a.id]-trained
        if missing:out.append(dict(doc=doc,rev=rev,a=a,count=len(missing)))
    return out

def followup_rows(db,user,has):
    """Agenda virtual: preserva datas, inclusive na atualização de código.
    Reemissão de autorização não posterga a agenda. Acompanhamento satisfatório
    efetivo é a única forma automática de avançar o relógio daquele controle.
    Planos manuais existentes mantêm prazo próprio; o mais cedo é mostrado.
    """
    org=user.org_id;today=date.today();intervals=dict(zip(KINDS,policy(db,org)))
    scope=function_evaluation_scope(db,user,has);mgr=is_manager(db,user,has)
    people={p.id:p for p in db.query(Person).filter_by(org_id=org,active=True).all()}
    acts={a.id:a for a in db.query(Activity).filter_by(org_id=org,active=True).all()}
    plans={(r.person_id,r.activity_id) for r in db.query(Plan).filter_by(org_id=org,active=True).all()}
    auths=defaultdict(list)
    for r in db.query(Authorization).filter_by(org_id=org).order_by(Authorization.issued_on,Authorization.id).all():auths[(r.person_id,r.activity_id)].append(r)
    follow=defaultdict(list);closed=set()
    for r in db.query(Followup).filter_by(org_id=org).order_by(Followup.event_date,Followup.id).all():
        follow[(r.person_id,r.activity_id,r.kind)].append(r)
        if r.plan_id:closed.add(r.plan_id)
    rows=[]
    for (pid,aid),history in auths.items():
        p=people.get(pid);a=acts.get(aid)
        if not p or not a or (pid,aid) not in plans:continue
        # Uma restrição por revisão/avaliação não apaga o ciclo; fica em revisão
        # enquanto a atividade continuar atribuída e houver autorização ativa.
        current=next((r for r in reversed(history) if r.status=='active'),None)
        if not current:continue
        may=bool(p.linked_user_id!=user.id and (can_evaluate(db,user,p,has) or assignment(db,user,p.id) or aid in scope.get(pid,set())))
        if not (mgr or may or p.linked_user_id==user.id):continue
        first=history[0].issued_on
        ev=latest_evaluation(db,org,pid,aid)
        state=authorization_status(current,ev,True,True,True,technical_changed_at=technical_revision_at(db,org,aid))
        if state=='valid' and not evaluation_is_current(db,org,aid,ev,pid):state='review_required'
        for kind,months in intervals.items():
            records=follow[(pid,aid,kind)]
            good=[r for r in records if r.outcome=='satisfactory' and first<=r.event_date<=today]
            last=good[-1].event_date if good else first
            due=add_months(last,months)
            manual=next((r for r in records if r.outcome=='planned' and r.id not in closed),None)
            if manual and manual.event_date<due:due=manual.event_date
            attention=next((r for r in reversed(records) if r.outcome in ('attention','satisfactory')),None)
            rows.append(dict(key=f'{pid}:{aid}:{kind}',p=p,a=a,kind=kind,due=due,last=last,first=first,can=may,manual=manual,attention=bool(attention and attention.outcome=='attention'),auth_state=state))
    return sorted(rows,key=lambda r:(r['due'],r['p'].name.casefold(),r['a'].code,r['kind']))

def dashboard_cycle(db,user,has,my_tasks,team_tasks):
    if not has(db,user,'personnel'):return
    rows=[r for r in followup_rows(db,user,has) if r['due']<=date.today()+timedelta(days=30) or r['attention']]
    # A agenda manual antiga já possui seu próprio painel. Não contar a mesma pendência duas vezes.
    rows=[r for r in rows if not r['manual'] or r['manual'].event_date>r['due'] or (r['can'] and r['manual'].responsible_id!=user.id) or (r['can'] and not assignment(db,user,r['p'].id))]
    for dest,subset,title in [(my_tasks,[r for r in rows if r['can']],'Meus acompanhamentos de competência'),(team_tasks,[r for r in rows if not r['can'] and is_manager(db,user,has)],'Acompanhamentos da equipe')]:
        if subset:dest.append(dict(title=title,detail=f'{len(subset)} acompanhamento(s)',href='/competency-cycle/followup',module='Pessoal',count=len(subset),urgent=any(r['due']<date.today() or r['attention'] for r in subset)))
    pending=[r for r in impacts(db,user,has) if r[0].state=='pending']
    if pending:team_tasks.append(dict(title='Analisar impacto de revisões nas competências',detail=f'{len(pending)} atividade(s)',href='/competency-cycle/impacts',module='Pessoal',count=len(pending),urgent=True))
    updates=revision_updates(db,user,has)
    if updates:team_tasks.append(dict(title='Atualizar competências após revisão',detail=f'{sum(x["count"] for x in updates)} vínculo(s)',href='/competency-cycle/impacts',module='Pessoal',count=sum(x['count'] for x in updates),urgent=True))


def register_cycle_routes(app,require_user,ctx,render,has,log):
    def docs_for(db,user):return qualification_documents(db,user,has)
    @app.get('/competency-cycle',response_class=HTMLResponse)
    def qualification(request:Request,document_id:int=0,saved:int=0,db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has);docs=docs_for(db,user);doc=rev=None;acts=[];people=[];pairs={};existing=defaultdict(dict)
        if document_id:
            if document_id not in {d.id for d in docs}:raise HTTPException(404,"Documento sem atividade no seu escopo de qualificação.")
            doc,rev,acts=procedure(db,user,document_id,has)
            people=db.query(Person).filter_by(org_id=user.org_id,active=True).order_by(Person.name).all();pairs=pair_scope(db,user,has,people,acts);allowed={aid for pp in pairs.values() for aid,s in pp.items() if s["train"] or s["evaluate"]};acts=[a for a in acts if a.id in allowed];pairs={pid:{aid:s for aid,s in pp.items() if aid in allowed and (s["train"] or s["evaluate"])} for pid,pp in pairs.items()};pairs={pid:pp for pid,pp in pairs.items() if pp};people=[p for p in people if p.id in pairs]
            from .training_center_module import central_participations_for_person,event_activity_map
            for p in people:
                rows=central_participations_for_person(db,user.org_id,p.id,activity_ids=set(pairs[p.id]));mapping=event_activity_map(db,user.org_id,[e for _,e in rows])
                for _,e in rows:
                    for aid in set(mapping.get(e.id,[]))&set(pairs[p.id]):existing[p.id].setdefault(aid,'Treinamento registrado em '+e.event_date.strftime('%d/%m/%Y'))
                for t in db.query(PersonnelTraining).filter_by(org_id=user.org_id,person_id=p.id).order_by(PersonnelTraining.completed_on.desc()).all():
                    if t.activity_id in pairs[p.id]:existing[p.id].setdefault(t.activity_id,'Treinamento anterior em '+t.completed_on.strftime('%d/%m/%Y'))
        rec=db.query(CycleReceipt).filter_by(org_id=user.org_id,user_id=user.id,id=saved,kind='qualification').first() if saved else None
        impact_pending={r.activity_id for r in db.query(RevisionImpact).filter_by(org_id=user.org_id,revision_id=rev.id,state='pending').all()} if rev else set()
        return render('competency_cycle.html',ctx(request,db,user=user,docs=docs,doc=doc,rev=rev,acts=acts,people=people,pairs=pairs,existing=existing,any_authority=any(x['authorize'] and x['evaluate'] for v in pairs.values() for x in v.values()),results=RESULTS,methods=METHODS,today=date.today(),token=str(uuid4()),saved=json.loads(rec.detail) if rec else None,impact_pending=impact_pending,can_complete=bool(user.role in ('master','manager') and has(db,user,'documents',manage=True))))

    @app.post('/competency-cycle')
    def qualify(request:Request,document_id:int=Form(...),revision_id:int=Form(...),activity_ids:list[int]=Form([]),rows_json:str=Form(...),event_date:str=Form(...),instructor:str=Form(''),training_details:str=Form(''),method:str=Form('pratica'),findings:str=Form(''),reason:str=Form(''),auto_authorize:bool=Form(False),record_training:bool=Form(False),complete_doc:bool=Form(False),confirmed:bool=Form(False),token:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has)
        if not confirmed:raise HTTPException(400,'Confirme a execução real e os resultados individuais.')
        doc,rev,acts=procedure(db,user,document_id,has)
        if rev.id!=revision_id:raise HTTPException(409,'A revisão mudou. Reabra a qualificação.')
        if db.query(RevisionImpact).filter_by(org_id=user.org_id,revision_id=rev.id,state='pending').filter(RevisionImpact.activity_id.in_(activity_ids)).first():raise HTTPException(409,'Analise primeiro o impacto da revisão nas atividades selecionadas.')
        ids=set(activity_ids);acts=[a for a in acts if a.id in ids]
        if not 1<=len(ids)<=30 or len(ids)!=len(activity_ids) or {a.id for a in acts}!=ids:raise HTTPException(400,'Selecione atividades vigentes do procedimento.')
        d=day(event_date)
        if rev.effective_date and d<rev.effective_date:raise HTTPException(400,'A data é anterior à vigência da revisão selecionada.')
        if rev.approval_date and d<rev.approval_date.date():raise HTTPException(400,'A data é anterior à publicação da revisão selecionada.')
        if record_training:instructor=txt(instructor,'Instrutor',2,200);training_details=txt(training_details,'Conteúdo e evidência do treinamento',12)
        if method not in METHODS:raise HTTPException(400,'Método inválido.')
        raw=read_json(rows_json);people=db.query(Person).filter_by(org_id=user.org_id,active=True).all();pm={p.id:p for p in people};scope=pair_scope(db,user,has,people,acts);am={a.id:a for a in acts};seen=set();participants=[];evaluations=[];used_accounts=set()
        for r in raw:
            pid=int_id(r.get('person_id'));p=pm.get(pid)
            if pid in seen or not p:raise HTTPException(400,'Participante inválido ou repetido.')
            seen.add(pid)
            if p.linked_user_id:
                account=db.query(User).filter_by(org_id=user.org_id,id=p.linked_user_id,active=True,deleted_at=None).first()
                if not account or account.id in used_accounts:raise HTTPException(409,'Conta do participante indisponível ou repetida.')
                used_accounts.add(account.id)
            pscope=scope.get(pid,{})
            if record_training:
                if not ids<=set(pscope) or any(not pscope[aid]['train'] for aid in ids):raise HTTPException(403,'Treinamento coletivo exige que todas as atividades selecionadas se apliquem a cada participante e estejam no seu escopo.')
                participants.append(p)
            notes=r.get('notes','');limits=r.get('limits','')
            if not isinstance(limits,str) or len(limits)>2000:raise HTTPException(400,'Limites da autorização inválidos.')
            if not isinstance(notes,str) or len(notes)>1000:raise HTTPException(400,'Observação individual inválida.')
            res=r.get('results',{})
            if not isinstance(res,dict) or set(res)!=set(map(str,ids)):raise HTTPException(400,'Informe a situação de cada atividade selecionada.')
            for key,out in res.items():
                aid=int(key)
                if not isinstance(out,str) or out not in RESULTS:raise HTTPException(400,'Resultado inválido.')
                if out=='pending':continue
                if not pscope.get(aid,{}).get('evaluate'):raise HTTPException(403,'Sem designação para avaliar esta atividade.')
                changed_at=technical_revision_at(db,user.org_id,aid)
                if changed_at and d<changed_at.date():raise HTTPException(409,'A data é anterior à última alteração técnica da atividade.')
                prior=latest_evaluation(db,user.org_id,pid,aid)
                if prior and prior.evaluated_on>d:raise HTTPException(409,'Já existe avaliação posterior para '+am[aid].code+'.')
                evaluations.append((p,am[aid],out,pscope[aid]['authorize'],notes.strip(),limits.strip()))
        if not participants and not evaluations:raise HTTPException(400,'Nenhum treinamento ou avaliação selecionado.')
        if evaluations:findings=txt(findings,'Evidências e conclusão da avaliação',15,4000)
        if auto_authorize and any(out=='demonstrated' and can for _,_,out,can,_,_ in evaluations):reason=txt(reason,'Justificativa da autorização',10,1500)
        if complete_doc and (not record_training or not (user.role in ('master','manager') and has(db,user,'documents',manage=True))):raise HTTPException(403,'Sem permissão para concluir a exigência documental.')
        try:
            recpt=receipt(db,user,token,'qualification');event=None;issued=0;pending=0
            if participants:
                rec=evidence(db,user,d,f'Treinamento: {doc.code} Rev. {rev.revision}','treinamento',f'Instrutor: {instructor}; {training_details}')
                event=TrainingEvent(org_id=user.org_id,title=f'{doc.code} Rev. {rev.revision} — {doc.title}'[:220],event_date=d,instructor=instructor,details=training_details,activity_id=acts[0].id,document_revision_id=rev.id,evidence_record_id=rec.id,created_by_id=user.id);db.add(event);db.flush()
                db.add(TrainingEventScope(org_id=user.org_id,event_id=event.id,activity_ids=json.dumps(sorted(ids)),revision_ids=json.dumps([rev.id])))
                for p in participants:
                    req=db.query(TrainingRequirement).filter_by(revision_id=rev.id,user_id=p.linked_user_id,status='pending').first() if complete_doc and p.linked_user_id and rev.requires_training else None
                    att=TrainingAttendance(org_id=user.org_id,event_id=event.id,person_id=p.id,user_id=p.linked_user_id,requirement_id=req.id if req else None);db.add(att);db.flush()
                    if req:
                        changed=db.query(TrainingRequirement).filter_by(id=req.id,status='pending').update({'status':'done','completed_at':datetime.utcnow(),'evidence':f'{rec.code} · Evento #{event.id} · {d.isoformat()}'},synchronize_session=False)
                        if changed!=1:raise HTTPException(409,'Exigência documental alterada.')
                        db.add(TrainingRequirementCompletion(org_id=user.org_id,requirement_id=req.id,attendance_id=att.id));log(db,user.org_id,user.id,'Treinamento documental concluido pela central','training',req.id,f'Evento #{event.id}')
                log(db,user.org_id,user.id,'Treinamento registrado na central','training_event',event.id,f'Qualificação por procedimento; {len(participants)} participantes; revisão #{rev.id}')
            for p,a,out,can,individual,limits in evaluations:
                actual='demonstrated' if out=='demonstrated' else 'development_required'
                notes=f'{doc.code} Rev. {rev.revision} (#{rev.id}); {RESULTS[out]}; {findings}'+(f'; Observação individual: {individual}' if individual else '')
                rec=evidence(db,user,d,f'Avaliação - {p.name}: {a.title}','competencia',f'{method}; {notes}')
                ev=PersonnelEvaluation(org_id=user.org_id,person_id=p.id,activity_id=a.id,evaluated_on=d,method=method,outcome=actual,findings=notes,evaluator_id=user.id,evidence_record_id=rec.id);db.add(ev);db.flush()
                log(db,user.org_id,user.id,'Competência avaliada','lab_person',p.id,f'Atividade {a.code}; {out}; revisão #{rev.id}; lote #{recpt.id}')
                if out=='demonstrated':
                    if auto_authorize and can and evaluation_is_current(db,user.org_id,a.id,ev,p.id):
                        issue_authorization(db,user,p,a.id,date.today().isoformat(),'',limits,reason,has,log);issued+=1
                    else:pending+=1
            recpt.detail=json.dumps({'event_id':event.id if event else None,'training':len(participants),'evaluations':len(evaluations),'authorized':issued,'pending_authorization':pending});db.commit()
        except Exception:db.rollback();raise
        return RedirectResponse(f'/competency-cycle?document_id={doc.id}&saved={recpt.id}',303)

    @app.get('/competency-cycle/followup',response_class=HTMLResponse)
    def followup(request:Request,person_id:int=0,activity_id:int=0,db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has);rows=followup_rows(db,user,has)
        if person_id:rows=[r for r in rows if r['p'].id==person_id]
        if activity_id:rows=[r for r in rows if r['a'].id==activity_id]
        return render('competency_cycle_followup.html',ctx(request,db,user=user,rows=rows,today=date.today(),kinds=KINDS,token=str(uuid4()),intervals=policy(db,user.org_id),master=user.role=='master',manager=is_manager(db,user,has)))

    @app.post('/competency-cycle/policy')
    def save_policy(supervision:int=Form(...),monitoring:int=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has)
        if user.role!='master' or not is_manager(db,user,has):raise HTTPException(403)
        if not 1<=supervision<=60 or not 1<=monitoring<=60:raise HTTPException(400,'Intervalo de 1 a 60 meses.')
        if (supervision,monitoring)!=policy(db,user.org_id):
            db.add(CyclePolicy(org_id=user.org_id,supervision_months=supervision,monitoring_months=monitoring,recorded_by_id=user.id));log(db,user.org_id,user.id,'Política de acompanhamento atualizada','competency_cycle',None,f'Supervisão {supervision}m; monitoramento {monitoring}m');db.commit()
        return RedirectResponse('/competency-cycle/followup',303)

    @app.post('/competency-cycle/followup')
    def register_followup(rows_json:str=Form(...),event_date:str=Form(...),method:str=Form(...),findings:str=Form(...),evidence_reference:str=Form(...),token:str=Form(...),confirmed:bool=Form(False),db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has)
        if not confirmed:raise HTTPException(400,'Confirme a realização dos acompanhamentos.')
        d=day(event_date);method=txt(method,'Método',2,200);findings=txt(findings,'Conclusão',12);ev=txt(evidence_reference,'Referência da evidência',3)
        allowed={r['key']:r for r in followup_rows(db,user,has) if r['can']};seen=set();selected=[]
        for r in read_json(rows_json):
            key=r.get('key');out=r.get('outcome');row=allowed.get(key) if isinstance(key,str) else None
            if not row or key in seen:raise HTTPException(403,'Acompanhamento não autorizado ou repetido.')
            if not isinstance(out,str) or out not in ('satisfactory','attention'):raise HTTPException(400,'Informe o resultado individual.')
            if d<row['first'] or d<row['last']:raise HTTPException(409,'Data anterior à autorização ou ao último acompanhamento satisfatório.')
            if r.get('due')!=row['due'].isoformat():raise HTTPException(409,'O prazo mudou. Atualize a consulta.')
            if db.query(Followup).filter_by(org_id=user.org_id,person_id=row['p'].id,activity_id=row['a'].id,kind=row['kind'],event_date=d).filter(Followup.outcome.in_(('satisfactory','attention'))).first():raise HTTPException(409,'Já há acompanhamento deste tipo na mesma data.')
            seen.add(key);selected.append((row,out))
        try:
            rr=receipt(db,user,token,'followup')
            for row,out in selected:
                p,a=row['p'],row['a'];manual=row['manual']
                # Baixa somente de plano correspondente de responsabilidade do usuário,
                # e não antecipa planos futuros distintos sem decisão explícita.
                pid=manual.id if manual and manual.responsible_id==user.id and manual.event_date<=d else None
                rec=Followup(org_id=user.org_id,person_id=p.id,activity_id=a.id,kind=row['kind'],event_date=d,responsible_id=user.id,recorded_by_id=user.id,method=method,findings=findings,outcome=out,evidence_reference=ev,requirements_snapshot=a.requirements,plan_id=pid);db.add(rec);db.flush();log(db,user.org_id,user.id,'Acompanhamento de competência registrado','competency_followup',rec.id,f'{row["kind"]}; {out}; lote #{rr.id}')
            rr.detail=json.dumps({'count':len(selected)});db.commit()
        except Exception:db.rollback();raise
        return RedirectResponse('/competency-cycle/followup?saved=1',303)

    @app.get('/competency-cycle/impacts',response_class=HTMLResponse)
    def impact_page(request:Request,document_id:int=0,db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has)
        if not is_manager(db,user,has):raise HTTPException(403)
        return render('competency_cycle_impacts.html',ctx(request,db,user=user,rows=[r for r in impacts(db,user,has) if not document_id or r[2].id==document_id],updates=[r for r in revision_updates(db,user,has) if not document_id or r['doc'].id==document_id]))

    @app.post('/competency-cycle/impacts')
    def decide_impact(ids:list[int]=Form([]),decision:str=Form(...),reason:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        check_user(db,user,has)
        if not is_manager(db,user,has) or not has(db,user,'documents',manage=True):raise HTTPException(403,'Gestão documental e de pessoal necessária.')
        if decision not in ('none','training','evaluation') or not ids or len(set(ids))!=len(ids):raise HTTPException(400,'Selecione atividades e o impacto.')
        reason=txt(reason,'Justificativa',10,1500);available={r[0].id:r for r in impacts(db,user,has) if r[0].state=='pending'}
        if not set(ids)<=set(available):raise HTTPException(409,'Análise já concluída ou revisão não vigente.')
        try:
            for i in ids:
                row,rev,doc,a=available[i];row.state=decision;row.reason=reason;row.decided_by_id=user.id;row.decided_at=datetime.utcnow()
                if decision=='evaluation':
                    db.add(CompetencyActivityRevision(org_id=user.org_id,activity_id=a.id,changed_by_id=user.id,changed_at=row.decided_at,old_title=a.title,new_title=a.title,old_requirements=a.requirements,new_requirements=a.requirements,reason=f'Impacto da revisão {doc.code} Rev. {rev.revision}: {reason}',technical_change=True))
                log(db,user.org_id,user.id,'Impacto da revisão sobre competência avaliado','competency_activity',a.id,f'{doc.code} Rev. {rev.revision}; {decision}; {reason}')
            db.commit()
        except Exception:db.rollback();raise
        return RedirectResponse('/competency-cycle/impacts',303)
