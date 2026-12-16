"""SGQIA v0.9.8.43 - visao somente leitura, derivada de registros existentes.

A matriz resume atividades planejadas sem criar evidencias ou decidir competencia.
A visibilidade e identica a ficha: o usuario delegado como autoridade ve
apenas as atividades para as quais tem delegacao, nunca o restante da pessoa.
"""
from collections import defaultdict
from .personnel_models import CompetencyActivity, PersonnelActivityPlan
from .personnel_workflow_models import PersonnelTraining, PersonnelEvaluation, PersonnelSupervisor
from .training_center_models import TrainingAttendance, TrainingEvent
from .personnel_numbering import excluded_training_ids
from .personnel_authorization_models import PersonnelAuthorizationAuthority, PersonnelTechnicalAuthorization
from .personnel_authorizations import (
    evaluation_is_current, authorization_status, technical_revision_at,
    authority_activity_ids_for_person, authority_activity_ids,
)


def _row_stage(person, activity, last_eval, eval_current, auth_state, training_count):
    if not person.active or not activity.active:
        return 'inactive', 'Atividade inativa', 'Consultar histórico', 'atividades'
    if auth_state == 'valid':
        return 'authorized', 'Autorização vigente', 'Consultar autorização', 'autorizacoes'
    if last_eval and last_eval.outcome == 'demonstrated' and eval_current:
        if auth_state == 'expired':
            return 'authorization', 'Autorização expirada', 'Analisar nova autorização', 'autorizacoes'
        return 'authorization', 'Aguardando autorização', 'Analisar autorização', 'autorizacoes'
    if last_eval and last_eval.outcome == 'development_required' and eval_current:
        return 'development', 'Desenvolvimento necessário', 'Planejar capacitação', 'treinamentos'
    if last_eval and not eval_current:
        return 'evaluation', 'Reavaliação necessária', 'Registrar nova avaliação', 'avaliacoes'
    if not last_eval and training_count == 0:
        # Ausencia de registro NAO implica falta de qualificacao; exigir decisao humana.
        return 'preparation', 'Preparação a verificar', 'Conferir treinamentos', 'treinamentos'
    return 'evaluation', 'Avaliação pendente', 'Registrar avaliação', 'avaliacoes'


