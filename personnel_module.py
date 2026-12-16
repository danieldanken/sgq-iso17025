"""F3.1: cadastro pratico de pessoas e requisitos por atividade.

As associacoes sao PLANEJAMENTO; nao comprovam competencia nem concedem
qualquer autorizacao tecnica. Protecoes por laboratorio e modulo em toda rota.
"""
from datetime import datetime
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_
from .personnel_workflow_models import PersonnelSupervisor, PersonnelTraining, PersonnelEvaluation
from .personnel_workflow import assignment, can_evaluate, can_record_training
from .personnel_authorizations import (person_authorization_context, evaluation_is_current,
    authority_activity_ids_for_person, authority_activity_ids)
from .models import EvidenceAttachment, EvidenceEvent
from .personnel_authorization_models import PersonnelAuthorizationAuthority, PersonnelTechnicalAuthorization, PersonnelFunctionAuthority
from .personnel_models import PersonnelStatusEvent, CompetencyActivityRevision
from .personnel_workflow_models import PersonnelTraining, PersonnelEvaluation
from .database import get_db
from .models import User, Document, DocumentRevision, TrainingRequirement
from .services import user_can_access_document, reconcile_document_distribution
from .personnel_training_links import (may_link,create_formal_link,withdraw_formal_link,
    training_links_for_requirements)
from .personnel_overview import overview_rows, person_overview_cards
from .personnel_matrix import matrix_context
from .personnel_function_evaluators import function_evaluation_scope
from .personnel_models import PersonnelFunctionEvaluator, PersonnelFunctionResponsible, PersonnelFunctionResponsibleMulti, PersonnelExcludedEntry
from .personnel_numbering import activity_code, excluded_training_ids
from .training_center_models import TrainingEvent, TrainingPlan, TrainingPlanScope, TrainingEventScope
from .personnel_monitoring_models import CompetencyFollowup
import json
from .personnel_requirements import FIELDS, split_requirements, structured_form
from . import ai_personnel_guided as personnel_guided
from . import ai_activity_batch as activity_batch
from fastapi.responses import JSONResponse
from .ai_models import AIUsage, AISettings, AIClient
from .ai_module import client_enabled, reason as ai_reason
from .training_center_module import central_participations_for_person, event_activity_map
from .personnel_models import (LaboratoryPerson, CompetencyActivity, PersonnelActivityPlan,
    PersonnelFunctionTemplate, PersonnelFunctionActivity, PersonnelFunctionSpec, PersonnelFunctionMembership, PersonnelActivityDocument, PersonnelMonitoringPolicy)



def document_trainings_for_person(db, user, person, user_has_module):
    """Consulta somente leitura das capacitacoes exigidas pelas revisoes vigentes.

    Acesso estrito: proprio titular, ou Master/Gestor/Auditor com acesso ao
    modulo Documentos. Supervisao de pessoas, isoladamente, nao concede acesso
    a pendencias documentais pessoais de terceiros. Nenhuma linha e criada.
    """
    if person.org_id != user.org_id or person.linked_user_id is None:
        return [], False
    if not user_has_module(db, user, 'documents'):
        return [], False
    if user.role == 'user' and person.linked_user_id != user.id:
        return [], False
    if user.role not in ('user','master','manager','auditor'):
        return [], False
    linked = db.query(User).filter_by(id=person.linked_user_id, org_id=user.org_id).first()
    if linked is None:
        return [], False
    result = (db.query(TrainingRequirement, DocumentRevision, Document)
        .join(DocumentRevision, TrainingRequirement.revision_id == DocumentRevision.id)
        .join(Document, DocumentRevision.document_id == Document.id)
        .filter(TrainingRequirement.user_id == linked.id,
            Document.org_id == user.org_id,
            Document.status == 'active',
            Document.current_revision_id == DocumentRevision.id,
            DocumentRevision.status == 'published',
            DocumentRevision.requires_training.is_(True),
            TrainingRequirement.status.in_(('pending','done')))
        .order_by(Document.code, TrainingRequirement.id).all())
    rows=[]
    for requirement, revision, document in result:
        if not user_can_access_document(db, user, document):
            continue
        rows.append({'id':requirement.id, 'document_id':document.id,
            'code':document.code, 'title':document.title, 'revision':revision.revision,
            'status':requirement.status, 'completed_at':requirement.completed_at,
            'evidence':requirement.evidence or ''})
    rows.sort(key=lambda item: (item['status'] != 'pending', item['code'].casefold(), item['id']))
    return rows, True

