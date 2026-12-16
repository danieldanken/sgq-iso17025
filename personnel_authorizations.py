"""F3.3: autoridade por atividade, decisao rastreavel e ficha unica do profissional."""
from datetime import date, datetime
from uuid import uuid4
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from .database import get_db
from .models import User, EvidenceRecord, EvidenceEvent, EvidenceRetentionPolicy
from .personnel_models import LaboratoryPerson, CompetencyActivity, PersonnelActivityPlan, CompetencyActivityRevision
from .personnel_workflow_models import PersonnelEvaluation, PersonnelSupervisor
from .personnel_authorization_models import PersonnelAuthorizationAuthority, PersonnelTechnicalAuthorization, PersonnelFunctionAuthority
from .personnel_function_evaluators import active_function_ids
from .services import add_months


def manager(db,user,mod):
    return user.role in ('master','manager') and mod(db,user,'personnel',manage=True)

def authority_activity_ids(db,user,mod):
    if not user.active or user.deleted_at is not None or not mod(db,user,'personnel'):return set()
    org=user.org_id
    direct={x.activity_id for x in db.query(PersonnelAuthorizationAuthority).filter_by(org_id=org,user_id=user.id,active=True).all()}
    roles=active_function_ids(db,user)
    functional={x.activity_id for x in db.query(PersonnelFunctionAuthority).filter(PersonnelFunctionAuthority.org_id==org,PersonnelFunctionAuthority.active.is_(True),PersonnelFunctionAuthority.template_id.in_(roles)).all()}
    return {a.id for a in db.query(CompetencyActivity).filter(CompetencyActivity.org_id==org,CompetencyActivity.active.is_(True),CompetencyActivity.id.in_(direct|functional)).all()}


def authority(db,user,activity_id,mod):
    return activity_id in authority_activity_ids(db,user,mod)


def authority_activity_ids_for_person(db,user,person_id,mod):
    plans={x.activity_id for x in db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,person_id=person_id,active=True).all()}
    return plans & authority_activity_ids(db,user,mod)

def latest_evaluation(db,org_id,person_id,activity_id):
    return db.query(PersonnelEvaluation).filter_by(org_id=org_id,person_id=person_id,activity_id=activity_id).order_by(
        PersonnelEvaluation.evaluated_on.desc(),PersonnelEvaluation.id.desc()).first()

def evaluation_is_current(db, org_id, activity_id, evaluation, person_id=None):
    if not evaluation:return False
    newest=db.query(CompetencyActivityRevision).filter_by(
        org_id=org_id,activity_id=activity_id,technical_change=True).order_by(
        CompetencyActivityRevision.changed_at.desc(),CompetencyActivityRevision.id.desc()).first()
    if newest is not None and (not evaluation.created_at > newest.changed_at or
                               evaluation.evaluated_on < newest.changed_at.date()):
        return False
    # Ao retornar ao laboratorio, a competencia precisa ser avaliada novamente.
    if person_id is not None:
        from .personnel_models import PersonnelStatusEvent
        restored=db.query(PersonnelStatusEvent).filter_by(
            org_id=org_id,person_id=person_id,action='restored').order_by(
            PersonnelStatusEvent.occurred_at.desc(),PersonnelStatusEvent.id.desc()).first()
        if restored is not None and (not evaluation.created_at > restored.occurred_at or
                                     evaluation.evaluated_on < restored.occurred_at.date()):
            return False
    return True


def technical_revision_at(db, org_id, activity_id):
    rev=db.query(CompetencyActivityRevision).filter_by(org_id=org_id,activity_id=activity_id,
        technical_change=True).order_by(CompetencyActivityRevision.changed_at.desc(),
        CompetencyActivityRevision.id.desc()).first()
    return rev.changed_at if rev else None


