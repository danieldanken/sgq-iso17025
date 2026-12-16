"""F3.2: rotina no cadastro da pessoa, evidências geradas automaticamente.

Treinamento != demonstracao de competencia != autorizacao tecnica.
"""
from datetime import date
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4
from fastapi import Depends, Form, File, UploadFile, HTTPException, Request
from fastapi.responses import RedirectResponse, FileResponse, Response
from sqlalchemy.orm import Session
from .database import get_db
from .models import (User, EvidenceRecord, EvidenceAttachment, EvidenceEvent,
                     EvidenceDriveCopy, EvidenceRetentionPolicy)
from .personnel_models import LaboratoryPerson, CompetencyActivity, PersonnelActivityPlan
from .personnel_workflow_models import PersonnelSupervisor, PersonnelTraining, PersonnelEvaluation
from .records_module import _save_attachment, safe_attachment_path
from .records_drive import drive_ready, sync_one, retrieve_remote_verified
from .services import add_months


def is_manager(db,user,user_has_module):
    return user.role in ('master','manager') and user_has_module(db,user,'personnel',manage=True)

def assignment(db,user,person_id):
    return db.query(PersonnelSupervisor).filter_by(org_id=user.org_id,person_id=person_id,
                             user_id=user.id,active=True).first()

def can_view_person(db,user,p,user_has_module):
    if not user_has_module(db,user,'personnel'):return False
    from .personnel_authorizations import authority_activity_ids_for_person
    return (is_manager(db,user,user_has_module) or p.linked_user_id==user.id
            or assignment(db,user,p.id) is not None
            or bool(authority_activity_ids_for_person(db,user,p.id,user_has_module)))

def can_record_training(db,user,p,user_has_module):
    return is_manager(db,user,user_has_module) or assignment(db,user,p.id) is not None

def can_evaluate(db,user,p,user_has_module):
    designated=assignment(db,user,p.id)
    return (user_has_module(db,user,'personnel') and bool(designated and designated.can_assess)
            and p.linked_user_id != user.id)


def personnel_dashboard_tasks(db,user,user_has_module,my_tasks,team_tasks):
    """Tarefas reais, sem transformar plano de atividade em autorizacao."""
    if not user_has_module(db,user,'personnel'):return
    people = db.query(LaboratoryPerson).filter_by(org_id=user.org_id,active=True).all()
    plans=db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,active=True).all()
    active_activities={a.id for a in db.query(CompetencyActivity).filter_by(org_id=user.org_id,active=True).all()}
    evaluations=db.query(PersonnelEvaluation).filter_by(org_id=user.org_id).order_by(
        PersonnelEvaluation.evaluated_on.desc(), PersonnelEvaluation.id.desc()).all()
    from .personnel_authorizations import evaluation_is_current
    latest={}
    for e in evaluations:
        latest.setdefault((e.person_id,e.activity_id),e)
    pending={}
    for pl in plans:
        if pl.activity_id not in active_activities:continue
        p=next((p for p in people if p.id==pl.person_id),None)
        if not p:continue
        ev=latest.get((pl.person_id,pl.activity_id))
        if ev is None or ev.outcome!='demonstrated' or not evaluation_is_current(db,user.org_id,pl.activity_id,ev,p.id):
            pending[p.id]=pending.get(p.id,0)+1
    count=0
    for p in people:
        if not pending.get(p.id):continue
        if can_evaluate(db,user,p,user_has_module):
            my_tasks.append({'title':f'Avaliar competência: {p.name}',
                             'detail':f'{pending[p.id]} atividade(s) aguardando evidência de competência',
                             'href':f'/personnel/{p.id}#avaliacoes','module':'Pessoal',
                             'count':pending[p.id], 'urgent':False})
            count+=pending[p.id]
    if is_manager(db,user,user_has_module):
        team_pending=sum(pending.values())
        if team_pending:
            team_tasks.append({'title':'Acompanhar competências da equipe',
                'detail':f'{team_pending} vínculo(s) ainda sem competência demonstrada',
                'href':'/personnel','module':'Pessoal','count':team_pending,'urgent':False})


