"""Read-only management dashboard. Counts are operational, not accreditation scores."""
from collections import Counter
from datetime import date, timedelta
from .models import Document, DocumentRevision, EvidenceRecord
from .personnel_models import LaboratoryPerson
from .personnel_overview import overview_rows
from .services import user_has_module
from .equipment_models import LaboratoryEquipment, EquipmentDecision
from .equipment_records import current_events
from .equipment_module import equipment_state, due_overview, _latest
from .equipment_controls import control_rows, legacy_covered
from .equipment_profile import profile_latest, data_of

LABELS = {'documents':'Documentos','records':'Gestão de registros','personnel':'Pessoal e competências','equipment':'Equipamentos','corrective':'Não conformidades','risks':'Riscos e oportunidades','suppliers':'Fornecedores e compras'}
ALIASES = {'documentos':'documents','registros':'records','gestão de registros':'records','pessoal':'personnel','pessoal e competências':'personnel','competências':'personnel','equipamentos':'equipment','não conformidades':'corrective','riscos e oportunidades':'risks','fornecedores e compras':'suppliers'}

def workspace_metrics(db, user, modules, my_tasks, team_tasks, notices, today=None):
    """Never query cross-tenant or disabled modules; only Master gets global metrics."""
    if user.role != 'master':
        return None
    today = today or date.today()
    allowed = {m['key'] for m in modules if m['access_level'] == 'manage'}
    oid = user.org_id
    cards=[]; equipment=None; document=None; personnel=None
    corrective=None; risks=None; cycle=None; suppliers=None
    if 'documents' in allowed:
        active = db.query(Document).filter_by(org_id=oid,status='active')
        published = active.join(DocumentRevision, Document.current_revision_id == DocumentRevision.id).filter(DocumentRevision.document_id == Document.id, DocumentRevision.status=='published').count()
        drafts = db.query(DocumentRevision).join(Document,DocumentRevision.document_id==Document.id).filter(Document.org_id==oid,Document.status=='active',DocumentRevision.status=='draft').count()
        pending = db.query(DocumentRevision).join(Document,DocumentRevision.document_id==Document.id).filter(Document.org_id==oid,Document.status=='active',DocumentRevision.status=='pending').count()
        cards.append(dict(key='documents',value=published,label='Documentos vigentes',href='/documents'))
        document=dict(draft=drafts,pending=pending)
    if 'records' in allowed:
        cards.append(dict(key='records',value=db.query(EvidenceRecord).filter_by(org_id=oid).count(),label='Registros cadastrados',href='/records'))
    if 'personnel' in allowed:
        people=db.query(LaboratoryPerson).filter_by(org_id=oid,active=True).all()
        cards.append(dict(key='personnel',value=len(people),label='Colaboradores ativos',href='/personnel?sgqpage=equipe'))
        _,personnel,_=overview_rows(db,user,people,True,user_has_module)
        from .competency_cycle import followup_rows, impacts, revision_updates
        agenda=followup_rows(db,user,user_has_module)
        cycle={}
        for kind in ('supervision','monitoring'):
            subset=[r for r in agenda if r['kind']==kind]
            cycle[kind+'_late']=sum(r['due']<today for r in subset)
            cycle[kind+'_soon']=sum(today<=r['due']<=today+timedelta(days=30) for r in subset)
        cycle['impacts']=sum(r[0].state=='pending' for r in impacts(db,user,user_has_module))
        cycle['updates']=sum(r['count'] for r in revision_updates(db,user,user_has_module))
    if 'equipment' in allowed:
        counts=Counter(); upcoming=overdue=0
        for eq in db.query(LaboratoryEquipment).filter_by(org_id=oid,deleted_at=None).all():
            events=current_events(db,oid,eq.id)
            decisions=db.query(EquipmentDecision).filter_by(org_id=oid,equipment_id=eq.id).all()
            controls=control_rows(db,eq,events,today)
            profile=data_of(profile_latest(db,eq))
            state,_,_=equipment_state(eq,events,decisions,today,controls,profile)
            counts[state]+=1
            days=[r['days'] for r in controls if eq.active and not r['plan'].retired_at]
            if eq.active and profile.get('type')=='reference' and profile.get('reference_expiry'):days.append((date.fromisoformat(profile['reference_expiry'])-today).days)
            for required,kind in ((eq.calibration_required,'calibration'),(eq.verification_required,'check')):
                ev=_latest(events,kind)
                if eq.active and required and not legacy_covered(controls,kind) and ev and ev.outcome=='pass' and ev.next_due:days.append((ev.next_due-today).days)
            if any(n<0 for n in days):overdue+=1
            if any(0<=n<=30 for n in days):upcoming+=1
        equipment=dict(released=counts['released'],attention=counts['attention'],inactive=counts['inativo'],overdue=overdue,upcoming=upcoming)
        cards.append(dict(key='equipment',value=sum(counts.values()),label='Equipamentos cadastrados',href='/equipment'))
    if 'corrective' in allowed:
        from .corrective_module import case_rows
        nc=case_rows(db,oid)
        opened=[r for r in nc if r['case'].status!='closed']
        overdue=sum(r['overdue'] for r in opened)
        corrective=dict(open=len(opened)-overdue,late=overdue,closed=len(nc)-len(opened))
        cards.append(dict(key='corrective',value=len(opened),label='Ocorrências abertas',href='/corrective?status=open'))
    if 'risks' in allowed:
        from .risk_module import rows as risk_rows
        rr=[r for r in risk_rows(db,oid) if r['i'].status!='closed']
        risks=dict(risk=sum(r['s']['kind']=='risk' for r in rr),opportunity=sum(r['s']['kind']=='opportunity' for r in rr),late=sum(r['late'] for r in rr),unrated=sum(r['i'].status=='identified' for r in rr))
        cards.append(dict(key='risks',value=len(rr),label='Riscos e oportunidades ativos',href='/risks?status=open'))
    if 'suppliers' in allowed:
        from .supplier_module import metrics
        suppliers=metrics(db,oid,today)
        cards.append(dict(key='suppliers',value=suppliers['approved'],label='Escopos de fornecimento aprovados',href='/suppliers'))
    # Count the existing action queues; do not infer completed items or compliance.
    buckets={k:[0,0,0] for k in LABELS if k in allowed}
    other=[0,0,0]
    for i,entries in enumerate((my_tasks,team_tasks,notices)):
        for t in entries:
            k=ALIASES.get(t.get('module','').casefold())
            if k in buckets: buckets[k][i]+=t['count']
            else: other[i]+=t['count']
    rows=[dict(label=LABELS[k],values=v,total=sum(v)) for k,v in buckets.items()]
    if sum(other): rows.append(dict(label='Outras ações',values=other,total=sum(other)))
    return dict(cards=cards,document=document,equipment=equipment,personnel=personnel,corrective=corrective,risks=risks,cycle=cycle,suppliers=suppliers,rows=rows,scale=max([r['total'] for r in rows]+[1]))
