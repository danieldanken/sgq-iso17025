"""Central de treinamentos: um registro, participantes individuais, vínculo documental explícito.
Não concede competência nem autorização. Histórico legado somente leitura.
"""
from datetime import date, datetime
import json
from pathlib import Path
from uuid import uuid4
from fastapi import Depends, Form, File, UploadFile, HTTPException, Request, Query
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from sqlalchemy.orm import Session
from .database import get_db
from .models import (User, TrainingRequirement, DocumentRevision, Document,
                     EvidenceRecord, EvidenceAttachment, EvidenceEvent, EvidenceRetentionPolicy)
from .personnel_models import LaboratoryPerson, CompetencyActivity, PersonnelActivityPlan, PersonnelExcludedEntry, PersonnelQualification
from .personnel_numbering import training_code, excluded_training_ids
from .personnel_workflow_models import PersonnelEvaluation
from .personnel_authorization_models import PersonnelTechnicalAuthorization
from .personnel_monitoring_models import TrainingEffectivenessReview, CompetencyFollowup
from .personnel_workflow_models import PersonnelTraining, PersonnelSupervisor
from .training_center_models import TrainingEvent, TrainingAttendance, TrainingPlan, TrainingNote, TrainingEventScope, TrainingPlanScope, TrainingRequirementCompletion
from .services import user_can_access_document, add_months
from .records_module import _save_attachment, safe_attachment_path


MODALITIES = {'':'Não informada','presencial':'Presencial','online':'Online','hibrido':'Híbrido','servico':'Em serviço','estudo':'Estudo dirigido','externo':'Externo'}
EFFECTIVENESS = {'not_defined':'A definir','not_applicable':'Não aplicável','planned':'Avaliação posterior planejada','assessed':'Avaliação realizada'}

def event_activity_map(db, org_id, events):
    ids=[e.id for e in events]
    scopes={x.event_id:x for x in db.query(TrainingEventScope).filter(TrainingEventScope.org_id==org_id,TrainingEventScope.event_id.in_(ids)).all()} if ids else {}
    return {e.id:json.loads(scopes[e.id].activity_ids) if e.id in scopes else ([e.activity_id] if e.activity_id else []) for e in events}

def central_participations_for_person(db, org_id, person_id, activity_ids=None):
    query=(db.query(TrainingAttendance,TrainingEvent)
        .join(TrainingEvent,TrainingEvent.id==TrainingAttendance.event_id)
        .filter(TrainingAttendance.org_id==org_id,TrainingEvent.org_id==org_id,
                TrainingAttendance.person_id==person_id,TrainingEvent.id.notin_(excluded_training_ids(db,org_id))))
    rows=query.order_by(TrainingEvent.event_date.desc(),TrainingEvent.id.desc()).all()
    if activity_ids is not None:
        mapping=event_activity_map(db,org_id,[e for _,e in rows])
        rows=[(a,e) for a,e in rows if set(mapping[e.id]).intersection(activity_ids)]
    return rows