def register_personnel_workflow_routes(app,require_user,user_has_module,log):
    def person(db,user,pid):
        p=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=pid).first()
        if p is None:raise HTTPException(404,'Pessoa não encontrada no laboratório')
        if not can_view_person(db,user,p,user_has_module):raise HTTPException(403,'Sem acesso a esta pessoa')
        return p

    def form_date(s):
        try:
            d=date.fromisoformat(s)
        except (ValueError,TypeError):raise HTTPException(400,'Data inválida')
        if d > date.today():raise HTTPException(400,'Informe uma data já ocorrida')
        return d

    def text(s,label,limit=200,minimum=1):
        result=(s or '').strip()
        if not minimum<=len(result)<=limit:
            raise HTTPException(400,f'{label}: informe entre {minimum} e {limit} caracteres')
        return result

    def evidence_record(db,user,person_id,date_of_event,title,category,details):
        rec=EvidenceRecord(org_id=user.org_id,code='PES-TMP-'+uuid4().hex[:20].upper(),
                    title=title[:300],category=category,event_date=date_of_event,
                    created_by_id=user.id,notes=details[:3000])
        # ID do registro e usado na codificação final; nao depende de contador global.
        db.add(rec);db.flush()
        from .personnel_numbering import training_code
        rec.code=training_code(db,user.org_id) if category=='treinamento' else f'PES-{category[:3].upper()}-{rec.id:07d}'
        policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category=category).first()
        if policy:
            try: rec.retention_until=add_months(date_of_event,policy.months)
            except (ValueError,OverflowError):raise HTTPException(400,'Prazo de retenção inválido')
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='retention_policy_applied',details=f'Política #{policy.id}: {policy.months} meses'))
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='created',details='Evidência criada automaticamente pelo módulo Pessoal'))
        return rec

    def upload_evidence(db,user,rec,file,created_files):
        if file is None or not file.filename:return None
        name,rel,size,digest,mime=_save_attachment(file,user.org_id,rec.id)
        created_files.append(safe_attachment_path(user.org_id,rec.id,Path(rel).name))
        att=EvidenceAttachment(org_id=user.org_id,record_id=rec.id,original_name=name,
            relative_path=rel,size_bytes=size,sha256=digest,mime_type=mime,uploaded_by_id=user.id)
        db.add(att);db.flush()
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='attachment_created',details=f'{name}; SHA256={digest}'))
        return att

    def sync_later(db,user,rec,att):
        if att is None:return ''
        if not drive_ready(user.organization):return '?drive_pending=1'
        try:sync_one(db,user.organization,rec,att,user.id)
        except Exception:
            db.rollback()
            return '?drive_pending=1'
        return ''

    @app.post('/personnel/{person_id}/supervisors')
    def set_supervisor(person_id:int, request:Request, staff_user_id:int=Form(...),
                       action:str=Form('assign'), can_assess:str=Form('0'),
                       focused_activity:int=Form(0), db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not is_manager(db,user,user_has_module):raise HTTPException(403,'Somente gestão pode designar supervisores')
        p=person(db,user,person_id)
        if focused_activity and not db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,person_id=p.id,activity_id=focused_activity,active=True).first():
            raise HTTPException(404,'Atividade não atribuída a este colaborador.')
        u=db.query(User).filter_by(id=staff_user_id,org_id=user.org_id,active=True).first()
        if not u or u.deleted_at is not None:raise HTTPException(400,'Usuário inválido para este laboratório')
        if action not in ('assign','revoke') or can_assess not in ('0','1'):
            raise HTTPException(400,'Opção inválida')
        if action=='assign' and not p.active:
            raise HTTPException(409,'Nao e permitido designar supervisor para pessoa arquivada')
        old=db.query(PersonnelSupervisor).filter_by(org_id=user.org_id,person_id=p.id,user_id=u.id).first()
        if action=='assign':
            if u.id==p.linked_user_id and can_assess=='1':raise HTTPException(400,'Autoavaliação técnica não permitida')
            if old:old.active=True;old.can_assess=(can_assess=='1');old.designated_by_id=user.id
            else:db.add(PersonnelSupervisor(org_id=user.org_id,person_id=p.id,user_id=u.id,
                   can_assess=(can_assess=='1'),designated_by_id=user.id))
        else:
            if not old or not old.active:raise HTTPException(404,'Designação ativa não encontrada')
            old.active=False
        log(db,user.org_id,user.id,'Designação de supervisor ' + action,'lab_person',p.id,
            f'Usuário #{u.id}; avaliador={can_assess}')
        db.commit()
        if focused_activity:
            return RedirectResponse(f'/personnel/{person_id}?atividade={focused_activity}&foco=1#sgq44-activities',status_code=303)
        return RedirectResponse(f'/personnel/{person_id}#responsaveis',status_code=303)

    @app.post('/personnel/{person_id}/trainings')
    def create_training_legacy(person_id:int,request:Request,
                     db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=person(db,user,person_id)
        if not p.active or not can_record_training(db,user,p,user_has_module):
            raise HTTPException(403,'Sem atribuicao para treinamento do colaborador')
        # Nao criar mais registros duplicados por formularios antigos.
        return RedirectResponse(f'/trainings/new?person_id={person_id}',status_code=303)

    @app.post('/personnel/{person_id}/evaluations')
    def create_evaluation(person_id:int,request:Request,activity_id:int=Form(...),
                          evaluated_on:str=Form(...),method:str=Form(...),outcome:str=Form(...),
                          findings:str=Form(...),attachment:UploadFile|None=File(None),
                          db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=person(db,user,person_id)
        if not p.active or not can_evaluate(db,user,p,user_has_module):
            raise HTTPException(403,'É necessária designação formal de avaliador para esta pessoa')
        plan=db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,person_id=p.id,
                         activity_id=activity_id,active=True).first()
        act=db.query(CompetencyActivity).filter_by(org_id=user.org_id,id=activity_id,active=True).first()
        if not plan or not act:raise HTTPException(400,'Atividade inválida para o colaborador')
        if method not in ('observacao','pratica','entrevista','documental','outro'):
            raise HTTPException(400,'Método inválido')
        if outcome not in ('demonstrated','development_required'):
            raise HTTPException(400,'Resultado inválido')
        findings=text(findings,'Evidência da avaliação',4000,15)
        day=form_date(evaluated_on)
        paths=[]
        try:
            rec=evidence_record(db,user,p.id,day,f'Avaliação - {p.name}: {act.title}',
                          'competencia',f'Método: {method}; Resultado: {outcome}; {findings}')
            entry=PersonnelEvaluation(org_id=user.org_id,person_id=p.id,activity_id=act.id,
                 evaluated_on=day,method=method,outcome=outcome,findings=findings,
                 evaluator_id=user.id,evidence_record_id=rec.id)
            db.add(entry);db.flush()
            att=upload_evidence(db,user,rec,attachment,paths)
            log(db,user.org_id,user.id,'Competência avaliada','lab_person',p.id,
                f'Atividade: {act.code}; resultado: {outcome}')
            db.commit()
        except Exception:
            db.rollback()
            for path in paths:path.unlink(missing_ok=True)
            raise
        suffix=sync_later(db,user,rec,att)
        return RedirectResponse(f'/personnel/{person_id}{suffix}#avaliacoes',status_code=303)

    @app.post('/personnel/{person_id}/competency-session')
    def competency_session(person_id:int,request:Request,activity_ids:list[int]=Form([]),
          event_date:str=Form(...),training:bool=Form(False),evaluation:bool=Form(False),
          authorization:bool=Form(False),confirmed:bool=Form(False),instructor:str=Form(''),
          training_details:str=Form(''),method:str=Form('pratica'),outcome:str=Form(''),
          findings:str=Form(''),reason:str=Form(''),limits:str=Form(''),expires_on:str=Form(''),
          focused_activity:int=Form(0), db:Session=Depends(get_db),user:User=Depends(require_user)):
        from .personnel_authorizations import issue_authorization, authority, latest_evaluation
        from .training_center_models import TrainingEvent, TrainingAttendance, TrainingEventScope
        import json
        from .personnel_function_evaluators import function_evaluation_scope
        scope=function_evaluation_scope(db,user,user_has_module) if evaluation else {}
        role_focus=bool(focused_activity and evaluation and not training and not authorization and focused_activity in scope.get(person_id,set()))
        if role_focus:
            p=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=person_id,active=True).first()
            if not p:raise HTTPException(404,'Pessoa não encontrada')
        else:p=person(db,user,person_id)
        if not p.active or not confirmed or not (training or evaluation or authorization):
            raise HTTPException(400,'Selecione as ações efetivamente realizadas e confirme o registro.')
        ids=set(activity_ids)
        if not 1<=len(ids)<=30 or len(ids)!=len(activity_ids):raise HTTPException(400,'Selecione de 1 a 30 atividades distintas.')
        if focused_activity and (ids!={focused_activity} or training or evaluation==authorization):
            raise HTTPException(400,'Confirme somente a ação da atividade selecionada.')
        acts=db.query(CompetencyActivity).join(PersonnelActivityPlan,PersonnelActivityPlan.activity_id==CompetencyActivity.id).filter(
            CompetencyActivity.org_id==user.org_id,CompetencyActivity.active.is_(True),CompetencyActivity.id.in_(ids),
            PersonnelActivityPlan.org_id==user.org_id,PersonnelActivityPlan.person_id==p.id,PersonnelActivityPlan.active.is_(True)).order_by(CompetencyActivity.id).all()
        if {a.id for a in acts}!=ids:raise HTTPException(400,'Atividade não aplicável, inativa ou de outro laboratório.')
        if focused_activity:
            from .personnel_overview import overview_rows
            current,_,_=overview_rows(db,user,[p],is_manager(db,user,user_has_module),user_has_module,function_scope=scope)
            row=next((r for r in current if r['activity_id']==focused_activity),None)
            if not row or (evaluation and row['stage'] not in ('preparation','development','evaluation')) or (authorization and row['stage']!='authorization'):
                raise HTTPException(409,'A situação mudou. Reabra a atividade antes de registrar.')
        day=form_date(event_date)
        if training:
            if not can_record_training(db,user,p,user_has_module):raise HTTPException(403,'Sem atribuição para treinamento.')
            instructor=text(instructor,'Instrutor',200,2);training_details=text(training_details,'Conteúdo e evidência do treinamento',3000,12)
            if p.linked_user_id:
                linked=db.query(User).filter_by(org_id=user.org_id,id=p.linked_user_id,active=True).first()
                if not linked or linked.deleted_at is not None:raise HTTPException(409,'Conta vinculada inativa.')
        if evaluation:
            if not can_evaluate(db,user,p,user_has_module) and not (role_focus and ids<=scope.get(p.id,set())):raise HTTPException(403,'É necessária designação formal de avaliador.')
            if method not in ('observacao','pratica','entrevista','documental','outro') or outcome not in ('demonstrated','development_required'):
                raise HTTPException(400,'Método ou resultado inválido.')
            findings=text(findings,'Evidências e conclusão da avaliação',4000,15)
            for a in acts:
                prior=latest_evaluation(db,user.org_id,p.id,a.id)
                if prior and prior.evaluated_on>day:raise HTTPException(409,'Existe avaliação posterior para '+a.code+'.')
        if authorization:
            if p.linked_user_id==user.id or any(not authority(db,user,a.id,user_has_module) for a in acts):
                raise HTTPException(403,'Autoridade formal necessária para todas as atividades; autoautorização proibida.')
            if evaluation and outcome!='demonstrated':raise HTTPException(400,'Resultado insatisfatório não permite autorizar.')
        try:
            if training:
                rec=evidence_record(db,user,p.id,day,f'Treinamento integrado - {p.name}','treinamento',f'Instrutor: {instructor}; {training_details}')
                ev=TrainingEvent(org_id=user.org_id,title=f'Treinamento integrado - {p.name}'[:220],event_date=day,instructor=instructor,details=training_details,activity_id=acts[0].id,evidence_record_id=rec.id,created_by_id=user.id)
                db.add(ev);db.flush()
                db.add(TrainingEventScope(org_id=user.org_id,event_id=ev.id,activity_ids=json.dumps([a.id for a in acts]),revision_ids='[]'))
                db.add(TrainingAttendance(org_id=user.org_id,event_id=ev.id,person_id=p.id,user_id=p.linked_user_id))
                log(db,user.org_id,user.id,'Treinamento registrado na central','training_event',ev.id,f'Ficha integrada; pessoa #{p.id}; atividades {sorted(ids)}')
            for a in acts:
                if evaluation:
                    rec=evidence_record(db,user,p.id,day,f'Avaliação - {p.name}: {a.title}','competencia',f'Método: {method}; Resultado: {outcome}; {findings}')
                    db.add(PersonnelEvaluation(org_id=user.org_id,person_id=p.id,activity_id=a.id,evaluated_on=day,method=method,outcome=outcome,findings=findings,evaluator_id=user.id,evidence_record_id=rec.id))
                    db.flush()
                    log(db,user.org_id,user.id,'Competência avaliada','lab_person',p.id,f'Atividade: {a.code}; resultado: {outcome}; ficha integrada')
                if authorization:
                    issue_authorization(db,user,p,a.id,date.today().isoformat(),expires_on,limits,reason,user_has_module,log)
            db.commit()
        except Exception:
            db.rollback();raise
        if focused_activity:
            return RedirectResponse(f'/personnel/{p.id}?atividade={focused_activity}&foco=1&competency_saved=1#sgq44-activities',status_code=303)
        return RedirectResponse(f'/personnel/{p.id}?competency_saved=1#sgq37-central',status_code=303)

    @app.get('/personnel/{person_id}/evidence/{attachment_id}')
    def view_personnel_evidence(person_id:int,attachment_id:int,request:Request,
                                db:Session=Depends(get_db),user:User=Depends(require_user)):
        # Valida a relacao entre pessoa/evidencia, sem repassar o PDF original.
        p=person(db,user,person_id)
        train_q=db.query(PersonnelTraining).filter_by(org_id=user.org_id,person_id=p.id)
        eval_q=db.query(PersonnelEvaluation).filter_by(org_id=user.org_id,person_id=p.id)
        if not (is_manager(db,user,user_has_module) or p.linked_user_id==user.id
                or assignment(db,user,p.id)):
            from .personnel_authorizations import authority_activity_ids_for_person
            scoped=authority_activity_ids_for_person(db,user,p.id,user_has_module)
            train_q=train_q.filter(PersonnelTraining.activity_id.in_(scoped))
            eval_q=eval_q.filter(PersonnelEvaluation.activity_id.in_(scoped))
        ids=[r.evidence_record_id for r in train_q.all()]
        ids += [r.evidence_record_id for r in eval_q.all()]
        att=db.query(EvidenceAttachment).filter(EvidenceAttachment.org_id==user.org_id,
             EvidenceAttachment.record_id.in_(ids),EvidenceAttachment.id==attachment_id).first() if ids else None
        if not att:raise HTTPException(404,'Evidência não encontrada para esta pessoa')
        return RedirectResponse(f'/evidence/{att.record_id}/{att.id}/view',status_code=303)