def register_personnel_routes(app, require_user, ctx, render, user_has_module, log):
    def permit(db, user, manage=False):
        if not user_has_module(db, user, 'personnel', manage=manage):
            raise HTTPException(403, 'Módulo de Pessoal e Competências não autorizado')
        if manage and user.role not in ('master', 'manager'):
            raise HTTPException(403, 'Somente gestão autorizada pode alterar cadastros')

    def value(raw, label, limit, required=True):
        result = (raw or '').strip()
        if required and not result:
            raise HTTPException(400, f'{label} é obrigatório')
        if len(result) > limit:
            raise HTTPException(400, f'{label} ultrapassa {limit} caracteres')
        return result

    def active_plan_ids(db, org_id, person_id):
        return {x.activity_id for x in db.query(PersonnelActivityPlan).filter_by(
            org_id=org_id, person_id=person_id, active=True).all()}

    def attach_planned(db, user, person, activity_ids, source):
        """Somente planejamento, com acesso por laboratorio e sem copiar evidencias.

        Vinculos anteriormente retirados nao podem ressuscitar autorizacoes.
        """
        if not person.active:
            raise HTTPException(409, 'Colaborador arquivado nao recebe atividades')
        wanted=set(activity_ids)
        if len(wanted)>150:raise HTTPException(400,'Limite de 150 atividades por operacao')
        rows=(db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,
                CompetencyActivity.active.is_(True),CompetencyActivity.id.in_(wanted)).all()) if wanted else []
        if {a.id for a in rows} != wanted:
            raise HTTPException(400,'Atividade invalida, arquivada ou pertencente a outro laboratorio')
        existing={r.activity_id:r for r in db.query(PersonnelActivityPlan).filter_by(
            org_id=user.org_id,person_id=person.id).all()}
        codes={a.id:a.code for a in rows}; added=[]
        for aid in sorted(wanted):
            plan=existing.get(aid)
            if plan and plan.active:continue
            if plan:
                # Retiradas antigas anteriores a este patch podem ter deixado
                # autorizacoes status=active. Encerra antes de reativar o plano.
                retire_plan_authorizations(db,user,person.id,aid,'Atividade novamente planejada apos retirada')
                plan.active=True
            else:
                db.add(PersonnelActivityPlan(org_id=user.org_id,person_id=person.id,activity_id=aid))
            added.append(codes[aid])
        if added:
            log(db,user.org_id,user.id,'Atividades planejadas em lote','lab_person',person.id,
                f'{source}; atividades adicionadas: {", ".join(added)[:1500]}')
        db.flush()
        return len(added)

    def retire_plan_authorizations(db,user,person_id,activity_id,reason):
        valid=db.query(PersonnelTechnicalAuthorization).filter_by(
            org_id=user.org_id,person_id=person_id,activity_id=activity_id,status='active').all()
        now=datetime.utcnow()
        for auth in valid:
            auth.status='withdrawn';auth.withdrawn_at=now;auth.withdrawn_by_id=user.id
            auth.withdrawal_reason=reason
            db.add(EvidenceEvent(org_id=user.org_id,record_id=auth.evidence_record_id,
                user_id=user.id,action='authorization_withdrawn',details=reason[:2000]))
        return len(valid)

    def selected_active_activities(db,user,selected,mandatory=True):
        wanted=set(selected)
        if mandatory and not wanted:raise HTTPException(400,'Escolha ao menos uma atividade')
        if len(wanted)>150:raise HTTPException(400,'Limite de 150 atividades por modelo')
        found=db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,
            CompetencyActivity.active.is_(True),CompetencyActivity.id.in_(wanted)).all() if wanted else []
        if len(found)!=len(wanted):raise HTTPException(400,'Atividade inexistente, inativa ou de outro laboratorio')
        return wanted

    def update_template_links(db,user,profile,activity_ids):
        existing={r.activity_id:r for r in db.query(PersonnelFunctionActivity).filter_by(
            org_id=user.org_id,template_id=profile.id).all()}
        active={a.id for a in db.query(CompetencyActivity).filter_by(org_id=user.org_id,active=True).all()}
        for aid,link in existing.items():
            if aid in active and aid not in activity_ids:db.delete(link)
        for aid in activity_ids-existing.keys():
            db.add(PersonnelFunctionActivity(org_id=user.org_id,template_id=profile.id,activity_id=aid))

    def save_function_evaluator(db,user,profile,raw):
        if raw is None or raw=='__unchanged__':return
        grants=db.query(PersonnelFunctionEvaluator).filter_by(org_id=user.org_id,template_id=profile.id,active_key=1).all()
        old_roles=[g for cls in (PersonnelFunctionResponsible,PersonnelFunctionResponsibleMulti) for g in db.query(cls).filter_by(org_id=user.org_id,template_id=profile.id,active_key=1).all()]
        try:
            vals=raw.split(',')
            fids={int(v.split(':',1)[1]) for v in vals if v.startswith('function:')}
            uids={int(v) for v in vals if not v.startswith('function:') and v.strip() and v!='0'}
        except ValueError:raise HTTPException(400,'Responsável inválido')
        old_fids={g.responsible_template_id for g in old_roles};old_uids={g.user_id for g in grants}
        if fids==old_fids and uids==old_uids:return
        if user.role!='master':raise HTTPException(403,'Designação de avaliador reservada ao Master')
        if len(fids)>100 or len(uids)>1 or profile.id in fids:raise HTTPException(400,'Função responsável inválida ou igual à função avaliada')
        if len(db.query(PersonnelFunctionTemplate).filter(PersonnelFunctionTemplate.org_id==user.org_id,PersonnelFunctionTemplate.active.is_(True),PersonnelFunctionTemplate.id.in_(fids)).all())!=len(fids):raise HTTPException(400,'Função responsável inválida ou inativa')
        for uid in uids:
            target=db.query(User).filter_by(id=uid,org_id=user.org_id,active=True,deleted_at=None).first()
            if not target or target.role not in ('master','manager','user') or not user_has_module(db,target,'personnel'):raise HTTPException(400,'Avaliador deve ter conta ativa e acesso a Pessoal.')
        for old in grants+old_roles:
            old.active_key=None;old.ended_at=datetime.utcnow();old.ended_by_id=user.id
        db.flush()
        for uid in uids:db.add(PersonnelFunctionEvaluator(org_id=user.org_id,template_id=profile.id,user_id=uid,designated_by_id=user.id))
        for i,fid in enumerate(sorted(fids)):
            cls=PersonnelFunctionResponsible if i==0 else PersonnelFunctionResponsibleMulti
            db.add(cls(org_id=user.org_id,template_id=profile.id,responsible_template_id=fid,designated_by_id=user.id))
        log(db,user.org_id,user.id,'Avaliadores por função alterados','personnel_function_template',profile.id,f'Funções anteriores: {sorted(old_fids)}; atuais: {sorted(fids)}; usuários anteriores: {sorted(old_uids)}; atuais: {sorted(uids)}')

    def active_functions(db,user):
        return db.query(PersonnelFunctionTemplate).filter_by(org_id=user.org_id,active=True).order_by(PersonnelFunctionTemplate.name).all()

    def checked_functions(db,user,ids):
        wanted=set(ids)
        if len(wanted)>100:raise HTTPException(400,'Limite de 100 funções')
        if wanted-{f.id for f in active_functions(db,user)}:raise HTTPException(400,'Função inválida ou de outro laboratório')
        return wanted

    def role_activity_ids(db,user,role_ids):
        if not role_ids:return set()
        return {a for (a,) in db.query(PersonnelFunctionActivity.activity_id).join(CompetencyActivity,CompetencyActivity.id==PersonnelFunctionActivity.activity_id).filter(PersonnelFunctionActivity.org_id==user.org_id,PersonnelFunctionActivity.template_id.in_(role_ids),CompetencyActivity.org_id==user.org_id,CompetencyActivity.active.is_(True)).all()}

    def membership_ids(db,user,person_id):
        return {m.template_id for m in db.query(PersonnelFunctionMembership).filter_by(org_id=user.org_id,person_id=person_id,active_key=1).all()}

    def responsible_function_ids(db,user):
        org=user.org_id
        ids={x.template_id for x in db.query(PersonnelFunctionAuthority).filter_by(org_id=org,active=True).all()}
        for cls in (PersonnelFunctionResponsible,PersonnelFunctionResponsibleMulti):
            ids.update(x.responsible_template_id for x in db.query(cls).filter_by(org_id=org,active_key=1).all())
        return ids

    def sync_memberships(db,user,p,wanted):
        existing={m.template_id:m for m in db.query(PersonnelFunctionMembership).filter_by(org_id=user.org_id,person_id=p.id,active_key=1).all()}
        before=set(existing)
        if user.role!='master' and (before^wanted)&responsible_function_ids(db,user):raise HTTPException(403,'Somente Master altera vínculos de funções com responsabilidade técnica designada.')
        # Only add newly applicable plans; a removed function does not silently revoke an individual authorization.
        old_ids=role_activity_ids(db,user,before)
        for fid in before-wanted:
            m=existing[fid];m.active_key=None;m.ended_at=datetime.utcnow();m.ended_by_id=user.id
        for fid in wanted-before:
            db.add(PersonnelFunctionMembership(org_id=user.org_id,person_id=p.id,template_id=fid,started_by_id=user.id))
        new_ids=role_activity_ids(db,user,wanted)
        attach_planned(db,user,p,new_ids,'Funções vinculadas ao colaborador')
        if before!=wanted:
            log(db,user.org_id,user.id,'Funções do colaborador atualizadas','lab_person',p.id,f'Antes: {sorted(before)}; atuais: {sorted(wanted)}; atividades a revisar: {sorted(old_ids-new_ids)}')

    def propagate_function(db,user,profile_id,added):
        if not added:return
        for p in db.query(LaboratoryPerson).join(PersonnelFunctionMembership,PersonnelFunctionMembership.person_id==LaboratoryPerson.id).filter(LaboratoryPerson.org_id==user.org_id,LaboratoryPerson.active.is_(True),PersonnelFunctionMembership.org_id==user.org_id,PersonnelFunctionMembership.template_id==profile_id,PersonnelFunctionMembership.active_key==1).all():
            attach_planned(db,user,p,added,'Novas atividades da função')

    def role_names(db,user):
        out={}
        for m,f in db.query(PersonnelFunctionMembership,PersonnelFunctionTemplate).join(PersonnelFunctionTemplate,PersonnelFunctionTemplate.id==PersonnelFunctionMembership.template_id).filter(PersonnelFunctionMembership.org_id==user.org_id,PersonnelFunctionMembership.active_key==1,PersonnelFunctionTemplate.org_id==user.org_id,PersonnelFunctionTemplate.active.is_(True)).order_by(PersonnelFunctionTemplate.name).all():
            out.setdefault(m.person_id,[]).append(f.name)
        return {pid:'; '.join(names) for pid,names in out.items()}

    def latest_specs(db,user):
        return {r.template_id:r for r in db.query(PersonnelFunctionSpec).filter_by(org_id=user.org_id).order_by(PersonnelFunctionSpec.id).all()}

    def save_spec(db,user,profile,requirements,responsibilities):
        req=value(requirements,'Requisitos gerais',12000,False); resp=value(responsibilities,'Responsabilidades',4000,False)
        old=latest_specs(db,user).get(profile.id)
        if old and (old.requirements,old.responsibilities)==(req,resp):return
        if old or req or resp:
            db.add(PersonnelFunctionSpec(org_id=user.org_id,template_id=profile.id,requirements=req,responsibilities=resp,changed_by_id=user.id))
            log(db,user.org_id,user.id,'Requisitos da função revisados','personnel_function_template',profile.id,'Avaliar impacto sobre as competências individuais quando aplicável.')

    def docs_available(db,user):
        if not user_has_module(db,user,'documents'):return []
        return [d for d in db.query(Document).filter_by(org_id=user.org_id,status='active').order_by(Document.code).all() if user_can_access_document(db,user,d)]

    def update_activity_links(db,user,a,role_ids,doc_ids):
        if role_ids is not None:
            wanted=checked_functions(db,user,role_ids)
            current={r.template_id:r for r in db.query(PersonnelFunctionActivity).filter_by(org_id=user.org_id,activity_id=a.id).all()}
            # Preserve links to archived functions (not editable here).
            active={f.id for f in active_functions(db,user)}
            for fid in (set(current)&active)-wanted:db.delete(current[fid])
            for fid in wanted-set(current):
                db.add(PersonnelFunctionActivity(org_id=user.org_id,template_id=fid,activity_id=a.id))
                propagate_function(db,user,fid,{a.id})
            if (set(current)&active)!=wanted:log(db,user.org_id,user.id,'Funções aplicáveis atualizadas','competency_activity',a.id,f'Antes: {sorted(current)}; atuais: {sorted(wanted)}. Revisar atividades individuais se houver retiradas.')
        if doc_ids is not None:
            wanted=set(doc_ids);allowed={d.id for d in docs_available(db,user)}
            if wanted-allowed or len(wanted)>100:raise HTTPException(400,'Documento inválido ou sem acesso')
            current={r.document_id:r for r in db.query(PersonnelActivityDocument).filter_by(org_id=user.org_id,activity_id=a.id).all()}
            for did in (set(current)&allowed)-wanted:db.delete(current[did])
            for did in wanted-set(current):db.add(PersonnelActivityDocument(org_id=user.org_id,activity_id=a.id,document_id=did))
            if (set(current)&allowed)!=wanted:log(db,user.org_id,user.id,'Referências da atividade atualizadas','competency_activity',a.id,f'Antes: {sorted(current)}; seleção: {sorted(wanted)}')

    def monitoring_policy(db,user):
        return db.query(PersonnelMonitoringPolicy).filter_by(org_id=user.org_id).order_by(PersonnelMonitoringPolicy.id.desc()).first()

    def person_or_404(db, user, pid):
        obj = db.query(LaboratoryPerson).filter_by(id=pid, org_id=user.org_id).first()
        if not obj:
            raise HTTPException(404, 'Pessoa não localizada neste laboratório')
        if not obj.active and not (user.role in ('master','manager') and user_has_module(db,user,'personnel',manage=True)):
            raise HTTPException(404, 'Colaborador arquivado')
        if user.role == 'user' and obj.linked_user_id != user.id and not assignment(db,user,obj.id) and not authority_activity_ids_for_person(db,user,obj.id,user_has_module):
            raise HTTPException(403, 'Consulta restrita ao seu cadastro ou atividades autorizadas')
        return obj

    @app.get('/personnel', response_class=HTMLResponse)
    def personnel_home(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
        permit(db, user)
        if request.query_params.get('sgqpage') == 'matriz':
            if user.role not in ('master','manager'):
                raise HTTPException(403, 'Matriz gerencial restrita a Master e gerente com acesso ao módulo')
            return render('personnel_matrix.html', ctx(request,db,role_names=role_names(db,user),**matrix_context(db,user,user_has_module,request.query_params)))
        manage = user.role in ('master','manager') and user_has_module(db,user,'personnel',manage=True)
        archived = request.query_params.get('view') == 'archived' and manage
        q = db.query(LaboratoryPerson).filter(LaboratoryPerson.org_id == user.org_id,
             LaboratoryPerson.active.is_(not archived))
        if user.role == 'user':
            # O filtro reproduz o acesso da ficha individual sem novas permissoes:
            # proprio usuario, supervisao ativa ou autoridade delegada em
            # atividade planejada. Todos os vinculos pertencem ao laboratorio.
            team_ids = {pid for (pid,) in db.query(PersonnelSupervisor.person_id).filter_by(
                org_id=user.org_id,user_id=user.id,active=True).all()}
            delegated_ids = set()
            if user.active and user.deleted_at is None:
                granted_ids = authority_activity_ids(db,user,user_has_module)
                if granted_ids:
                    delegated_ids = {pid for (pid,) in db.query(PersonnelActivityPlan.person_id).filter(
                        PersonnelActivityPlan.org_id == user.org_id,
                        PersonnelActivityPlan.active.is_(True),
                        PersonnelActivityPlan.activity_id.in_(granted_ids)).all()}
            q = q.filter(or_(LaboratoryPerson.linked_user_id == user.id,
                             LaboratoryPerson.id.in_(team_ids | delegated_ids)))
        people = q.order_by(LaboratoryPerson.active.desc(),LaboratoryPerson.name).all()
        activities = (db.query(CompetencyActivity).filter_by(org_id=user.org_id, active=True)
                      .order_by(CompetencyActivity.code).all())
        users = (db.query(User).filter(User.org_id == user.org_id,User.active.is_(True),User.deleted_at.is_(None))
                 .order_by(User.name).all()) if manage else []
        links = (db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,active=True).all())
        link_counts = {}
        active_activity_ids={a.id for a in activities}
        for link in links:
            if link.activity_id in active_activity_ids:
                link_counts[link.person_id] = link_counts.get(link.person_id, 0) + 1
        fscope=function_evaluation_scope(db,user,user_has_module)
        progress_rows,progress_totals,rows_by_person=overview_rows(db,user,people,manage,user_has_module,function_scope=fscope)
        function_tasks=[]
        if fscope:
            task_people=db.query(LaboratoryPerson).filter(LaboratoryPerson.org_id==user.org_id,LaboratoryPerson.id.in_(fscope),LaboratoryPerson.active.is_(True)).all()
            task_rows,_,_=overview_rows(db,user,task_people,manage,user_has_module,function_scope=fscope)
            function_tasks=[r for r in task_rows if r['person_id'] not in {p.id for p in people} and r['activity_id'] in fscope.get(r['person_id'],set()) and r['stage'] in ('preparation','development','evaluation')]
        progress_people=person_overview_cards(people,rows_by_person)
        team_dashboard=[]
        if manage and not archived and (request.query_params.get('sgqpage')=='equipe' or (not request.query_params.get('sgqpage') and request.query_params.get('sgqfilter') not in (None,'evaluation','authorization'))):
            team_dashboard=[('Sem atividades planejadas',sum(not r['total'] for r in progress_people),'neutral','/personnel?sgqpage=equipe&sgqfilter=unplanned#sgq-team'),('Autorizações expiradas (consultar autorizações)',progress_totals['expired'],'bad','/personnel?sgqpage=autorizacoes#sgq-team')]
            if manage:
                from .personnel_monitoring import dashboard_tasks
                mine,team=[],[]
                if user_has_module(db,user,'documents',manage=True):
                    from .models import TrainingRequirement,DocumentRevision,Document
                    from .services import user_can_access_document, reconcile_document_distribution
                    pending_docs=(db.query(TrainingRequirement,Document).join(DocumentRevision,TrainingRequirement.revision_id==DocumentRevision.id).join(Document,DocumentRevision.document_id==Document.id).join(User,TrainingRequirement.user_id==User.id).filter(Document.org_id==user.org_id,User.org_id==user.org_id,User.deleted_at.is_(None),User.active.is_(True),Document.status=='active',Document.current_revision_id==DocumentRevision.id,DocumentRevision.status=='published',DocumentRevision.requires_training.is_(True),TrainingRequirement.status=='pending').all())
                    team_dashboard.append(('Exigências documentais de treinamento',sum(user_can_access_document(db,user,d) for _,d in pending_docs),'warn','/trainings#training-requirements'))
                dashboard_tasks(db,user,user_has_module,mine,team)
                team_dashboard.extend((r['title'],r['count'],'bad' if r['urgent'] else 'warn',r['href']) for r in mine+team)
        return render('personnel_home.html',ctx(request,db,team_dashboard=team_dashboard,people=people,activities=activities,function_tasks=function_tasks,
                        link_counts=link_counts,users=users,can_manage=manage,show_archived=archived,
                        progress_rows=progress_rows,progress_totals=progress_totals,
                        progress_people=progress_people, role_names=role_names(db,user), role_options=active_functions(db,user) if manage else []))

    @app.post('/personnel')
    def create_person(request: Request, name: str = Form(...), function: str = Form(''),
                      area: str = Form(''), relation: str = Form('employee'),
                      linked_user_id: str = Form(''), notes: str = Form(''), function_ids:list[int]=Form([]),
                      db: Session = Depends(get_db), user: User = Depends(require_user)):
        permit(db,user,manage=True)
        name = value(name,'Nome',200)
        wanted=checked_functions(db,user,function_ids)
        function = value(function,'Cargo',160,not bool(wanted)) or 'Consultar funções vinculadas'
        area = value(area,'Área',120,False)
        notes = value(notes,'Observações',2000,False)
        if relation not in ('employee','outsourced','other'):
            raise HTTPException(400,'Tipo de vínculo inválido')
        uid = None
        if linked_user_id.strip():
            try: uid = int(linked_user_id)
            except ValueError: raise HTTPException(400,'Usuário vinculado inválido')
            target = db.query(User).filter_by(id=uid,org_id=user.org_id,active=True).first()
            if not target or target.deleted_at is not None:
                raise HTTPException(400,'O usuário vinculado não pertence a este laboratório')
            if db.query(LaboratoryPerson).filter_by(org_id=user.org_id,linked_user_id=uid).first():
                raise HTTPException(409,'Este usuário já está vinculado a um colaborador')
        obj = LaboratoryPerson(org_id=user.org_id,name=name,function=function,area=area or None,
                               relation=relation,linked_user_id=uid,notes=notes or None)
        db.add(obj)
        try:
            db.flush()
            sync_memberships(db,user,obj,wanted)
            log(db,user.org_id,user.id,'Pessoa cadastrada','lab_person',obj.id,f'Função: {function}')
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409,'Cadastro duplicado. Confira o vínculo com o usuário.')
        return RedirectResponse(f'/personnel/{obj.id}',status_code=303)

    @app.get('/personnel/{person_id}',response_class=HTMLResponse)
    def detail(person_id: int, request: Request, db: Session=Depends(get_db), user: User=Depends(require_user)):
        permit(db,user)
        fscope=function_evaluation_scope(db,user,user_has_module)
        requested=request.query_params.get('atividade','')
        role_focus=request.query_params.get('foco')=='1' and requested.isdecimal() and len(requested)<=18 and int(requested) in fscope.get(person_id,set())
        role_only=False
        try:p=person_or_404(db,user,person_id)
        except HTTPException as err:
            if err.status_code!=403 or not role_focus:raise
            p=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=person_id,active=True).first()
            if not p:raise HTTPException(404,'Pessoa não encontrada')
            role_only=True
        manage = user.role in ('master','manager') and user_has_module(db,user,'personnel',manage=True)
        plans = db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,person_id=p.id,active=True).all()
        ids = {x.activity_id for x in plans}
        authority_only=(user.role=='user' and p.linked_user_id!=user.id and
                        not assignment(db,user,p.id))
        if authority_only or role_only:
            scopes=authority_activity_ids_for_person(db,user,p.id,user_has_module)
            if role_focus:scopes=scopes|{int(requested)}
            ids &= scopes
        assigned = (db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,
                       CompetencyActivity.id.in_(ids)).order_by(CompetencyActivity.code).all()) if ids else []
        available = (db.query(CompetencyActivity).filter(CompetencyActivity.org_id==user.org_id,
                     CompetencyActivity.active.is_(True), ~CompetencyActivity.id.in_(ids))
                     .order_by(CompetencyActivity.code).all()) if manage else []
        users = (db.query(User).filter(User.org_id==user.org_id,User.active.is_(True),
                 User.deleted_at.is_(None)).order_by(User.name).all()) if manage else []
        linked_account = db.query(User).filter_by(org_id=user.org_id,id=p.linked_user_id).first() if p.linked_user_id else None
        supervisors = db.query(PersonnelSupervisor).filter_by(
            org_id=user.org_id,person_id=p.id,active=True).all()
        supervisor_names = {x.id:x.name for x in db.query(User).filter(User.org_id==user.org_id).all()}
        training_query=db.query(PersonnelTraining).filter_by(org_id=user.org_id,person_id=p.id)
        evaluation_query=db.query(PersonnelEvaluation).filter_by(org_id=user.org_id,person_id=p.id)
        if authority_only or role_only:
            training_query=training_query.filter(PersonnelTraining.activity_id.in_(ids))
            evaluation_query=evaluation_query.filter(PersonnelEvaluation.activity_id.in_(ids))
        trainings=training_query.order_by(PersonnelTraining.completed_on.desc(),PersonnelTraining.id.desc()).all()
        evaluations=evaluation_query.order_by(PersonnelEvaluation.evaluated_on.desc(),PersonnelEvaluation.id.desc()).all()
        central_trainings=central_participations_for_person(
            db,user.org_id,p.id,ids if authority_only or role_only else None)
        current_status = {}
        for e in evaluations:
            if e.activity_id not in current_status:
                current_status[e.activity_id] = (e.outcome if evaluation_is_current(db,user.org_id,e.activity_id,e,p.id)
                    else 'review_required')
        recids=[x.evidence_record_id for x in trainings]+[x.evidence_record_id for x in evaluations]
        attached = db.query(EvidenceAttachment).filter(EvidenceAttachment.org_id==user.org_id,
            EvidenceAttachment.record_id.in_(recids)).all() if recids else []
        attachment_by_record = {a.record_id:a for a in attached}
        auth_context = person_authorization_context(db,user,p,assigned,user_has_module)
        status_events = db.query(PersonnelStatusEvent).filter_by(org_id=user.org_id,person_id=p.id).order_by(
            PersonnelStatusEvent.occurred_at.desc(), PersonnelStatusEvent.id.desc()).all() if manage else []
        copy_sources=[]; function_profiles=[]
        if manage and p.active:
            copy_sources=db.query(LaboratoryPerson).filter(LaboratoryPerson.org_id==user.org_id,
                LaboratoryPerson.active.is_(True),LaboratoryPerson.id!=p.id).order_by(LaboratoryPerson.name).all()
            function_profiles=db.query(PersonnelFunctionTemplate).filter_by(
                org_id=user.org_id,active=True).order_by(PersonnelFunctionTemplate.name).all()
        document_trainings, document_trainings_visible = document_trainings_for_person(
            db, user, p, user_has_module)
        link_manage = bool(p.active and document_trainings_visible and may_link(db,user,user_has_module))
        active_training_links, historical_training_links = training_links_for_requirements(
            db,user.org_id,p.id,[t['id'] for t in document_trainings])
        _,_,progress_by_person=overview_rows(db,user,[p],manage,user_has_module,function_scope=fscope)
        activity_progress=progress_by_person.get(p.id,[])
        focused=None
        if request.query_params.get('foco')=='1':
            selected=request.query_params.get('atividade','')
            focused=next((r for r in activity_progress if str(r['activity_id'])==selected),None)
            if focused is None:raise HTTPException(404,'Atividade não encontrada nesta ficha.')
        # SGQIA_FQ_RECORD_V2_09862: consulta a ACL de cada registro antes de exibi-lo.
        from .record_form_links import person_records_for_profile
        form_record_rows=person_records_for_profile(db,user,p,user_has_module)
        return render('personnel_detail.html',ctx(request,db,p=p,assigned=assigned,
                      activity_progress=activity_progress,focused=focused,role_only=role_only,form_record_rows=form_record_rows, can_view_qualifications=(user.role in ('master','manager') or (user.role=='user' and p.linked_user_id==user.id)),
                      copy_sources=copy_sources,function_profiles=function_profiles,
                      role_history=[(m,f) for m,f in db.query(PersonnelFunctionMembership,PersonnelFunctionTemplate).join(PersonnelFunctionTemplate,PersonnelFunctionTemplate.id==PersonnelFunctionMembership.template_id).filter(PersonnelFunctionMembership.org_id==user.org_id,PersonnelFunctionMembership.person_id==p.id,PersonnelFunctionTemplate.org_id==user.org_id).order_by(PersonnelFunctionMembership.id.desc()).all()] if not authority_only else [],
                      role_ids=membership_ids(db,user,p.id) if not authority_only else set(), role_plan_ids=role_activity_ids(db,user,membership_ids(db,user,p.id)) if not authority_only else set(), role_specs=latest_specs(db,user) if not authority_only else {},
                      available=available,users=users,linked_account=linked_account,can_manage=manage,
                      supervisors=supervisors,supervisor_names=supervisor_names,
                      current_status=current_status,
                      trainings=trainings,central_trainings=central_trainings,evaluations=evaluations,
                      central_activity_map=event_activity_map(db,user.org_id,[e for _,e in central_trainings]),
                      document_trainings=document_trainings,
                      document_trainings_visible=document_trainings_visible,
                      can_link_document_training=link_manage,
                      active_training_links=active_training_links,
                      historical_training_links=historical_training_links,
                      document_training_pending=sum(t['status']=='pending' for t in document_trainings),
                      document_training_done=sum(t['status']=='done' for t in document_trainings),
                      attachment_by_record=attachment_by_record,
                      can_record_training=can_record_training(db,user,p,user_has_module),
                      can_evaluate=can_evaluate(db,user,p,user_has_module),
                      status_events=status_events,
                      drive_pending=request.query_params.get('drive_pending')=='1',
                      **auth_context))

    @app.post('/personnel/{person_id}/edit')
    def update_person(person_id: int, request: Request,name:str=Form(...),function:str=Form(''),
                      area:str=Form(''),relation:str=Form('employee'),notes:str=Form(''),
                      linked_user_id:str=Form(''), function_ids:list[int]=Form([]), functions_present:bool=Form(False),
                      db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        p = person_or_404(db,user,person_id)
        if not p.active:raise HTTPException(409,'Reative a pessoa antes de editar o cadastro')
        if relation not in ('employee','outsourced','other'):
            raise HTTPException(400,'Opção inválida')
        uid = None
        if linked_user_id.strip():
            try: uid=int(linked_user_id)
            except ValueError: raise HTTPException(400,'Usuário inválido')
            u=db.query(User).filter_by(org_id=user.org_id,id=uid).first()
            if not u or u.deleted_at is not None or (not u.active and uid!=p.linked_user_id):
                raise HTTPException(400,'Usuario de outro laboratorio ou inativo')
            duplicate=(db.query(LaboratoryPerson).filter(LaboratoryPerson.org_id==user.org_id,
                       LaboratoryPerson.linked_user_id==uid,LaboratoryPerson.id!=p.id).first())
            if duplicate: raise HTTPException(409,'Usuário já vinculado a outra pessoa')
        if p.linked_user_id and uid!=p.linked_user_id:
            existing=db.query(User).filter_by(id=p.linked_user_id,org_id=user.org_id).first()
            if existing and existing.active:
                raise HTTPException(409,'Desative primeiro a conta SGQIA antiga em Usuarios antes de desvincula-la')
        if user.role!='master' and uid!=p.linked_user_id and membership_ids(db,user,p.id)&responsible_function_ids(db,user):raise HTTPException(403,'Somente Master altera a conta vinculada a uma função com responsabilidade técnica.')
        original=f'Nome: {p.name}; função: {p.function}; ativo: {p.active}'
        wanted=checked_functions(db,user,function_ids) if functions_present else None
        p.name=value(name,'Nome',200);p.function=value(function,'Cargo',160,not bool(wanted)) or 'Consultar funções vinculadas'
        if wanted is not None:sync_memberships(db,user,p,wanted)
        p.area=value(area,'Área',120,False) or None
        p.notes=value(notes,'Observações',2000,False) or None
        p.relation=relation;p.linked_user_id=uid
        p.updated_at=datetime.utcnow()
        log(db,user.org_id,user.id,'Cadastro de pessoa atualizado','lab_person',p.id,original)
        try:db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Vínculo de usuário duplicado')
        return RedirectResponse(f'/personnel/{person_id}',status_code=303)

    @app.post('/personnel/{person_id}/archive')
    def archive_person(person_id:int,request:Request,reason:str=Form(...),
                       db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        p=person_or_404(db,user,person_id)
        if not p.active:raise HTTPException(409,'Pessoa ja arquivada')
        reason=value(reason,'Motivo do desligamento',1000)
        if len(reason)<8:raise HTTPException(400,'Informe pelo menos 8 caracteres no motivo')
        linked=db.query(User).filter_by(id=p.linked_user_id,org_id=user.org_id).first() if p.linked_user_id else None
        if linked:
            if linked.id==user.id:raise HTTPException(409,'Nao e permitido desativar a propria conta')
            if linked.role=='master':
                if user.role!='master':raise HTTPException(403,'Somente Master pode desligar outro Master')
                others=db.query(User).filter(User.org_id==user.org_id,User.role=='master',
                    User.active.is_(True),User.deleted_at.is_(None),User.id!=linked.id).count()
                if not others:raise HTTPException(409,'O laboratorio precisa manter pelo menos um Master ativo')
            linked.active=False  # current_user valida active em toda requisicao, inclusive sessoes antigas
            db.query(PersonnelSupervisor).filter_by(org_id=user.org_id,user_id=linked.id,active=True).update(
                {PersonnelSupervisor.active:False},synchronize_session=False)
            db.query(PersonnelAuthorizationAuthority).filter_by(org_id=user.org_id,user_id=linked.id,active=True).update(
                {PersonnelAuthorizationAuthority.active:False},synchronize_session=False)
        db.query(PersonnelSupervisor).filter_by(org_id=user.org_id,person_id=p.id,active=True).update(
            {PersonnelSupervisor.active:False},synchronize_session=False)
        # Evita que autorizações anteriores voltem a valer caso a pessoa seja reativada.
        outstanding=db.query(PersonnelTechnicalAuthorization).filter_by(
            org_id=user.org_id,person_id=p.id,status='active').all()
        now=datetime.utcnow()
        for auth in outstanding:
            auth.status='withdrawn';auth.withdrawn_at=now;auth.withdrawn_by_id=user.id
            auth.withdrawal_reason=f'Desligamento/arquivamento: {reason}'
            db.add(EvidenceEvent(org_id=user.org_id,record_id=auth.evidence_record_id,user_id=user.id,
                action='authorization_withdrawn',details=auth.withdrawal_reason[:2000]))
        if linked:
            reconcile_document_distribution(db,user.org_id)
        
        for membership in db.query(PersonnelFunctionMembership).filter_by(org_id=user.org_id,person_id=p.id,active_key=1).all():
            membership.active_key=None;membership.ended_at=datetime.utcnow();membership.ended_by_id=user.id
        p.active=False;p.updated_at=now
        db.add(PersonnelStatusEvent(org_id=user.org_id,person_id=p.id,user_id=user.id,
            action='archived',reason=reason))
        log(db,user.org_id,user.id,'Colaborador arquivado','lab_person',p.id,
            f'Motivo: {reason}; conta desativada={bool(linked)}; autorizacoes retiradas={len(outstanding)}')
        db.commit()
        return RedirectResponse('/personnel?view=archived',status_code=303)

    @app.post('/personnel/{person_id}/restore')
    def restore_person(person_id:int,request:Request,reason:str=Form(...),
                       db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        p=person_or_404(db,user,person_id)
        if p.active:raise HTTPException(409,'Pessoa ja ativa')
        reason=value(reason,'Motivo da reativacao',1000)
        if len(reason)<8:raise HTTPException(400,'Informe pelo menos 8 caracteres no motivo')
        p.active=True;p.updated_at=datetime.utcnow()
        db.add(PersonnelStatusEvent(org_id=user.org_id,person_id=p.id,user_id=user.id,
            action='restored',reason=reason))
        log(db,user.org_id,user.id,'Colaborador reativado sem restaurar acessos','lab_person',p.id,reason)
        db.commit()
        return RedirectResponse(f'/personnel/{p.id}',status_code=303)

    @app.get('/personnel-activities',response_class=HTMLResponse)
    def activities_view(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user)
        # usuários comuns não consultam cadastros gerais de outras funções.
        if user.role=='user':raise HTTPException(403,'Catálogo de atividades restrito à gestão')
        manage=user.role in ('master','manager') and user_has_module(db,user,'personnel',manage=True)
        archived=request.query_params.get('view')=='archived' and manage
        activities=db.query(CompetencyActivity).filter_by(org_id=user.org_id,active=not archived).order_by(CompetencyActivity.code).all()
        revisions=db.query(CompetencyActivityRevision).filter_by(org_id=user.org_id).order_by(
            CompetencyActivityRevision.changed_at.desc()).all() if manage else []
        revision_counts={};revisions_by_activity={}
        for r in revisions:
            revision_counts[r.activity_id]=revision_counts.get(r.activity_id,0)+1
            revisions_by_activity.setdefault(r.activity_id,[]).append(r)
        ai_available=manage and not request.session.get('impersonating') and client_enabled(db,user)
        client=db.get(AIClient,user.org_id) if ai_available else None
        return render('personnel_activities.html',ctx(request,db,activities=activities,
                        personnel_ai_available=ai_available, personnel_ai_why=ai_reason(db,db.get(AISettings,1),client) if client else '', personnel_ai_mode=client.mode if client else 'private', personnel_ai_questions=personnel_guided.QUESTIONS, personnel_ai_fields=list(personnel_guided.FIELDS.items()),
                        can_manage=manage,show_archived=archived,excluded_activities={x.entity_id:x for x in db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind="activity").all()},revision_counts=revision_counts,
                        revisions_by_activity=revisions_by_activity, requirement_fields=FIELDS, role_options=active_functions(db,user), role_specs=latest_specs(db,user), role_links={a.id:{r.template_id for r in db.query(PersonnelFunctionActivity).filter_by(org_id=user.org_id,activity_id=a.id).all()} for a in activities}, doc_options=docs_available(db,user), doc_links={a.id:{r.document_id for r in db.query(PersonnelActivityDocument).filter_by(org_id=user.org_id,activity_id=a.id).all()} for a in activities}, policy=monitoring_policy(db,user), requirements_by_activity={a.id:split_requirements(a.requirements) for a in activities}))

    @app.post('/personnel-activities')
    def create_activity(request:Request,code:str=Form(''),title:str=Form(...),requirements:str=Depends(structured_form),ai_usage_id:int=Form(0),ai_share_confirm:bool=Form(False), function_ids:list[int]=Form([]), document_ids:list[int]=Form([]),
                        db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        code=value(code,'Código',60,False).upper()
        if not code:
            code=activity_code(db,user.org_id,[d.code for d in docs_available(db,user) if d.id in document_ids])
        if code.startswith('EXC-ATV-'):raise HTTPException(400,'Prefixo reservado')
        title=value(title,'Atividade',220)
        requirements=value(requirements,'Requisitos de competência',12000)
        if ai_usage_id:
            if request.session.get('impersonating'):raise HTTPException(403,'Proposta de IA indisponível no acesso assistido')
            usage=db.query(AIUsage).filter_by(id=ai_usage_id,org_id=user.org_id,user_id=user.id,state='completed').filter(AIUsage.topic.in_([personnel_guided.TOPIC,activity_batch.TOPIC])).first()
            if not usage:raise HTTPException(403,'Consulta de IA inválida para este usuário')
            if usage.topic==activity_batch.TOPIC:
                if not ai_share_confirm:raise HTTPException(400,'Confirme que os requisitos revisados podem ser registrados e compartilhados no laboratório.')
                request.app.state.verify_activity_batch(request,db,user,ai_usage_id)
        obj=CompetencyActivity(org_id=user.org_id,code=code,title=title,requirements=requirements)
        db.add(obj)
        try:
            db.flush()
            update_activity_links(db,user,obj,function_ids,document_ids)
            log(db,user.org_id,user.id,'Requisitos de atividade cadastrados','competency_activity',obj.id,code)
            if ai_usage_id:log(db,user.org_id,user.id,'Cadastro de atividade com proposta de IA revisada','competency_activity',obj.id,f'Consulta {ai_usage_id}; modelo {usage.model}; modalidade {usage.mode}')
            db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Código de atividade já cadastrado neste laboratório')
        if ai_usage_id and usage.topic==activity_batch.TOPIC and request.headers.get('accept')=='application/json':
            return JSONResponse({'id':obj.id,'code':obj.code,'title':obj.title},headers={'Cache-Control':'no-store'})
        return RedirectResponse('/personnel-activities',status_code=303)

    @app.post('/personnel-activities/batch')
    def create_activity_batch(request:Request,rows_json:str=Form(...),ai_usage_id:int=Form(...),confirmed:bool=Form(False),
                              db:Session=Depends(get_db),user:User=Depends(require_user)):
        import json
        permit(db,user,manage=True)
        if not confirmed or request.session.get('impersonating'):raise HTTPException(403,'Confirme a revisão e o compartilhamento dos requisitos.')
        usage=db.query(AIUsage).filter_by(id=ai_usage_id,org_id=user.org_id,user_id=user.id,state='completed',topic=activity_batch.TOPIC).first()
        if not usage:raise HTTPException(403,'Consulta documental inválida.')
        refs=request.app.state.verify_activity_batch(request,db,user,ai_usage_id)
        if len(rows_json)>500000:raise HTTPException(400,'Lista extensa demais.')
        try:rows=json.loads(rows_json)
        except ValueError:raise HTTPException(400,'Lista inválida.')
        if not isinstance(rows,list) or not 1<=len(rows)<=20:raise HTTPException(400,'Selecione de 1 a 20 atividades.')
        existing=db.query(CompetencyActivity).filter_by(org_id=user.org_id).all()
        deleted_ids={x.entity_id for x in db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind='activity').all()}
        titles={a.title.strip().casefold() for a in existing if a.id not in deleted_ids}
        created=[]
        try:
            for row in rows:
                if not isinstance(row,dict) or set(row)!={'title','fields','function_ids'} or not isinstance(row['title'],str) or not isinstance(row['fields'],dict) or not isinstance(row['function_ids'],list):raise HTTPException(400,'Linha inválida.')
                title=value(row['title'],'Atividade',220)
                if title.casefold() in titles:raise HTTPException(409,'Atividade já cadastrada: '+title)
                titles.add(title.casefold())
                fields=row['fields']
                if set(fields)!={k for k,_ in FIELDS} or any(not isinstance(v,str) for v in fields.values()):raise HTTPException(400,'Requisitos inválidos.')
                if not fields['evaluation'].strip():raise HTTPException(400,'Informe o critério de avaliação de '+title)
                if any(type(x) is not int for x in row['function_ids']):raise HTTPException(400,'Função inválida.')
                requirements=value(structured_form(requirements='',req_structured='1',**{'req_'+k:v for k,v in fields.items()}),'Requisitos',12000)
                code=activity_code(db,user.org_id,[d.code for d in docs_available(db,user) if d.id in {ref['id'] for ref in refs}])
                obj=CompetencyActivity(org_id=user.org_id,code=code,title=title,requirements=requirements);db.add(obj);db.flush()
                update_activity_links(db,user,obj,row['function_ids'],[ref['id'] for ref in refs])
                log(db,user.org_id,user.id,'Cadastro de atividade com proposta de IA revisada','competency_activity',obj.id,f'Consulta {ai_usage_id}; cadastro em lote; {code}')
                created.append({'id':obj.id,'code':code,'title':title})
            db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Conflito de cadastro; nenhuma atividade do lote foi gravada.')
        except Exception:db.rollback();raise
        return JSONResponse({'created':created},headers={'Cache-Control':'no-store'})

    @app.post('/personnel-activities/{activity_id}/edit')
    def edit_activity(activity_id:int,request:Request,title:str=Form(...),requirements:str=Depends(structured_form),
                      reason:str=Form(''),impact:str=Form('technical'), function_ids:list[int]=Form([]), document_ids:list[int]=Form([]), links_present:bool=Form(False),
                      db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        a=db.query(CompetencyActivity).filter_by(org_id=user.org_id,id=activity_id,active=True).first()
        if not a:raise HTTPException(404,'Atividade ativa nao encontrada')
        title=value(title,'Atividade',220);requirements=value(requirements,'Requisitos',12000)
        reason=value(reason,'Motivo da alteracao',1000,False)
        if links_present:update_activity_links(db,user,a,function_ids,document_ids)
        if title==a.title and requirements==a.requirements:
            db.commit()
            return RedirectResponse('/personnel-activities',status_code=303)
        if impact not in ('technical','editorial'):
            raise HTTPException(400,'Classificacao de impacto invalida')
        requirements_changed=requirements!=a.requirements
        technical=(requirements_changed or title!=a.title) and impact=='technical'
        if (requirements_changed or technical) and len(reason)<8:
            raise HTTPException(400,'Para alterar requisitos, informe o motivo (minimo 8 caracteres)')
        db.add(CompetencyActivityRevision(org_id=user.org_id,activity_id=a.id,changed_by_id=user.id,
            old_title=a.title,new_title=title,old_requirements=a.requirements,
            new_requirements=requirements,reason=reason or 'Ajuste de denominacao',technical_change=technical))
        a.title=title;a.requirements=requirements
        log(db,user.org_id,user.id,'Atividade/requisitos atualizados','competency_activity',a.id,
            f'{a.code}; revisao tecnica={technical}; {reason[:200]}')
        db.commit()
        return RedirectResponse('/personnel-activities',status_code=303)

    @app.post('/personnel-activities/{activity_id}/archive')
    def archive_activity(activity_id:int,request:Request,reason:str=Form(...),
                         db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        a=db.query(CompetencyActivity).filter_by(org_id=user.org_id,id=activity_id,active=True).first()
        if not a:raise HTTPException(404,'Atividade ativa nao encontrada')
        reason=value(reason,'Motivo do arquivamento',1000)
        if len(reason)<8:raise HTTPException(400,'Informe motivo com ao menos 8 caracteres')
        a.active=False
        db.query(PersonnelFunctionAuthority).filter_by(org_id=user.org_id,activity_id=a.id,active=True).update({PersonnelFunctionAuthority.active:False},synchronize_session=False)
        db.query(PersonnelAuthorizationAuthority).filter_by(org_id=user.org_id,activity_id=a.id,active=True).update(
            {PersonnelAuthorizationAuthority.active:False},synchronize_session=False)
        outstanding=db.query(PersonnelTechnicalAuthorization).filter_by(
            org_id=user.org_id,activity_id=a.id,status='active').all()
        now=datetime.utcnow()
        for auth in outstanding:
            auth.status='withdrawn';auth.withdrawn_at=now;auth.withdrawn_by_id=user.id
            auth.withdrawal_reason=f'Atividade arquivada: {reason}'
            db.add(EvidenceEvent(org_id=user.org_id,record_id=auth.evidence_record_id,user_id=user.id,
                action='authorization_withdrawn',details=auth.withdrawal_reason[:2000]))
        log(db,user.org_id,user.id,'Atividade arquivada','competency_activity',a.id,
            f'{a.code}; {reason}; autorizacoes retiradas={len(outstanding)}')
        db.commit()
        return RedirectResponse('/personnel-activities?view=archived',status_code=303)

    @app.post('/personnel-activities/{activity_id}/delete')
    def delete_unused_activity(activity_id:int,request:Request,reason:str=Form(''),confirm:str=Form(''),
                               db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        if user.role!='master':raise HTTPException(403)
        if confirm!='TESTE' or len(reason.strip())<8 or len(reason)>1000:raise HTTPException(400,'Informe justificativa e confirme TESTE')
        a=db.query(CompetencyActivity).filter_by(org_id=user.org_id,id=activity_id).first()
        if not a:raise HTTPException(404,'Atividade não localizada')
        if db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind='activity',entity_id=a.id).first():raise HTTPException(409,'Atividade já excluída')
        # Planning and document links alone are not technical evidence. Retain them on the inactive record.
        used=any(db.query(model.id).filter_by(org_id=user.org_id,activity_id=a.id).first() for model in (PersonnelTraining,PersonnelEvaluation,PersonnelTechnicalAuthorization,CompetencyFollowup))
        events=db.query(TrainingEvent).filter_by(org_id=user.org_id).filter(TrainingEvent.id.notin_(excluded_training_ids(db,user.org_id))).all()
        if any(a.id in ids for ids in event_activity_map(db,user.org_id,events).values()):used=True
        plans=db.query(TrainingPlan).filter_by(org_id=user.org_id).all()
        scopes={x.plan_id:json.loads(x.activity_ids) for x in db.query(TrainingPlanScope).filter_by(org_id=user.org_id).all()}
        if any(not p.cancelled_at and (p.activity_id==a.id or a.id in scopes.get(p.id,[])) for p in plans):used=True
        if used:raise HTTPException(409,'Atividade com registros técnicos ou treinamento/programação: arquive para preservar a rastreabilidade.')
        old=a.code
        db.add(PersonnelExcludedEntry(org_id=user.org_id,kind='activity',entity_id=a.id,original_code=old,reason=reason.strip(),user_id=user.id))
        from uuid import uuid4
        reserved=f'EXC-ATV-{a.id}'
        if db.query(CompetencyActivity.id).filter_by(org_id=user.org_id,code=reserved).first():reserved=f'EXC-ATV-{a.id}-{uuid4().hex[:12]}'
        a.active=False;a.code=reserved
        db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,activity_id=a.id).update({'active':False},synchronize_session=False)
        db.query(PersonnelFunctionAuthority).filter_by(org_id=user.org_id,activity_id=a.id).update({'active':False},synchronize_session=False)
        db.query(PersonnelAuthorizationAuthority).filter_by(org_id=user.org_id,activity_id=a.id).update({'active':False},synchronize_session=False)
        log(db,user.org_id,user.id,'Atividade de teste excluída','competency_activity',a.id,f'{old}; {reason.strip()}')
        db.commit()
        return RedirectResponse('/personnel-activities',status_code=303)

    @app.get('/personnel-functions',response_class=HTMLResponse)
    def function_templates(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        archived=request.query_params.get('view')=='archived'
        profiles=db.query(PersonnelFunctionTemplate).filter_by(
            org_id=user.org_id,active=not archived).order_by(PersonnelFunctionTemplate.name).all()
        active_activities=db.query(CompetencyActivity).filter_by(
            org_id=user.org_id,active=True).order_by(CompetencyActivity.code).all()
        all_links=db.query(PersonnelFunctionActivity).filter_by(org_id=user.org_id).all()
        profile_ids={p.id for p in profiles}
        links={pid:set() for pid in profile_ids}
        active_ids={a.id for a in active_activities}
        for x in all_links:
            if x.template_id in links and x.activity_id in active_ids:links[x.template_id].add(x.activity_id)
        people=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,active=True).order_by(
            LaboratoryPerson.name).all()
        eval_users=[u for u in db.query(User).filter_by(org_id=user.org_id,active=True,deleted_at=None).order_by(User.name).all() if u.role in ('master','manager','user') and user_has_module(db,u,'personnel')]
        function_evaluators={g.template_id:g.user_id for g in db.query(PersonnelFunctionEvaluator).filter_by(org_id=user.org_id,active_key=1).all()}
        responsible_roles={}
        for cls in (PersonnelFunctionResponsible,PersonnelFunctionResponsibleMulti):
            for g in db.query(cls).filter_by(org_id=user.org_id,active_key=1).all():responsible_roles.setdefault(g.template_id,[]).append(g.responsible_template_id)
        return render('personnel_functions.html',ctx(request,db,profiles=profiles,evaluator_users=eval_users,function_evaluators=function_evaluators,responsible_roles=responsible_roles,role_choices=active_functions(db,user),
            activities=active_activities,links=links,people=people,show_archived=archived, specs=latest_specs(db,user), policy=monitoring_policy(db,user), members={p.id:membership_ids(db,user,p.id) for p in people}, spec_history=db.query(PersonnelFunctionSpec).filter_by(org_id=user.org_id).order_by(PersonnelFunctionSpec.id.desc()).all()))

    @app.post('/personnel-functions')
    def create_function_template(request:Request,name:str=Form(...),description:str=Form(''),
            activity_ids:list[int]=Form([]), general_requirements:str=Form(''), responsibilities:str=Form(''), evaluator_id:str=Form('__unchanged__'), evaluator_roles:list[int]=Form([]), evaluator_multi:bool=Form(False), db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        name=value(name,'Funcao / modelo',160);description=value(description,'Descricao',1000,False)
        wanted=selected_active_activities(db,user,activity_ids,mandatory=False)
        profile=PersonnelFunctionTemplate(org_id=user.org_id,name=name,name_key=name.casefold(),
            description=description,created_by_id=user.id)
        db.add(profile)
        try:
            db.flush()
            update_template_links(db,user,profile,wanted)
            save_spec(db,user,profile,general_requirements,responsibilities)
            save_function_evaluator(db,user,profile,','.join(['function:'+str(fid) for fid in evaluator_roles]+([evaluator_id] if evaluator_id not in ('0','__unchanged__','') else [])) if evaluator_multi else evaluator_id)
            log(db,user.org_id,user.id,'Modelo por funcao criado','personnel_function_template',
                profile.id,f'{name}; atividades: {sorted(wanted)}')
            db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Ja existe um modelo com esse nome no laboratorio')
        return RedirectResponse('/personnel-functions',status_code=303)

    @app.post('/personnel-functions/monitoring-policy')
    def update_monitoring_policy(request:Request,rule:str=Form(''),db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        rule=value(rule,'Regra geral',4000)
        old=monitoring_policy(db,user)
        if not old or old.rule!=rule:
            db.add(PersonnelMonitoringPolicy(org_id=user.org_id,rule=rule,changed_by_id=user.id))
            log(db,user.org_id,user.id,'Regra geral de monitoramento revisada','personnel_monitoring_policy',None,'Avaliar impacto nos acompanhamentos existentes.')
            db.commit()
        return RedirectResponse('/personnel-functions',status_code=303)

    @app.post('/personnel-functions/{template_id}/edit')
    def edit_function_template(template_id:int,request:Request,name:str=Form(...),
            description:str=Form(''),activity_ids:list[int]=Form([]), general_requirements:str=Form(''), responsibilities:str=Form(''), spec_present:bool=Form(False), evaluator_id:str=Form('__unchanged__'), evaluator_roles:list[int]=Form([]), evaluator_multi:bool=Form(False),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        profile=db.query(PersonnelFunctionTemplate).filter_by(
            org_id=user.org_id,id=template_id,active=True).first()
        if not profile:raise HTTPException(404,'Modelo nao encontrado')
        name=value(name,'Funcao / modelo',160);description=value(description,'Descricao',1000,False)
        wanted=selected_active_activities(db,user,activity_ids,mandatory=False)
        before={l.activity_id for l in db.query(PersonnelFunctionActivity).filter_by(
            org_id=user.org_id,template_id=profile.id).all()}
        oldname=profile.name
        if spec_present:save_spec(db,user,profile,general_requirements,responsibilities)
        save_function_evaluator(db,user,profile,','.join(['function:'+str(fid) for fid in evaluator_roles]+([evaluator_id] if evaluator_id not in ('0','__unchanged__','') else [])) if evaluator_multi else evaluator_id)
        if oldname==name and profile.description==(description or None) and before==wanted:
            db.commit()
            return RedirectResponse('/personnel-functions',status_code=303)
        profile.name=name;profile.name_key=name.casefold();profile.description=description or None
        profile.updated_at=datetime.utcnow()
        update_template_links(db,user,profile,wanted)
        propagate_function(db,user,profile.id,wanted-before)
        log(db,user.org_id,user.id,'Modelo por funcao atualizado','personnel_function_template',
            profile.id,f'{oldname} -> {name}; atividades anteriores: {sorted(before)}; atuais: {sorted(wanted)}')
        try:db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Outro modelo ja possui esse nome')
        return RedirectResponse('/personnel-functions',status_code=303)

    @app.post('/personnel-functions/{template_id}/archive')
    def archive_function_template(template_id:int,request:Request,reason:str=Form(...),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        profile=db.query(PersonnelFunctionTemplate).filter_by(
            org_id=user.org_id,id=template_id,active=True).first()
        if not profile:raise HTTPException(404,'Modelo nao encontrado')
        reason=value(reason,'Motivo',1000)
        if len(reason)<8:raise HTTPException(400,'Motivo deve ter pelo menos 8 caracteres')
        if db.query(PersonnelFunctionMembership).filter_by(org_id=user.org_id,template_id=profile.id,active_key=1).first():raise HTTPException(409,'Encerre os vínculos dos colaboradores antes de arquivar a função')
        save_function_evaluator(db,user,profile,'0')
        profile.active=False;profile.updated_at=datetime.utcnow()
        log(db,user.org_id,user.id,'Modelo por funcao arquivado','personnel_function_template',
            profile.id,reason)
        db.commit()
        return RedirectResponse('/personnel-functions?view=archived',status_code=303)

    @app.post('/personnel-functions/{template_id}/restore')
    def restore_function_template(template_id:int,request:Request,
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        profile=db.query(PersonnelFunctionTemplate).filter_by(
            org_id=user.org_id,id=template_id,active=False).first()
        if not profile:raise HTTPException(404,'Modelo arquivado nao localizado')
        profile.active=True;profile.updated_at=datetime.utcnow()
        log(db,user.org_id,user.id,'Modelo por funcao reativado','personnel_function_template',profile.id,profile.name)
        db.commit()
        return RedirectResponse('/personnel-functions',status_code=303)

    @app.post('/personnel/{person_id}/copy-plan')
    def copy_person_plan(person_id:int,request:Request,source_person_id:int=Form(...),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        target=person_or_404(db,user,person_id)
        if target.id==source_person_id:raise HTTPException(400,'Selecione outro colaborador')
        source=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,id=source_person_id,active=True).first()
        if not source:raise HTTPException(404,'Colaborador de origem nao encontrado ou arquivado')
        ids=active_plan_ids(db,user.org_id,source.id)
        if not ids:raise HTTPException(409,'Colaborador de origem nao possui atividades ativas')
        # Quando atividade foi arquivada, nunca a copia para outra pessoa.
        active_ids={r.id for r in db.query(CompetencyActivity).filter(
            CompetencyActivity.org_id==user.org_id,CompetencyActivity.id.in_(ids),
            CompetencyActivity.active.is_(True)).all()}
        if not active_ids:raise HTTPException(409,'Nenhuma atividade ativa para copiar')
        attach_planned(db,user,target,active_ids,f'Copiado planejamento de {source.name} (ID {source.id})')
        db.commit()
        return RedirectResponse(f'/personnel/{target.id}#atividades',status_code=303)

    @app.post('/personnel/{person_id}/apply-profile')
    def apply_profile_to_person(person_id:int,request:Request,template_id:int=Form(...),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        target=person_or_404(db,user,person_id)
        profile=db.query(PersonnelFunctionTemplate).filter_by(
            org_id=user.org_id,id=template_id,active=True).first()
        if not profile:raise HTTPException(404,'Modelo nao encontrado ou arquivado')
        ids={x.activity_id for x in db.query(PersonnelFunctionActivity).filter_by(
            org_id=user.org_id,template_id=profile.id).all()}
        
        active_ids={x.id for x in db.query(CompetencyActivity).filter(
            CompetencyActivity.org_id==user.org_id,CompetencyActivity.id.in_(ids),
            CompetencyActivity.active.is_(True)).all()}
        
        sync_memberships(db,user,target,membership_ids(db,user,target.id)|{profile.id})
        db.commit()
        return RedirectResponse(f'/personnel/{target.id}#atividades',status_code=303)

    @app.post('/personnel-functions/{template_id}/apply-batch')
    def apply_profile_batch(template_id:int,request:Request,person_ids:list[int]=Form([]),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        profile=db.query(PersonnelFunctionTemplate).filter_by(
            org_id=user.org_id,id=template_id,active=True).first()
        if not profile:raise HTTPException(404,'Modelo nao encontrado ou arquivado')
        selected=set(person_ids)
        if not selected:raise HTTPException(400,'Selecione pelo menos um colaborador')
        if len(selected)>100:raise HTTPException(400,'Limite de 100 pessoas por operacao')
        targets=db.query(LaboratoryPerson).filter(LaboratoryPerson.org_id==user.org_id,
            LaboratoryPerson.active.is_(True),LaboratoryPerson.id.in_(selected)).all()
        if {p.id for p in targets}!=selected:
            raise HTTPException(400,'Alguma pessoa esta arquivada ou pertence a outro laboratorio')
        ids={x.activity_id for x in db.query(PersonnelFunctionActivity).filter_by(
            org_id=user.org_id,template_id=profile.id).all()}
        active_ids={x.id for x in db.query(CompetencyActivity).filter(
            CompetencyActivity.org_id==user.org_id,CompetencyActivity.id.in_(ids),
            CompetencyActivity.active.is_(True)).all()}
        
        total=0
        for p in targets:
            prior=len(active_plan_ids(db,user.org_id,p.id));sync_memberships(db,user,p,membership_ids(db,user,p.id)|{profile.id});db.flush();total+=len(active_plan_ids(db,user.org_id,p.id))-prior
        log(db,user.org_id,user.id,'Modelo por funcao aplicado a equipe','personnel_function_template',
            profile.id,f'Pessoas: {sorted(selected)}; novos vinculos: {total}')
        db.commit()
        return RedirectResponse('/personnel-functions',status_code=303)

    @app.post('/personnel/{person_id}/plan')
    def assign(person_id:int,request:Request,activity_id:int=Form(...),
               db:Session=Depends(get_db),user:User=Depends(require_user)):
        permit(db,user,manage=True)
        p=person_or_404(db,user,person_id)
        activity=db.query(CompetencyActivity).filter_by(id=activity_id,org_id=user.org_id,active=True).first()
        if not activity or not p.active:raise HTTPException(400,'Pessoa ou atividade inativa/inválida')
        if activity.id in active_plan_ids(db,user.org_id,p.id):
            raise HTTPException(409,'Atividade já vinculada')
        attach_planned(db,user,p,{activity.id},'Inclusao individual')
        db.commit()
        return RedirectResponse(f'/personnel/{person_id}',status_code=303)

    @app.post('/personnel/{person_id}/unplan/{activity_id}')
    def unassign(person_id:int,activity_id:int,request:Request,db:Session=Depends(get_db),
                 user:User=Depends(require_user)):
        permit(db,user,manage=True)
        p=person_or_404(db,user,person_id)
        plan=db.query(PersonnelActivityPlan).filter_by(org_id=user.org_id,person_id=p.id,
              activity_id=activity_id,active=True).first()
        if not plan:raise HTTPException(404,'Vínculo não encontrado')
        plan.active=False
        withdrawn=retire_plan_authorizations(db,user,p.id,activity_id,
            'Atividade retirada do planejamento; nova autorizacao formal obrigatoria')
        log(db,user.org_id,user.id,'Planejamento de atividade desfeito','lab_person',p.id,
            f'Atividade ID {activity_id}; autorizacoes encerradas: {withdrawn}')
        db.commit()
        return RedirectResponse(f'/personnel/{person_id}',status_code=303)

    @app.post('/personnel/{person_id}/document-training-links')
    def register_document_training_link(person_id:int,request:Request,
                    requirement_id:int=Form(...),training_id:int=Form(...),
                    reason:str=Form(...),db:Session=Depends(get_db),
                    user:User=Depends(require_user)):
        # Nao usar o acesso de supervisor como autorizacao para vincular.
        if not may_link(db,user,user_has_module):
            raise HTTPException(403,'Somente gestao autorizada em Documentos e Pessoal')
        p=person_or_404(db,user,person_id)
        link=create_formal_link(db,user,p,requirement_id,training_id,reason,user_has_module)
        log(db,user.org_id,user.id,'Evidencia associada a treinamento documental',
            'doc_training_evidence_link',link.id,
            f'Pessoa #{p.id}, exigencia #{requirement_id}, capacitacao #{training_id}; motivo: {link.reason}')
        db.commit()
        return RedirectResponse(f'/personnel/{person_id}?vinculo=criado#treinamentos',status_code=303)

    @app.post('/personnel/{person_id}/document-training-links/{link_id}/withdraw')
    def cancel_document_training_link(person_id:int,link_id:int,request:Request,
                    reason:str=Form(...),db:Session=Depends(get_db),
                    user:User=Depends(require_user)):
        if not may_link(db,user,user_has_module):
            raise HTTPException(403,'Somente gestao autorizada em Documentos e Pessoal')
        p=person_or_404(db,user,person_id)
        link=withdraw_formal_link(db,user,p,link_id,reason,user_has_module)
        log(db,user.org_id,user.id,'Vinculo de evidencia documental retirado',
            'doc_training_evidence_link',link.id,
            f'Pessoa #{p.id}, exigencia #{link.requirement_id}; motivo: {link.withdrawal_reason}')
        db.commit()
        return RedirectResponse(f'/personnel/{person_id}?vinculo=retirado#treinamentos',status_code=303)
