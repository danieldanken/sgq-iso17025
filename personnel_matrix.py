"""Matriz gerencial somente leitura, derivada da visão de competências existente."""
from collections import Counter
from urllib.parse import urlencode
from .personnel_models import LaboratoryPerson, CompetencyActivity, PersonnelActivityDocument, PersonnelExcludedEntry
from .models import Document
from .services import user_can_access_document
from .personnel_authorization_models import PersonnelTechnicalAuthorization
from .personnel_overview import overview_rows

STATES = {
    'authorized': ('✓', 'Autorização vigente'),
    'authorization': ('A', 'Aguardando autorização'),
    'evaluation': ('E', 'Avaliação pendente'),
    'review': ('R', 'Revisão / reavaliação necessária'),
    'development': ('D', 'Desenvolvimento necessário'),
    'preparation': ('P', 'Preparação a verificar'),
    'expired': ('V', 'Autorização expirada'),
    'withdrawn': ('X', 'Autorização retirada'),
    'inactive': ('I', 'Atividade inativa'),
    'unassigned': ('—', 'Sem atribuição ativa'),
}

def matrix_context(db, user, user_has_module, params):
    # Chamador valida perfil gerencial e acesso ao módulo antes da consulta.
    org = user.org_id
    show_people=params.get('inativos_p')=='1'
    show_activities=params.get('inativas_a')=='1'
    grouped=params.get('agrupado','1')!='0'
    pqry=db.query(LaboratoryPerson).filter_by(org_id=org)
    if not show_people:pqry=pqry.filter_by(active=True)
    people=pqry.order_by(LaboratoryPerson.name, LaboratoryPerson.id).all()
    rows, _, _ = overview_rows(db, user, people, False, user_has_module)
    latest_withdrawn = {(a.person_id, a.activity_id) for a in db.query(PersonnelTechnicalAuthorization).filter_by(org_id=org,status='withdrawn').all()}
    by_pair = {}
    for row in rows:
        key = (row['person_id'], row['activity_id'])
        state = row['stage']
        if state not in ('inactive','authorized'):
            if row['auth_state'] == 'expired': state = 'expired'
            elif row['auth_state'] == 'review_required' or row['status'] == 'Reavaliação necessária': state = 'review'
            elif not row['auth_state'] and key in latest_withdrawn: state = 'withdrawn'
        by_pair[key] = dict(row, matrix_state=state)
    # Inclui catálogo ativo sem vínculos e atividades inativas com vínculo ativo.
    activity_ids = {row['activity_id'] for row in rows}
    excluded=db.query(PersonnelExcludedEntry.entity_id).filter_by(org_id=org,kind='activity')
    activities = [a for a in db.query(CompetencyActivity).filter_by(org_id=org).filter(CompetencyActivity.id.notin_(excluded)).order_by(CompetencyActivity.code,CompetencyActivity.id).all() if a.active or show_activities]
    # Group by actual document link, never infer a link from the code.
    links={}
    for aid,d in db.query(PersonnelActivityDocument.activity_id,Document).join(Document,Document.id==PersonnelActivityDocument.document_id).filter(PersonnelActivityDocument.org_id==org,Document.org_id==org).order_by(Document.code,Document.id).all():
        if user_has_module(db,user,'documents') and user_can_access_document(db,user,d):links.setdefault(aid,[]).append(d)
    def group(a):
        ds=links.get(a.id,[])
        return (ds[0].id,ds[0].code+' — '+ds[0].title) if ds else (0,'Sem documento vinculado ou disponível')
    if grouped:activities.sort(key=lambda a:(group(a)[0]==0,group(a)[1].casefold(),a.code,a.id))
    pq = (params.get('pessoa') or '').strip()[:200]
    aq = (params.get('atividade_busca') or '').strip()[:220]
    state = params.get('situacao') or 'all'
    if state not in STATES: state = 'all'
    people = [p for p in people if pq.casefold() in (' '.join([p.name,p.function,p.area or ''])).casefold()]
    activities = [a for a in activities if aq.casefold() in (a.code+' '+a.title).casefold()]
    def get_state(p,a):
        r=by_pair.get((p.id,a.id))
        return r['matrix_state'] if r else 'unassigned'
    if state != 'all':
        activities = [a for a in activities if any(get_state(p,a)==state for p in people)]
    filtered_people={p.id for p in people}; filtered_activities={a.id for a in activities}
    counts=Counter(r['matrix_state'] for r in by_pair.values() if r['person_id'] in filtered_people and r['activity_id'] in filtered_activities)
    def page(raw, total, size):
        try: i=int(raw or 1)
        except (TypeError,ValueError): i=1
        last=max(1,(total+size-1)//size)
        return min(max(i,1),last),last
    pp,pmax=page(params.get('cp'),len(people),10)
    groups={}
    for a in activities:groups.setdefault(group(a),[]).append(a)
    if grouped:
        ap,amax=page(params.get('ap'),len(groups),10)
        shown_a=[a for _,aa in list(groups.items())[(ap-1)*10:ap*10] for a in aa]
    else:
        ap,amax=page(params.get('ap'),len(activities),25)
        shown_a=activities[(ap-1)*25:ap*25]
    shown_p=people[(pp-1)*10:pp*10]
    from .competency_cycle import followup_rows
    from datetime import date, timedelta
    followup_pairs={(r['p'].id,r['a'].id) for r in followup_rows(db,user,user_has_module) if r['due']<=date.today()+timedelta(days=30) or r['attention']}
    matrix=[]
    for a in shown_a:
        cells=[]
        for p in shown_p:
            r=by_pair.get((p.id,a.id)); st=get_state(p,a)
            cells.append({'state':st,'row':r,'person':p.name,'activity':a.title,'person_id':p.id,'followup_due':(p.id,a.id) in followup_pairs})
        matrix.append({'activity':a,'cells':cells,'group_id':group(a)[0],'group_label':group(a)[1],'other_docs':len(links.get(a.id,[]))-1})
    displayed_groups=[]
    for item in matrix:
        if not displayed_groups or displayed_groups[-1]['id']!=item['group_id']:
            displayed_groups.append({'id':item['group_id'],'label':item['group_label'],'items':[]})
        displayed_groups[-1]['items'].append(item)
    for g in displayed_groups:
        g['counts']=[dict(Counter(i['cells'][j]['state'] for i in g['items'])) for j in range(len(shown_p))]
        g['due']=[sum(i['cells'][j]['followup_due'] for i in g['items']) for j in range(len(shown_p))]
    def url(cp,ap):
        return '/personnel?'+urlencode({'sgqpage':'matriz','pessoa':pq,'atividade_busca':aq,'situacao':state,'cp':cp,'ap':ap,'inativos_p':int(show_people),'inativas_a':int(show_activities),'agrupado':int(grouped)})
    return dict(matrix=matrix,matrix_groups=displayed_groups,matrix_grouped=grouped,matrix_show_people=show_people,matrix_show_activities=show_activities,matrix_people=shown_p,matrix_states=STATES,matrix_counts=counts,
        matrix_people_total=len(people),matrix_activity_total=len(activities),matrix_pq=pq,matrix_aq=aq,matrix_filter=state,
        matrix_pp=pp,matrix_pmax=pmax,matrix_ap=ap,matrix_amax=amax,
        matrix_prev_p=url(pp-1,ap) if pp>1 else None,matrix_next_p=url(pp+1,ap) if pp<pmax else None,
        matrix_prev_a=url(pp,ap-1) if ap>1 else None,matrix_next_a=url(pp,ap+1) if ap<amax else None)