def overview_rows(db, user, people, manage, user_has_module, function_scope=None):
    """Retorna somente registros visiveis ao perfil autenticado no proprio lab.

    Não usar para operacoes de escrita nem como prova de autorizacao tecnica.
    """
    function_scope=function_scope or {}
    org_id = user.org_id
    people = [p for p in people if p.org_id == org_id]
    totals = {k: 0 for k in ('persons', 'preparation', 'evaluation', 'development',
                             'authorization', 'authorized', 'inactive', 'expired', 'actionable')}
    totals['persons'] = len(people)
    if not people:
        return [], totals, {}
    people_map = {p.id:p for p in people}
    ids = list(people_map)
    plans = db.query(PersonnelActivityPlan).filter(
        PersonnelActivityPlan.org_id == org_id,
        PersonnelActivityPlan.person_id.in_(ids),
        PersonnelActivityPlan.active.is_(True)).all()
    active_ids = {x.activity_id for x in plans}
    activities = {a.id:a for a in db.query(CompetencyActivity).filter(
        CompetencyActivity.org_id == org_id,
        CompetencyActivity.id.in_(active_ids)).all()} if active_ids else {}
    evaluations = db.query(PersonnelEvaluation).filter(
        PersonnelEvaluation.org_id == org_id,
        PersonnelEvaluation.person_id.in_(ids)).order_by(
            PersonnelEvaluation.evaluated_on.desc(), PersonnelEvaluation.id.desc()).all()
    latest_eval={}
    for e in evaluations:
        latest_eval.setdefault((e.person_id,e.activity_id),e)
    trainings = db.query(PersonnelTraining).filter(
        PersonnelTraining.org_id == org_id,
        PersonnelTraining.person_id.in_(ids),
        PersonnelTraining.activity_id.isnot(None)).all()
    trainings_per_key=defaultdict(int)
    for t in trainings:
        trainings_per_key[(t.person_id,t.activity_id)] += 1
    # Treinamentos da Central contam como capacitacao localizada, sem implicar competencia.
    if ids:
        current = (db.query(TrainingAttendance, TrainingEvent)
            .join(TrainingEvent, TrainingAttendance.event_id == TrainingEvent.id)
            .filter(TrainingAttendance.org_id == org_id, TrainingEvent.org_id == org_id,
                    TrainingAttendance.person_id.in_(ids),TrainingEvent.id.notin_(excluded_training_ids(db,org_id))).all())
        from .training_center_module import event_activity_map
        mapping=event_activity_map(db,org_id,[e for _,e in current])
        for attendance,event in current:
            for activity_id in mapping[event.id]:trainings_per_key[(attendance.person_id,activity_id)] += 1
    authorizations = db.query(PersonnelTechnicalAuthorization).filter(
        PersonnelTechnicalAuthorization.org_id == org_id,
        PersonnelTechnicalAuthorization.person_id.in_(ids),
        PersonnelTechnicalAuthorization.status == 'active').order_by(
            PersonnelTechnicalAuthorization.issued_on.desc(),
            PersonnelTechnicalAuthorization.id.desc()).all()
    active_auth={}
    for a in authorizations:
        active_auth.setdefault((a.person_id,a.activity_id),a)
    supervisors = db.query(PersonnelSupervisor).filter(
        PersonnelSupervisor.org_id == org_id,
        PersonnelSupervisor.person_id.in_(ids),
        PersonnelSupervisor.user_id == user.id,
        PersonnelSupervisor.active.is_(True)).all()
    supervision = {s.person_id:s for s in supervisors}
    delegated = authority_activity_ids(db,user,user_has_module)
    current_cache={}; revision_cache={}; visible_delegations={}
    rows=[]; per_person=defaultdict(list)
    for plan in plans:
        p = people_map.get(plan.person_id)
        a = activities.get(plan.activity_id)
        if p is None or a is None: continue
        # Para autoridade delegada sem supervisao/conta propria, limitar
        # a visibilidade ao escopo explicitamente designado.
        authority_only=(user.role=='user' and p.linked_user_id != user.id and
                        p.id not in supervision)
        scoped_eval=a.id in function_scope.get(p.id,set())
        if authority_only and not scoped_eval:
            if a.id not in delegated: continue
            # Verificacao usando a mesma regra de visibilidade da ficha.
            if p.id not in visible_delegations:
                visible_delegations[p.id] = authority_activity_ids_for_person(
                    db,user,p.id,user_has_module)
            if a.id not in visible_delegations[p.id]: continue
        key=(p.id,a.id)
        ev=latest_eval.get(key)
        if ev and key not in current_cache:
            current_cache[key]=evaluation_is_current(db,org_id,a.id,ev,p.id)
        ev_current = current_cache.get(key,False)
        auth=active_auth.get(key)
        auth_state=None
        if auth:
            if a.id not in revision_cache:
                revision_cache[a.id]=technical_revision_at(db,org_id,a.id)
            auth_state=authorization_status(auth,ev,True,p.active,a.active,
                               technical_changed_at=revision_cache[a.id])
            # A tela deve ser conservadora: competencia vencida por revisao
            # tecnica ou reativacao nunca pode resultar em selo 'vigente'.
            if auth_state == 'valid' and not ev_current:
                auth_state = 'review_required'
        stage,label,next_text,anchor=_row_stage(p,a,ev,ev_current,auth_state,trainings_per_key[key])
        # Nao permitir que a propria pessoa se avalie ou autorize.
        can_assess=bool(user_has_module(db,user,'personnel') and p.id in supervision and
                        supervision[p.id].can_assess and p.linked_user_id != user.id) or scoped_eval
        can_train=bool(manage or p.id in supervision or scoped_eval)
        can_issue=bool(a.id in delegated and p.linked_user_id != user.id and
                 ev and ev.outcome=='demonstrated' and ev_current and
                 stage=='authorization')
        can_act=bool((stage in ('preparation', 'development') and can_train) or
                     (stage == 'evaluation' and can_assess) or
                     (stage == 'authorization' and can_issue))
        if stage=='preparation' or stage=='development':
            if not can_train: next_text='Consultar preparação'
        if stage=='evaluation' and not can_assess:
            if manage: next_text='Designar / acompanhar avaliador'; anchor='responsaveis'
            else: next_text='Consultar avaliação'
        if stage=='authorization' and not can_issue:
            if manage: next_text='Acompanhar autoridade'; anchor='autorizacoes'
            else: next_text='Consultar autorização'
        row={'person_id':p.id,'name':p.name,'function':p.function,
             'activity_id':a.id,'code':a.code,'activity':a.title,'activity_active':a.active,
             'stage':stage,'status':label,'next':next_text,'anchor':anchor,
             'trained':trainings_per_key[key]>0,'training_count':trainings_per_key[key],
             'evaluated':bool(ev and ev.outcome=='demonstrated' and ev_current),
             'authorized':auth_state=='valid','auth_state':auth_state or '',
             'can_train':can_train,'can_evaluate':can_assess,'can_issue':can_issue,
             'can_act':can_act}
        rows.append(row);per_person[p.id].append(row)
        totals[stage]+=1
        if can_act: totals['actionable']+=1
        if auth_state=='expired': totals['expired']+=1
    rows.sort(key=lambda r:(r['name'].casefold(),r['code'].casefold(),r['activity_id']))
    for rowset in per_person.values():rowset.sort(key=lambda r:(r['code'].casefold(),r['activity_id']))
    return rows,totals,dict(per_person)


def person_overview_cards(people, rows_by_person):
    """Agrupa SOMENTE linhas ja autorizadas pelo overview_rows.

    Nao consulta o banco nem amplia a visibilidade de pessoas/atividades.
    Pessoas sem planos tambem aparecem para facilitar a gestao do cadastro.
    """
    cards=[]
    for person in people:
        activities=rows_by_person.get(person.id, [])
        authorized=sum(r['stage']=='authorized' for r in activities)
        follow_up=sum(r['stage'] not in ('authorized','inactive') for r in activities)
        inactive=sum(r['stage']=='inactive' for r in activities)
        actionable=sum(bool(r.get('can_act', False)) for r in activities)
        cards.append({
            'person_id':person.id, 'name':person.name,
            'function':person.function, 'area':person.area or '',
            'rows':activities, 'total':len(activities),
            'authorized':authorized, 'follow_up':follow_up,
            'inactive':inactive, 'actionable':actionable,
            'summary_status':('unplanned' if not activities else
                              'attention' if follow_up else
                              'inactive' if inactive else
                              'ok'),
            'summary_text':('Sem atividades planejadas' if not activities else
                             f'{follow_up} atividade(s) a acompanhar' if follow_up else
                             f'{inactive} atividade(s) inativa(s) a verificar' if inactive else
                             'Nenhuma etapa pendente nas atividades visiveis'),
        })
    return cards