def register_training_center_routes(app,require_user,ctx,render,user_has_module,log):
    def allowed_view(db,user):
        return user_has_module(db,user,'personnel') or user_has_module(db,user,'documents')
    def manage(db,user):
        return (user.role in ('master','manager') and
                user_has_module(db,user,'personnel',manage=True))
    def can_create(db,user):
        return (manage(db,user) or (user_has_module(db,user,'personnel') and bool(
            db.query(PersonnelSupervisor.id).filter_by(org_id=user.org_id,
                user_id=user.id,active=True).first())))
    def supervised_person_ids(db,user):
        return [r.person_id for r in db.query(PersonnelSupervisor).filter_by(
            org_id=user.org_id,user_id=user.id,active=True).all()]
    def doc_manage(db,user):
        return (user.role in ('master','manager') and
                user_has_module(db,user,'documents',manage=True))
    def person_access(db,user,person):
        if person is None or person.org_id!=user.org_id: return False
        if manage(db,user):return True
        from .personnel_workflow import can_view_person
        return can_view_person(db,user,person,user_has_module)

    def pending_doc_rows(db,user):
        if not doc_manage(db,user):return []
        rows=(db.query(TrainingRequirement,DocumentRevision,Document,User)
          .join(DocumentRevision,TrainingRequirement.revision_id==DocumentRevision.id)
          .join(Document,DocumentRevision.document_id==Document.id)
          .join(User,User.id==TrainingRequirement.user_id)
          .filter(Document.org_id==user.org_id,User.org_id==user.org_id,
                  User.deleted_at.is_(None), User.active.is_(True), Document.status=='active',
                  Document.current_revision_id==DocumentRevision.id,
                  DocumentRevision.status=='published',DocumentRevision.requires_training.is_(True),
                  TrainingRequirement.status=='pending')
          .order_by(Document.code,User.name).all())
        return [row for row in rows if user_can_access_document(db,user,row[2])]

    @app.get('/trainings',response_class=HTMLResponse)
    def training_center(request:Request,q:str='',view:str='all',
          db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not allowed_view(db,user):raise HTTPException(403,'Sem acesso a treinamentos')
        is_manage=manage(db,user)
        may_create=can_create(db,user)
        events_q=db.query(TrainingEvent).filter(TrainingEvent.org_id==user.org_id,TrainingEvent.id.notin_(excluded_training_ids(db,user.org_id)))
        if not is_manage:
            # Sem visibilidade global. Apenas sessoes do proprio usuario/pessoa.
            my_people=[p.id for p in db.query(LaboratoryPerson).filter_by(
                org_id=user.org_id,linked_user_id=user.id).all()]
            my_people += supervised_person_ids(db,user)
            ev_ids=db.query(TrainingAttendance.event_id).filter(
                TrainingAttendance.org_id==user.org_id,
                ((TrainingAttendance.user_id==user.id) |
                 (TrainingAttendance.person_id.in_(my_people))))
            events_q=events_q.filter(TrainingEvent.id.in_(ev_ids))
        events=events_q.order_by(TrainingEvent.event_date.desc(),TrainingEvent.id.desc()).limit(250).all()
        numbers={r.id:r.code for r in db.query(EvidenceRecord).filter(EvidenceRecord.org_id==user.org_id,EvidenceRecord.id.in_([e.evidence_record_id for e in events])).all()}
        if q.strip():events=[e for e in events if q.casefold().strip() in (e.title+' '+e.instructor+' '+numbers.get(e.evidence_record_id,'')).casefold()]
        excluded=[]
        if user.role=='master' and is_manage:
            excluded=db.query(PersonnelExcludedEntry,TrainingEvent).join(TrainingEvent,TrainingEvent.id==PersonnelExcludedEntry.entity_id).filter(PersonnelExcludedEntry.org_id==user.org_id,PersonnelExcludedEntry.kind=='training',TrainingEvent.org_id==user.org_id).order_by(PersonnelExcludedEntry.id.desc()).limit(250).all()
        all_att=db.query(TrainingAttendance).filter(
            TrainingAttendance.org_id==user.org_id,
            TrainingAttendance.event_id.in_([e.id for e in events])).all() if events else []
        counts={e.id:0 for e in events}
        for att in all_att:counts[att.event_id]=counts.get(att.event_id,0)+1
        pending=pending_doc_rows(db,user) if is_manage else []
        grouped={}
        for req,rev,doc,person_user in pending:
            grouped.setdefault(rev.id,{'revision':rev,'document':doc,'rows':[]})['rows'].append((req,person_user))
        plans=(db.query(TrainingPlan).filter_by(org_id=user.org_id)
            .order_by(TrainingPlan.planned_on,TrainingPlan.id).limit(100).all()) if is_manage else []
        old=[]
        if is_manage:
            old=(db.query(PersonnelTraining,LaboratoryPerson)
                 .join(LaboratoryPerson,PersonnelTraining.person_id==LaboratoryPerson.id)
                 .filter(PersonnelTraining.org_id==user.org_id,LaboratoryPerson.org_id==user.org_id)
                 .order_by(PersonnelTraining.completed_on.desc()).limit(50).all())
        training_dashboard=None
        if is_manage:
            from datetime import date as dashboard_date
            from .personnel_monitoring import effectiveness_rows
            today=dashboard_date.today()
            open_plans=db.query(TrainingPlan).filter_by(org_id=user.org_id,completed_event_id=None,cancelled_at=None).all()
            eff=effectiveness_rows(db,user.org_id)
            training_dashboard={'completed':events_q.count(),'overdue':sum(x.planned_on<today for x in open_plans),'scheduled':sum(x.planned_on>=today for x in open_plans),'effective':sum(bool(r and r.outcome=='effective') for e,s,r in eff),'attention':sum(bool(r and r.outcome!='effective') for e,s,r in eff),'pending':sum(r is None for e,s,r in eff)}
        from .competency_cycle import qualification_documents
        return render('training_center.html',ctx(request,db,training_dashboard=training_dashboard,events=events,counts=counts,numbers=numbers,excluded=excluded,
            pending=pending,grouped=grouped,old=old,plans=plans,can_manage=is_manage,can_create=may_create,cycle_available=bool(qualification_documents(db,user,user_has_module)),q=q,view=view))

    @app.get('/trainings/new',response_class=HTMLResponse)
    def new_training(request:Request,requirement_id:int=0,revision_id:int=0,person_id:int=0,activity_id:int=0,
        mode:str='complete',plan_id:int=0,
        db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not can_create(db,user):raise HTTPException(403,'Sem atribuicao para registrar treinamento')
        is_planning=mode=='plan' and manage(db,user) and not plan_id
        plan=None
        saved_participants=[]
        plan_scope=None
        if plan_id:
            if not manage(db,user):raise HTTPException(403)
            plan=db.query(TrainingPlan).filter_by(id=plan_id,org_id=user.org_id).first()
            if not plan or plan.cancelled_at or plan.completed_event_id:
                raise HTTPException(404,'Programacao nao disponivel')
            saved_participants=json.loads(plan.selected_participants or '[]')
            revision_id=0
            plan_scope=db.query(TrainingPlanScope).filter_by(org_id=user.org_id,plan_id=plan.id).first()
        requirements=pending_doc_rows(db,user)
        chosen_req=None
        if requirement_id:
            chosen_req=next((x for x in requirements if x[0].id==requirement_id),None)
            if chosen_req is None:raise HTTPException(404,'Exigência pendente não encontrada')
            revision_id=chosen_req[1].id
        revisions={}
        if doc_manage(db,user):
            pairs=db.query(DocumentRevision,Document).join(Document,DocumentRevision.document_id==Document.id).filter(
                Document.org_id==user.org_id,Document.status=='active',Document.current_revision_id==DocumentRevision.id,
                DocumentRevision.status=='published',DocumentRevision.requires_training.is_(True)).order_by(Document.code).all()
            revisions={rev.id:(rev,doc) for rev,doc in pairs if user_can_access_document(db,user,doc)}
        selected_revs=json.loads(plan_scope.revision_ids) if plan_scope else ([plan.revision_id] if plan and plan.revision_id else ([revision_id] if revision_id else []))
        selected_acts=json.loads(plan_scope.activity_ids) if plan_scope else ([plan.activity_id] if plan and plan.activity_id else ([activity_id] if activity_id and not plan else []))
        if revision_id and revision_id not in revisions:raise HTTPException(404,'Revisão não elegível')
        people_query=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,active=True)
        if not manage(db,user):
            people_query=people_query.filter(LaboratoryPerson.id.in_(supervised_person_ids(db,user)))
        people=people_query.order_by(LaboratoryPerson.name).all()
        linked_ids={p.linked_user_id for p in people if p.linked_user_id}
        users=[]
        if doc_manage(db,user):
            users=(db.query(User).filter(User.org_id==user.org_id,User.active.is_(True),
                   User.deleted_at.is_(None),~User.id.in_(linked_ids))
                   .order_by(User.name).all())
        activities=db.query(CompetencyActivity).filter_by(org_id=user.org_id,active=True).order_by(CompetencyActivity.code).all()
        if activity_id and not plan and activity_id not in {a.id for a in activities}:raise HTTPException(404,'Atividade não disponível neste laboratório')
        if person_id and activity_id and not plan and person_id not in {p.id for p in people}:raise HTTPException(404,'Participante não disponível')
        return render('training_new.html',ctx(request,db,people=people,users=users,
             revisions=revisions,activities=activities,chosen_req=chosen_req,
             selected_revs=selected_revs,selected_acts=selected_acts,plan_scope=plan_scope,modalities=MODALITIES,effectiveness_options=EFFECTIVENESS,
             unavailable_links=any(x not in revisions for x in selected_revs) or any(x not in {a.id for a in activities} for x in selected_acts),
             selected_person=person_id,plan=plan,is_planning=is_planning,
             saved_participants=saved_participants,can_manage=manage(db,user),
             can_doc_manage=doc_manage(db,user)))

    @app.get('/trainings/requirements-preview',response_class=JSONResponse)
    def preview_training_requirements(revision_id:int=0,revision_ids:list[int]=Query([]),participants:list[str]=Query([]),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        """Preview scoped to the current laboratory and document managers.
        This endpoint never changes training or competence records.
        """
        if not can_create(db,user) or not doc_manage(db,user):
            raise HTTPException(403,'Acesso nao autorizado')
        if len(participants)>100 or len(set(participants))!=len(participants):
            raise HTTPException(400,'Participantes invalidos')
        requested=list(dict.fromkeys(revision_ids+([revision_id] if revision_id else [])))
        if not requested or len(requested)>30:raise HTTPException(400,'Selecione até 30 revisões')
        rows=[row for row in pending_doc_rows(db,user) if row[1].id in requested]
        identities=set()
        for token in participants:
            prefix,sep,raw=token.partition(':')
            if not sep or prefix not in ('p','u') or not raw.isdecimal():
                raise HTTPException(400,'Participante invalido')
            if prefix=='p':
                p=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=int(raw),active=True).first()
                if not p:raise HTTPException(404,'Colaborador nao encontrado')
                if not manage(db,user) and p.id not in supervised_person_ids(db,user):
                    raise HTTPException(403,'Sem atribuicao para este colaborador')
                if p.linked_user_id: identities.add(p.linked_user_id)
            else:
                u=db.query(User).filter_by(org_id=user.org_id,id=int(raw),active=True).first()
                if not u or u.deleted_at:raise HTTPException(404,'Usuario nao encontrado')
                identities.add(u.id)
        matches=[{'id':req.id,'document':doc.code+' · Rev. '+rev.revision,'person':u.name} for req,rev,doc,u in rows if req.user_id in identities]
        return {'to_complete':len(matches),'total_pending':len(rows),'remaining':len(rows)-len(matches),'matches':matches}

    @app.post('/trainings')
    def create_training(request:Request,title:str=Form(...),event_date:str=Form(...),
        instructor:str=Form(''),details:str=Form(''),
        activity_id:int=Form(0),revision_id:int=Form(0),activity_ids:list[int]=Form([]),revision_ids:list[int]=Form([]),
        duration_minutes:str=Form(''),modality:str=Form(''),effectiveness:str=Form('not_defined'),
        effectiveness_note:str=Form(''),effectiveness_due:str=Form(''),
        completion_ids:list[int]=Form([]),attendance_confirm:str=Form('no'),
        participants:list[str]=Form([]),confirm_document:str=Form('no'),
        expected_doc_count:int=Form(0),
        operation:str=Form('complete'),plan_id:int=Form(0),
        attachment:UploadFile|None=File(None),attachments:list[UploadFile]=File([]),
        db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not can_create(db,user):raise HTTPException(403,'Sem atribuicao para registrar treinamento')
        title=title.strip();instructor=instructor.strip();details=details.strip()
        if operation not in ('complete','plan'):
            raise HTTPException(400,'Operacao invalida')
        if operation=='plan' and not manage(db,user):
            raise HTTPException(403,'Somente a gestao pode programar treinamentos')
        if not (4<=len(title)<=220 and len(instructor)<=200 and len(details)<=3000):
            raise HTTPException(400,'Confira os campos do treinamento')
        if operation=='complete' and not (2<=len(instructor) and 12<=len(details)):
            raise HTTPException(400,'Treinamento realizado exige instrutor e conteudo')
        try:completed_on=date.fromisoformat(event_date)
        except (TypeError,ValueError):raise HTTPException(400,'Data inválida')
        if operation=='complete' and completed_on>date.today():
            raise HTTPException(400,'Treinamento futuro nao pode ser concluido')
        if operation=='plan' and completed_on<date.today():
            raise HTTPException(400,'Programacao nao pode ter data passada')
        if confirm_document not in ('yes','no'):raise HTTPException(400,'Confirmação inválida')
        if (operation=='complete' and not participants) or len(participants)>100 or len(set(participants))!=len(participants):
            raise HTTPException(400,'Selecione participantes validos (ate 100)')
        act_ids=list(dict.fromkeys(activity_ids+([activity_id] if activity_id else [])))
        rev_ids=list(dict.fromkeys(revision_ids+([revision_id] if revision_id else [])))
        if len(act_ids)>30 or len(rev_ids)>30:raise HTTPException(400,'Limite de 30 atividades e 30 revisões por evento')
        if act_ids and db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,CompetencyActivity.active.is_(True),CompetencyActivity.id.in_(act_ids)).count()!=len(act_ids):
            raise HTTPException(404,'Atividade inválida ou inativa')
        if rev_ids:
            if not doc_manage(db,user):raise HTTPException(403,'Gestão documental necessária para vínculo')
            pairs=db.query(DocumentRevision,Document).join(Document,Document.id==DocumentRevision.document_id).filter(
                DocumentRevision.id.in_(rev_ids),Document.org_id==user.org_id,Document.status=='active',
                Document.current_revision_id==DocumentRevision.id,DocumentRevision.status=='published',DocumentRevision.requires_training.is_(True)).all()
            if len(pairs)!=len(rev_ids) or any(not user_can_access_document(db,user,d) for _,d in pairs):
                raise HTTPException(409,'Revisão não elegível ou sem acesso')
        if operation=='plan' and (confirm_document=='yes' or expected_doc_count!=0 or completion_ids):
            raise HTTPException(400,'Programacao nao pode concluir pendencias')
        if operation=='complete' and attendance_confirm!='yes':raise HTTPException(400,'Confirme a participação efetiva em todo o conteúdo selecionado')
        # Nunca aceitar a baixa antiga baseada somente em contagem.
        if confirm_document=='yes' or expected_doc_count:raise HTTPException(400,'Atualize o formulário para conferir as exigências individualmente')
        if len(completion_ids)>3000 or len(set(completion_ids))!=len(completion_ids):raise HTTPException(400,'Exigências inválidas')
        if duration_minutes.strip():
            try:duration=int(duration_minutes)
            except ValueError:raise HTTPException(400,'Carga horária inválida')
            if not 1<=duration<=60000:raise HTTPException(400,'Carga horária deve estar entre 1 e 60000 minutos')
        else:duration=None
        if modality not in MODALITIES or effectiveness not in EFFECTIVENESS:raise HTTPException(400,'Opção inválida')
        effectiveness_note=effectiveness_note.strip()
        if len(effectiveness_note)>1500:raise HTTPException(400,'Observação de eficácia muito longa')
        due=None
        if operation=='complete':
            if effectiveness_due:
                try:due=date.fromisoformat(effectiveness_due)
                except ValueError:raise HTTPException(400,'Data de eficácia inválida')
            if effectiveness=='planned' and (not due or due<completed_on or len(effectiveness_note)<5):raise HTTPException(400,'Informe data e método da avaliação posterior')
            if effectiveness in ('assessed','not_applicable') and len(effectiveness_note)<5:raise HTTPException(400,'Informe resultado ou justificativa da eficácia')
            if effectiveness!='planned' and due:raise HTTPException(400,'Prazo somente para avaliação posterior')
        if operation=='plan' and (effectiveness!='not_defined' or effectiveness_note or effectiveness_due):raise HTTPException(400,'Eficácia somente na realização')
        uploads=[f for f in ([attachment] if attachment else [])+attachments if f.filename]
        if len(uploads)>10 or (operation=='plan' and uploads):raise HTTPException(400,'Até dez anexos por realização; programação sem anexos')
        people=[];users=[];seen_accounts=set()
        for token in participants:
            prefix,sep,raw=token.partition(':')
            if not sep or prefix not in ('p','u') or not raw.isdecimal():
                raise HTTPException(400,'Participante inválido')
            if prefix=='p':
                p=db.query(LaboratoryPerson).filter_by(id=int(raw),org_id=user.org_id,active=True).first()
                if not p:raise HTTPException(404,'Colaborador não localizado')
                if not manage(db,user) and p.id not in supervised_person_ids(db,user):
                    raise HTTPException(403,'Sem designacao para este colaborador')
                uid=p.linked_user_id
                if uid:
                    u=db.query(User).filter_by(id=uid,org_id=user.org_id,active=True).first()
                    if not u or u.deleted_at:raise HTTPException(409,'Conta vinculada inativa')
                    if uid in seen_accounts:raise HTTPException(409,'Participante repetido')
                    seen_accounts.add(uid)
                people.append((p,uid))
            else:
                if not doc_manage(db,user) or not rev_ids:
                    raise HTTPException(403,'Participante sem cadastro pessoal exige revisão documental')
                u=db.query(User).filter_by(id=int(raw),org_id=user.org_id,active=True).first()
                if not u or u.deleted_at:raise HTTPException(404,'Usuário não localizado')
                if db.query(LaboratoryPerson).filter_by(org_id=user.org_id,linked_user_id=u.id).first():
                    raise HTTPException(409,'Selecione a ficha do colaborador vinculada à conta')
                if u.id in seen_accounts:raise HTTPException(409,'Participante repetido')
                seen_accounts.add(u.id); users.append(u)
        if operation=='plan':
            scheduled=TrainingPlan(org_id=user.org_id,title=title,planned_on=completed_on,
                instructor=instructor,notes=details,activity_id=act_ids[0] if act_ids else None,
                revision_id=rev_ids[0] if rev_ids else None,selected_participants=json.dumps(participants),
                created_by_id=user.id)
            db.add(scheduled);db.flush()
            db.add(TrainingPlanScope(org_id=user.org_id,plan_id=scheduled.id,activity_ids=json.dumps(act_ids),revision_ids=json.dumps(rev_ids),duration_minutes=duration,modality=modality))
            log(db,user.org_id,user.id,'Treinamento programado','training_plan',scheduled.id,
                f'{len(participants)} participante(s) previstos; data {completed_on.isoformat()}')
            db.commit()
            return RedirectResponse('/trainings?scheduled=1',status_code=303)
        source_plan=None
        if plan_id:
            if not manage(db,user):raise HTTPException(403)
            source_plan=db.query(TrainingPlan).filter_by(id=plan_id,org_id=user.org_id).first()
            if not source_plan or source_plan.completed_event_id or source_plan.cancelled_at:
                raise HTTPException(409,'Programacao indisponivel ou ja encerrada')
        # Concluir somente IDs explicitamente confirmados, revalidados no servidor.
        identities={uid for p,uid in people if uid}|{u.id for u in users}
        eligible={req.id:req for req,rev,doc,u in pending_doc_rows(db,user) if req.user_id in identities and rev.id in rev_ids} if completion_ids else {}
        if any(rid not in eligible for rid in completion_ids):raise HTTPException(409,'Uma exigência mudou ou não pertence aos participantes e revisões selecionados. Refaça a conferência.')
        assigned=[eligible[rid] for rid in completion_ids]
        from .models import EvidenceRetentionPolicy
        created_paths=[]
        try:
            rec=EvidenceRecord(org_id=user.org_id,code='TRN-TMP-'+uuid4().hex[:20].upper(),
                title=('Treinamento: '+title)[:300],category='treinamento',event_date=completed_on,
                created_by_id=user.id,notes=('Instrutor: '+instructor+'\n'+details)[:3000])
            db.add(rec);db.flush()
            rec.code=training_code(db,user.org_id)
            policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category='treinamento').first()
            if policy:
                rec.retention_until=add_months(completed_on,policy.months)
                db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                    action='retention_policy_applied',details=f'Política #{policy.id}: {policy.months} meses'))
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                 action='created',details='Registro único de treinamento coletivo / individual'))
            event=TrainingEvent(org_id=user.org_id,title=title,event_date=completed_on,
                instructor=instructor,details=details,activity_id=act_ids[0] if act_ids else None,
                document_revision_id=rev_ids[0] if rev_ids else None,evidence_record_id=rec.id,created_by_id=user.id)
            db.add(event);db.flush()
            db.add(TrainingEventScope(org_id=user.org_id,event_id=event.id,activity_ids=json.dumps(act_ids),revision_ids=json.dumps(rev_ids),duration_minutes=duration,modality=modality,effectiveness=effectiveness,effectiveness_note=effectiveness_note,effectiveness_due=due))
            attendance_by_user={}
            for person,uid in [(p,uid) for p,uid in people]+[(None,u.id) for u in users]:
                matching=[r for r in assigned if r.user_id==uid]
                att=TrainingAttendance(org_id=user.org_id,event_id=event.id,person_id=person.id if person else None,user_id=uid,requirement_id=matching[0].id if matching else None)
                db.add(att);db.flush()
                if uid:attendance_by_user[uid]=att.id
            for req in assigned:
                updated=db.query(TrainingRequirement).filter_by(id=req.id,status='pending').update({'status':'done','completed_at':datetime.utcnow(),'evidence':f'{rec.code} · Evento #{event.id} · {completed_on.isoformat()} · {title}'},synchronize_session=False)
                if updated!=1:raise HTTPException(409,'Exigência alterada durante o registro; nenhuma baixa gravada')
                db.add(TrainingRequirementCompletion(org_id=user.org_id,requirement_id=req.id,attendance_id=attendance_by_user[req.user_id]))
                log(db,user.org_id,user.id,'Treinamento documental concluido pela central','training',req.id,f'Evento #{event.id}, revisão #{req.revision_id}, usuário #{req.user_id}')
            for attachment in uploads:
                name,rel,size,digest,mime=_save_attachment(attachment,user.org_id,rec.id)
                created_paths.append(safe_attachment_path(user.org_id,rec.id,Path(rel).name))
                att=EvidenceAttachment(org_id=user.org_id,record_id=rec.id,
                    original_name=name,relative_path=rel,size_bytes=size,sha256=digest,
                    mime_type=mime,uploaded_by_id=user.id)
                db.add(att);db.flush()
                db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                    action='attachment_created',details=f'{name}; SHA256={digest}'))
            if source_plan:
                changed=db.query(TrainingPlan).filter_by(id=source_plan.id,org_id=user.org_id,completed_event_id=None,cancelled_at=None).update({'completed_event_id':event.id,'completed_at':datetime.utcnow()},synchronize_session=False)
                if changed!=1:raise HTTPException(409,'Programação alterada durante o registro; nenhuma baixa gravada')
                log(db,user.org_id,user.id,'Treinamento programado realizado','training_plan',source_plan.id,
                    f'Evento #{event.id}; data efetiva {completed_on.isoformat()}')
            log(db,user.org_id,user.id,'Treinamento registrado na central','training_event',event.id,
                f'{len(participants)} participante(s); {len(assigned)} exigência(s) documental(is) concluída(s); evidência {rec.code}')
            db.commit()
        except Exception:
            db.rollback()
            for path in created_paths: path.unlink(missing_ok=True)
            raise
        return RedirectResponse(f'/trainings/{event.id}?created=1',status_code=303)

    @app.post('/trainings/plans/{plan_id}/cancel')
    def cancel_training_plan(plan_id:int,request:Request,reason:str=Form(...),
        db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not manage(db,user):raise HTTPException(403)
        plan=db.query(TrainingPlan).filter_by(id=plan_id,org_id=user.org_id).first()
        if not plan:raise HTTPException(404)
        if plan.completed_event_id or plan.cancelled_at:raise HTTPException(409,'Programacao ja encerrada')
        reason=reason.strip()
        if not 12<=len(reason)<=1000:raise HTTPException(400,'Informe o motivo (12 a 1000 caracteres)')
        plan.cancelled_at=datetime.utcnow();plan.cancel_reason=reason
        log(db,user.org_id,user.id,'Programacao de treinamento cancelada','training_plan',plan.id,reason)
        db.commit()
        return RedirectResponse('/trainings?cancelled=1',status_code=303)

    @app.post('/trainings/{event_id}/notes')
    def note_training(event_id:int,request:Request,note:str=Form(...),
        db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not manage(db,user):raise HTTPException(403)
        event=db.query(TrainingEvent).filter_by(id=event_id,org_id=user.org_id).first()
        if not event:raise HTTPException(404)
        if db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind='training',entity_id=event.id).first():raise HTTPException(409,'Treinamento excluído')
        note=note.strip()
        if not 12<=len(note)<=1500:raise HTTPException(400,'Informe justificativa (12 a 1500 caracteres)')
        db.add(TrainingNote(org_id=user.org_id,event_id=event.id,note=note,created_by_id=user.id))
        log(db,user.org_id,user.id,'Adendo de treinamento registrado','training_event',event.id,note)
        db.commit()
        return RedirectResponse(f'/trainings/{event_id}?noted=1',status_code=303)

    @app.post('/trainings/{event_id}/delete')
    def delete_training(event_id:int,request:Request,reason:str=Form(''),confirm:str=Form(''),db:Session=Depends(get_db),user:User=Depends(require_user)):
        if user.role!='master' or not manage(db,user):raise HTTPException(403)
        if confirm!='TESTE' or not 8<=len(reason.strip())<=1000:raise HTTPException(400,'Informe justificativa e confirme TESTE')
        e=db.query(TrainingEvent).filter_by(org_id=user.org_id,id=event_id).first()
        if not e:raise HTTPException(404)
        if db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind='training',entity_id=e.id).first():raise HTTPException(409,'Treinamento já excluído')
        rec=db.query(EvidenceRecord).filter_by(org_id=user.org_id,id=e.evidence_record_id).first()
        if not rec:raise HTTPException(409,'Evidência ausente')
        scope=db.query(TrainingEventScope).filter_by(org_id=user.org_id,event_id=e.id).first()
        attendance=db.query(TrainingAttendance).filter_by(org_id=user.org_id,event_id=e.id).all()
        ids=[a.id for a in attendance];people=[a.person_id for a in attendance if a.person_id]
        activity_ids=event_activity_map(db,user.org_id,[e])[e.id]
        # Never reverse documentary completion, scheduled events or downstream technical decisions implicitly.
        linked=bool(e.document_revision_id or (scope and json.loads(scope.revision_ids)) or any(a.requirement_id for a in attendance))
        linked=linked or bool(db.query(TrainingRequirementCompletion.requirement_id).filter(TrainingRequirementCompletion.org_id==user.org_id,TrainingRequirementCompletion.attendance_id.in_(ids)).first())
        linked=linked or bool(db.query(TrainingPlan.id).filter_by(org_id=user.org_id,completed_event_id=e.id).first())
        linked=linked or bool(db.query(TrainingEffectivenessReview.id).filter_by(org_id=user.org_id,event_id=e.id).first())
        linked=linked or bool(db.query(PersonnelQualification.id).filter_by(org_id=user.org_id,evidence_record_id=rec.id).first())
        from .record_form_models import FormRecordLink, FormRecordAccountLink
        from .equipment_models import EquipmentEvidenceLink
        from .models import EvidenceDispositionReview
        for model in (FormRecordLink,FormRecordAccountLink,EquipmentEvidenceLink,EvidenceDispositionReview):
            if db.query(model.id).filter_by(org_id=user.org_id,record_id=rec.id).first():linked=True

        # Conservative guard: an assessment or technical authorization/follow-up since training may rely on it.
        if people and activity_ids:
            for model,day in ((PersonnelEvaluation,PersonnelEvaluation.evaluated_on),(PersonnelTechnicalAuthorization,PersonnelTechnicalAuthorization.issued_on),(CompetencyFollowup,CompetencyFollowup.event_date)):
                if db.query(model.id).filter(model.org_id==user.org_id,model.person_id.in_(people),model.activity_id.in_(activity_ids),day>=e.event_date).first():linked=True
        if linked:raise HTTPException(409,'Treinamento com vínculos documentais ou registros técnicos posteriores: registre correção formal; exclusão de teste bloqueada.')
        old=rec.code
        db.add(PersonnelExcludedEntry(org_id=user.org_id,kind='training',entity_id=e.id,original_code=old,reason=reason.strip(),user_id=user.id))
        reserved=f'EXC-TRE-{rec.id}'
        if db.query(EvidenceRecord.id).filter_by(org_id=user.org_id,code=reserved).first():reserved=f'EXC-TRE-{rec.id}-{uuid4().hex[:12]}'
        rec.code=reserved
        rec.title=('EXCLUÍDO — '+rec.title)[:300]
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,action='training_test_excluded',details=f'Código original: {old}; {reason.strip()}'))
        log(db,user.org_id,user.id,'Treinamento de teste excluído','training_event',e.id,f'{old}; {reason.strip()}')
        db.commit()
        return RedirectResponse('/trainings',status_code=303)

    @app.get('/trainings/{event_id}',response_class=HTMLResponse)
    def training_detail(event_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        if not allowed_view(db,user):raise HTTPException(403)
        event=db.query(TrainingEvent).filter_by(id=event_id,org_id=user.org_id).first()
        if not event:raise HTTPException(404)
        attendants=db.query(TrainingAttendance).filter_by(org_id=user.org_id,event_id=event_id).all()
        is_manage=manage(db,user)
        excluded_entry=db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind='training',entity_id=event.id).first()
        if excluded_entry and (user.role!='master' or not is_manage):raise HTTPException(404)
        if not is_manage:
            my_person_ids=[p.id for p in db.query(LaboratoryPerson).filter_by(
                org_id=user.org_id,linked_user_id=user.id).all()]
            my_person_ids += supervised_person_ids(db,user)
            attendants=[a for a in attendants if a.user_id==user.id or a.person_id in my_person_ids]
            if not attendants:raise HTTPException(404)
        people={p.id:p for p in db.query(LaboratoryPerson).filter(LaboratoryPerson.org_id==user.org_id,
                LaboratoryPerson.id.in_([a.person_id for a in attendants if a.person_id])).all()}
        users={u.id:u for u in db.query(User).filter(User.org_id==user.org_id,
                User.id.in_([a.user_id for a in attendants if a.user_id])).all()}
        evidence=db.query(EvidenceRecord).filter_by(id=event.evidence_record_id,org_id=user.org_id).first()
        files=db.query(EvidenceAttachment).filter_by(org_id=user.org_id,record_id=event.evidence_record_id).all()
        notes=(db.query(TrainingNote,User).join(User,User.id==TrainingNote.created_by_id)
               .filter(TrainingNote.org_id==user.org_id,TrainingNote.event_id==event.id,
                       User.org_id==user.org_id)
               .order_by(TrainingNote.created_at,TrainingNote.id).all())
        scope=db.query(TrainingEventScope).filter_by(org_id=user.org_id,event_id=event.id).first()
        act_ids=json.loads(scope.activity_ids) if scope else ([event.activity_id] if event.activity_id else [])
        rev_ids=json.loads(scope.revision_ids) if scope else ([event.document_revision_id] if event.document_revision_id else [])
        activities=db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,CompetencyActivity.id.in_(act_ids)).all()
        focus_by_person={}
        if is_manage:
            eligible={a.id for a in activities if a.active}
            for person_id,activity_id in db.query(PersonnelActivityPlan.person_id,PersonnelActivityPlan.activity_id).filter(PersonnelActivityPlan.org_id==user.org_id,PersonnelActivityPlan.active.is_(True),PersonnelActivityPlan.person_id.in_([pid for pid,p in people.items() if p.active]),PersonnelActivityPlan.activity_id.in_(eligible)).all():
                focus_by_person.setdefault(person_id,[]).append(activity_id)
        revisions=[]
        if is_manage or doc_manage(db,user):
            revisions=[(r,d) for r,d in db.query(DocumentRevision,Document).join(Document,Document.id==DocumentRevision.document_id).filter(Document.org_id==user.org_id,DocumentRevision.id.in_(rev_ids)).all() if user_can_access_document(db,user,d)]
        completed={a.id:[] for a in attendants}
        for link in db.query(TrainingRequirementCompletion).filter(TrainingRequirementCompletion.org_id==user.org_id,TrainingRequirementCompletion.attendance_id.in_(completed)).all():completed[link.attendance_id].append(link.requirement_id)
        for a in attendants:
            if a.requirement_id and a.requirement_id not in completed[a.id]:completed[a.id].append(a.requirement_id)
        from .personnel_monitoring_models import TrainingEffectivenessReview
        effectiveness_reviews=db.query(TrainingEffectivenessReview).filter_by(org_id=user.org_id,event_id=event.id).order_by(TrainingEffectivenessReview.id.desc()).all() if is_manage else []
        return render('training_detail.html',ctx(request,db,effectiveness_reviews=effectiveness_reviews,event=event,scope=scope,activities=activities,revisions=revisions,completed=completed,modalities=MODALITIES,effectiveness_options=EFFECTIVENESS,
            attendants=attendants,people=people,users=users,evidence=evidence,files=files,focus_by_person=focus_by_person,
            notes=notes,can_manage=is_manage and not excluded_entry,excluded_entry=excluded_entry,activity_original_codes={x.entity_id:x.original_code for x in db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind="activity").all()}))