def authorization_status(authorization,latest,plan_active,person_active,activity_active,today=None,technical_changed_at=None):
    today=today or date.today()
    if authorization.status=='withdrawn':return 'withdrawn'
    if not (plan_active and person_active and activity_active):return 'inactive'
    if authorization.expires_on and authorization.expires_on<today:return 'expired'
    if technical_changed_at is not None and technical_changed_at > authorization.created_at:return 'review_required'
    if (latest is None or latest.id!=authorization.basis_evaluation_id or latest.outcome!='demonstrated'):
        return 'review_required'
    return 'valid'

def person_authorization_context(db,user,p,activities,user_has_module):
    activity_map={a.id:a for a in activities}
    rows_query=db.query(PersonnelTechnicalAuthorization).filter_by(org_id=user.org_id,person_id=p.id)
    if user.role=='user' and p.linked_user_id!=user.id and not db.query(PersonnelSupervisor.id).filter_by(
            org_id=user.org_id,person_id=p.id,user_id=user.id,active=True).first():
        rows_query=rows_query.filter(PersonnelTechnicalAuthorization.activity_id.in_(activity_map))
    rows=rows_query.order_by(PersonnelTechnicalAuthorization.issued_on.desc(),
        PersonnelTechnicalAuthorization.id.desc()).all()
    plans={x.activity_id for x in db.query(PersonnelActivityPlan).filter_by(
        org_id=user.org_id,person_id=p.id,active=True).all()}
    last={a.id:latest_evaluation(db,user.org_id,p.id,a.id) for a in activities}
    valid={}
    history=[]
    for r in rows:
        a=activity_map.get(r.activity_id)
        state=authorization_status(r,last.get(r.activity_id),r.activity_id in plans,p.active,
              bool(a and a.active),technical_changed_at=technical_revision_at(db,user.org_id,r.activity_id))
        history.append((r, a, state))
        if r.status=='active' and r.activity_id not in valid:
            valid[r.activity_id]=state
    is_authority={a.id:authority(db,user,a.id,user_has_module) for a in activities}
    # Se a base tecnica mudou ou a ultima avaliacao mudou, a autorizacao
    # anterior nao vale como nova decisao. Uma nova concessao a substitui
    # automaticamente e preserva a anterior no historico.
    can_issue={a.id:bool(is_authority[a.id] and p.linked_user_id!=user.id and
               a.id in plans and a.active and p.active and last[a.id] and last[a.id].outcome=='demonstrated' and
               evaluation_is_current(db,user.org_id,a.id,last[a.id],p.id) and
               valid.get(a.id) != 'valid') for a in activities}
    can_withdraw={r.id:(r.status=='active' and (manager(db,user,user_has_module) or
                   authority(db,user,r.activity_id,user_has_module))) for r in rows}
    return {'auth_history':history,'auth_states':valid,'auth_can_issue':can_issue,
            'auth_is_authority':is_authority,'auth_can_withdraw':can_withdraw,
            'auth_latest':last,
            'auth_can_manage':manager(db,user,user_has_module),
            'auth_user_names':{u.id:u.name for u in db.query(User).filter_by(org_id=user.org_id).all()},
            'auth_today':date.today()}



def issue_authorization(db,user,p,activity_id,issued_on,expires_on,limits,reason,user_has_module,log):
    a=db.query(CompetencyActivity).filter_by(org_id=user.org_id,id=activity_id,active=True).first()
    if not a or not p.active:raise HTTPException(400,'Atividade ou pessoa inativa')
    if not authority(db,user,a.id,user_has_module):
        raise HTTPException(403,'Você não tem autoridade designada para esta atividade')
    if p.linked_user_id==user.id:raise HTTPException(403,'Não é permitido autorizar a própria atividade')
    if not db.query(PersonnelActivityPlan.id).filter_by(org_id=user.org_id,person_id=p.id,
                  activity_id=a.id,active=True).first():raise HTTPException(400,'Atividade não vinculada')
    latest=latest_evaluation(db,user.org_id,p.id,a.id)
    if not latest or latest.outcome!='demonstrated':
        raise HTTPException(409,'A avaliação de competência mais recente não demonstra competência')
    if not evaluation_is_current(db,user.org_id,a.id,latest,p.id):
        raise HTTPException(409,'Requisitos alterados: realize nova avaliação antes de autorizar')
    try:
        start=date.fromisoformat(issued_on)
        expires=date.fromisoformat(expires_on) if expires_on else None
    except ValueError:raise HTTPException(400,'Data inválida')
    if start!=date.today():raise HTTPException(400,'Autorizações devem ser emitidas na data atual')
    if expires and expires<start:raise HTTPException(400,'Validade anterior à emissão')
    reason=(reason or '').strip();limits=(limits or '').strip()
    if len(reason)<10 or len(reason)>1500 or len(limits)>2000:
        raise HTTPException(400,'Informe a justificativa (10 a 1500 caracteres) e eventuais limites')
    active=db.query(PersonnelTechnicalAuthorization).filter_by(org_id=user.org_id,
            person_id=p.id,activity_id=a.id,status='active').order_by(
            PersonnelTechnicalAuthorization.id.desc()).first()
    if active:
        prev=authorization_status(active,latest,True,True,True,
            technical_changed_at=technical_revision_at(db,user.org_id,a.id))
        if prev=='valid':
            raise HTTPException(409,'Ja existe autorizacao vigente e valida para esta atividade')
    rec=EvidenceRecord(org_id=user.org_id,code='AUT-TMP-'+uuid4().hex[:20].upper(),
        title=f'Autorização técnica - {p.name}: {a.title}'[:300],category='competencia',
        event_date=start,created_by_id=user.id,
        notes=(f'Atividade: {a.code}; avaliação #{latest.id}; limites: {limits or "Nenhum registrado"}; '+reason)[:3000])
    db.add(rec);db.flush();rec.code=f'PES-AUT-{rec.id:07d}'
    policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category='competencia').first()
    if policy:
        rec.retention_until=add_months(start,policy.months)
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
            action='retention_policy_applied',details=f'Política #{policy.id} - {policy.months} meses'))
    authorization=PersonnelTechnicalAuthorization(org_id=user.org_id,person_id=p.id,
        activity_id=a.id,basis_evaluation_id=latest.id,issued_by_id=user.id,
        issued_on=start,expires_on=expires,limits=limits or None,
        requirements_snapshot=a.requirements,decision_reason=reason,evidence_record_id=rec.id)
    db.add(authorization);db.flush()
    # Uma nova decisao formal encerra todas as autorizacoes antigas ainda
    # marcadas como ativas. Faz parte da mesma transacao, com trilha de auditoria.
    previous_active=db.query(PersonnelTechnicalAuthorization).filter_by(
        org_id=user.org_id,person_id=p.id,activity_id=a.id,status='active').filter(
        PersonnelTechnicalAuthorization.id!=authorization.id).all()
    for prior in previous_active:
        prior.status='withdrawn';prior.withdrawn_at=datetime.utcnow();prior.withdrawn_by_id=user.id
        prior.withdrawal_reason=f'Substituida por nova autorizacao #{authorization.id} apos avaliacao #{latest.id}'
        db.add(EvidenceEvent(org_id=user.org_id,record_id=prior.evidence_record_id,user_id=user.id,
            action='authorization_superseded',details=prior.withdrawal_reason))
    db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
        action='created',details='Autorização técnica formal registrada no módulo Pessoal'))
    log(db,user.org_id,user.id,'Autorização técnica concedida','lab_person',p.id,
        f'Atividade {a.code}; autorização #{authorization.id}; avaliação #{latest.id}')
    return authorization

def register_personnel_authorization_routes(app,require_user,ctx,render,user_has_module,log):
    def lab_person(db,user,pid):
        p=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=pid).first()
        if not p:raise HTTPException(404,'Colaborador não encontrado')
        if not user_has_module(db,user,'personnel'):raise HTTPException(403,'Módulo não autorizado')
        if not (manager(db,user,user_has_module) or p.linked_user_id == user.id or
                db.query(PersonnelSupervisor.id).filter_by(org_id=user.org_id,person_id=p.id,
                    user_id=user.id,active=True).first() or
                authority_activity_ids_for_person(db,user,p.id,user_has_module)):
            raise HTTPException(403,'Colaborador fora da equipe designada')
        return p

    @app.get('/personnel-authorities',response_class=HTMLResponse)
    def authority_page(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not manager(db,user,user_has_module):raise HTTPException(403,'Somente gestão designa a autoridade técnica')
        from .personnel_models import PersonnelFunctionTemplate, PersonnelFunctionActivity, PersonnelFunctionResponsible, PersonnelFunctionEvaluator, PersonnelFunctionResponsibleMulti
        acts=db.query(CompetencyActivity).filter_by(org_id=user.org_id,active=True).order_by(CompetencyActivity.code).all()
        accounts={u.id:u for u in db.query(User).filter_by(org_id=user.org_id).all()}
        users=sorted([u for u in accounts.values() if u.active and u.deleted_at is None and user_has_module(db,u,'personnel')],key=lambda u:u.name.casefold())
        valid_ids={u.id for u in users}
        grants=db.query(PersonnelAuthorizationAuthority).filter_by(org_id=user.org_id,active=True).all()
        roles={f.id:f for f in db.query(PersonnelFunctionTemplate).filter_by(org_id=user.org_id,active=True).all()}
        role_links={}
        for link in db.query(PersonnelFunctionActivity).filter_by(org_id=user.org_id).all():
            if link.template_id in roles:role_links.setdefault(link.activity_id,[]).append(roles[link.template_id])
        role_grants=db.query(PersonnelFunctionAuthority).filter_by(org_id=user.org_id,active=True).all()
        role_holders={}
        for u in users:
            for fid in active_function_ids(db,u):role_holders.setdefault(fid,[]).append(u.name)
        evaluator_roles={}
        for cls in (PersonnelFunctionResponsible,PersonnelFunctionResponsibleMulti):
            for x in db.query(cls).filter_by(org_id=user.org_id,active_key=1).all():evaluator_roles.setdefault(x.template_id,set()).add(x.responsible_template_id)
        evaluator_people={x.template_id:x.user_id for x in db.query(PersonnelFunctionEvaluator).filter_by(org_id=user.org_id,active_key=1).all()}
        rows=[]
        for a in acts:
            assigned=[g for g in grants if g.activity_id==a.id];effective=[g for g in assigned if g.user_id in valid_ids]
            assigned_roles=[g for g in role_grants if g.activity_id==a.id]
            effective+= [g for g in assigned_roles if role_holders.get(g.template_id)]
            functions=[]
            for f in sorted(role_links.get(a.id,[]),key=lambda f:f.name.casefold()):
                names=[roles[r].name if r in roles else 'Função inativa' for r in sorted(evaluator_roles.get(f.id,set()))];person=accounts.get(evaluator_people.get(f.id))
                if person:names.append(person.name)
                functions.append(dict(id=f.id,name=f.name,evaluator=', '.join(names) or 'Sem designação por função'))
            rows.append(dict(activity=a,functions=functions,grants=assigned,role_grants=assigned_roles,effective=effective))
        return render('personnel_authorities.html',ctx(request,db,acts=acts,users=users,grants=grants,rows=rows,roles=sorted(roles.values(),key=lambda f:f.name.casefold()),valid_ids=valid_ids,
                          actmap={a.id:a for a in acts},usermap=accounts,rolemap=roles,role_holders=role_holders,missing=sum(not r['effective'] for r in rows)))

    @app.post('/personnel-authorities')
    def change_authority(request:Request,activity_id:int=Form(0),activity_ids:list[int]=Form([]),staff_user_id:int=Form(0),role_ids:list[int]=Form([]),
                         action:str=Form('assign'),db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not manager(db,user,user_has_module):raise HTTPException(403,'Somente gestão designa a autoridade técnica')
        ids=list(activity_ids) or ([activity_id] if activity_id else [])
        if not ids or len(ids)>500 or len(set(ids))!=len(ids):raise HTTPException(400,'Selecione de 1 a 500 atividades distintas.')
        acts=db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,CompetencyActivity.active.is_(True),CompetencyActivity.id.in_(ids)).all()
        if role_ids:
            from .personnel_models import PersonnelFunctionTemplate
            if user.role!='master':raise HTTPException(403,'Designação por função reservada ao Master')
            if staff_user_id or len(role_ids)>100 or len(set(role_ids))!=len(role_ids) or len(acts)!=len(ids) or action not in ('assign','revoke'):
                raise HTTPException(400,'Seleção inválida de atividades ou funções')
            q=db.query(PersonnelFunctionTemplate).filter(PersonnelFunctionTemplate.org_id==user.org_id,PersonnelFunctionTemplate.id.in_(role_ids))
            if action=='assign':q=q.filter_by(active=True)
            roles=q.all()
            if len(roles)!=len(role_ids):raise HTTPException(400,'Função inválida ou inativa')
            previous={(x.activity_id,x.template_id):x for x in db.query(PersonnelFunctionAuthority).filter(PersonnelFunctionAuthority.org_id==user.org_id,PersonnelFunctionAuthority.activity_id.in_(ids),PersonnelFunctionAuthority.template_id.in_(role_ids)).all()}
            try:
                for a in acts:
                    for f in roles:
                        old=previous.get((a.id,f.id))
                        if action=='assign':
                            if old and old.active:continue
                            if old:old.active=True;old.designated_by_id=user.id;old.designated_at=datetime.utcnow()
                            else:db.add(PersonnelFunctionAuthority(org_id=user.org_id,activity_id=a.id,template_id=f.id,designated_by_id=user.id))
                        else:
                            if not old or not old.active:continue
                            old.active=False
                        log(db,user.org_id,user.id,'Autoridade técnica por função '+('designada' if action=='assign' else 'revogada'),'competency_activity',a.id,f'Função #{f.id}: {f.name}; {a.code}')
                db.commit()
            except Exception:db.rollback();raise
            return RedirectResponse('/personnel-authorities',status_code=303)
        u=db.query(User).filter_by(id=staff_user_id,org_id=user.org_id).first()
        if len(acts)!=len(ids) or not u:raise HTTPException(400,'Pessoa ou atividade inválida neste laboratório')
        if action not in ('assign','revoke'):raise HTTPException(400,'Ação inválida')
        if action=='assign' and (not u.active or u.deleted_at is not None or not user_has_module(db,u,'personnel')):
            raise HTTPException(400,'Responsável deve possuir conta ativa e acesso ao módulo Pessoal')
        previous={x.activity_id:x for x in db.query(PersonnelAuthorizationAuthority).filter(PersonnelAuthorizationAuthority.org_id==user.org_id,PersonnelAuthorizationAuthority.user_id==u.id,PersonnelAuthorizationAuthority.activity_id.in_(ids)).all()}
        if not activity_ids:
            old=previous.get(ids[0])
            if action=='assign' and old and old.active:raise HTTPException(409,'Responsável já designado')
            if action=='revoke' and (not old or not old.active):raise HTTPException(404,'Designação inexistente')
        try:
            for a in acts:
                old=previous.get(a.id)
                if action=='assign':
                    if old and old.active:continue
                    if old:old.active=True;old.designated_by_id=user.id;old.designated_at=datetime.utcnow()
                    else:db.add(PersonnelAuthorizationAuthority(org_id=user.org_id,activity_id=a.id,user_id=u.id,designated_by_id=user.id))
                else:
                    if not old or not old.active:continue
                    old.active=False
                log(db,user.org_id,user.id,'Autoridade técnica '+('designada' if action=='assign' else 'revogada'),'competency_activity',a.id,f'Usuário #{u.id}; {a.code}')
            db.commit()
        except Exception:db.rollback();raise
        return RedirectResponse('/personnel-authorities',status_code=303)

    @app.post('/personnel/{person_id}/authorizations')
    def issue(person_id:int,request:Request,activity_id:int=Form(...),issued_on:str=Form(...),
              expires_on:str=Form(''),limits:str=Form(''),reason:str=Form(...),
              db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=lab_person(db,user,person_id)
        issue_authorization(db,user,p,activity_id,issued_on,expires_on,limits,reason,user_has_module,log)
        db.commit()
        return RedirectResponse(f'/personnel/{person_id}#autorizacoes',status_code=303)

    @app.post('/personnel/{person_id}/authorizations/{authorization_id}/withdraw')
    def withdraw(person_id:int,authorization_id:int,request:Request,reason:str=Form(...),
                 db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=lab_person(db,user,person_id)
        auth=db.query(PersonnelTechnicalAuthorization).filter_by(org_id=user.org_id,
                 person_id=p.id,id=authorization_id,status='active').first()
        if not auth:raise HTTPException(404,'Autorização ativa não encontrada')
        if not (authority(db,user,auth.activity_id,user_has_module) or manager(db,user,user_has_module)):
            raise HTTPException(403,'Sem autoridade para retirar autorização')
        reason=(reason or '').strip()
        if not 10<=len(reason)<=1500:raise HTTPException(400,'Informe motivo da retirada (10 a 1500 caracteres)')
        auth.status='withdrawn';auth.withdrawn_at=datetime.utcnow();auth.withdrawn_by_id=user.id
        auth.withdrawal_reason=reason
        db.add(EvidenceEvent(org_id=user.org_id,record_id=auth.evidence_record_id,user_id=user.id,
               action='authorization_withdrawn',details=reason))
        log(db,user.org_id,user.id,'Autorização técnica retirada','lab_person',p.id,
            f'Autorização #{auth.id}; {reason[:200]}')
        db.commit()
        return RedirectResponse(f'/personnel/{person_id}#autorizacoes',status_code=303)


def personnel_authorization_dashboard_tasks(db,user,user_has_module,my_tasks,team_tasks):
    """Tarefas reais da autoridade delegada, sem exigir que seja supervisor."""
    if not user_has_module(db,user,'personnel'):return
    people={p.id:p for p in db.query(LaboratoryPerson).filter_by(org_id=user.org_id,active=True).all()}
    acts={a.id:a for a in db.query(CompetencyActivity).filter_by(org_id=user.org_id,active=True).all()}
    grants=authority_activity_ids(db,user,user_has_module)
    plans=db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,active=True).all()
    outstanding=db.query(PersonnelTechnicalAuthorization).filter_by(
        org_id=user.org_id,status='active').order_by(PersonnelTechnicalAuthorization.id.desc()).all()
    latest_auth={}
    for item in outstanding:latest_auth.setdefault((item.person_id,item.activity_id),item)
    pending={};reviews=0
    for plan in plans:
        p=people.get(plan.person_id);a=acts.get(plan.activity_id)
        if not p or not a:continue
        evaluation=latest_evaluation(db,user.org_id,p.id,a.id)
        auth=latest_auth.get((p.id,a.id))
        if auth:
            state=authorization_status(auth,evaluation,True,True,True,
                technical_changed_at=technical_revision_at(db,user.org_id,a.id))
            if state=='review_required':reviews+=1
        else:state='absent'
        if a.id not in grants or p.linked_user_id==user.id:continue
        # Nunca anunciar uma concessao antes de avaliacao atual favoravel.
        if not evaluation or evaluation.outcome!='demonstrated' or not evaluation_is_current(
                db,user.org_id,a.id,evaluation,p.id):continue
        if state=='valid':continue
        pending[p.id]=pending.get(p.id,0)+1
    for pid,qty in pending.items():
        my_tasks.append({'title':f'Decidir autorizacao tecnica: {people[pid].name}',
            'detail':f'{qty} atividade(s) com competencia demonstrada, aguardando autorizacao',
            'href':f'/personnel/{pid}#autorizacoes','module':'Pessoal',
            'count':qty,'urgent':False})
    if manager(db,user,user_has_module) and reviews:
        team_tasks.append({'title':'Acompanhar revisao de autorizacoes',
            'detail':f'{reviews} autorizacao(oes) precisam de nova analise tecnica',
            'href':'/personnel','module':'Pessoal','count':reviews,'urgent':False})
