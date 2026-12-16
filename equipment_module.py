"""Equipamentos e controle metrologico — versao enxuta, isolada por laboratorio.

A liberacao formal para uso e distinta do evento de calibracao ou verificacao.
"""
from datetime import date, datetime, timedelta
import csv
import io
import json
import hashlib
from uuid import uuid4
from sqlalchemy.exc import IntegrityError
from pathlib import Path
from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session
from .database import get_db
from .ai_module import client_enabled as equipment_ai_enabled
from .models import User, Document
from .services import user_can_access_document
from .equipment_profile import (TYPES, OWNERSHIP, AVAILABILITY, FIELDS, profile_latest, data_of, profile_missing, profile_blockers, parse_profile)
from .equipment_models import EquipmentProfileRevision, EquipmentControlReview
from .equipment_models import LaboratoryEquipment, EquipmentEvent, EquipmentDecision, EquipmentEventAmendment, EquipmentEvidenceLink, EquipmentControl, EquipmentControlEvent
from .equipment_controls import control_rows, control_blockers, legacy_covered, next_control_due
from .equipment_records import current_events, link_event, sync_att
from .models import EvidenceRecord, EvidenceAttachment, EvidenceEvent, EvidenceDriveCopy

DELETED_CODE_PREFIX = '__SGQIA_EXCLUIDO__'

EVENT_TYPES = {'calibration': 'Calibração', 'check': 'Verificação intermediária',
               'maintenance': 'Manutenção', 'occurrence': 'Ocorrência'}


def _latest(events, kind):
    subset=[ev for ev in events if ev.kind == kind and not getattr(ev,'control_id',None) and not getattr(ev,'annulled',False)]
    return max(subset, key=lambda e:(e.performed_on,e.id)) if subset else None


def equipment_state(eq, events, decisions, today=None, controls=(), profile=None):
    """Situacao calculada; jamais confundir certificado emitido com liberacao formal."""
    today=today or date.today()
    messages=[]
    latest={kind:_latest(events,kind) for kind in EVENT_TYPES}
    for required,kind,label in ((eq.calibration_required,'calibration','Calibração'),
                                 (eq.verification_required,'check','Verificação')):
        if not required or legacy_covered(controls,kind):
            continue
        ev=latest[kind]
        if not ev:
            messages.append(f'{label} não registrada')
        elif ev.outcome != 'pass':
            messages.append(f'{label} sem resultado satisfatório')
        elif not ev.next_due:
            messages.append(f'{label} sem próxima data de acompanhamento')
        elif ev.next_due < today:
            messages.append(f'{label} vencida em {ev.next_due.strftime("%d/%m/%Y")}')
    messages.extend(control_blockers(controls))
    messages.extend(profile_blockers(profile or {},today))
    # Guardar também anulações ao verificar mudanças posteriores à liberação.
    all_events=events
    events=[ev for ev in events if not getattr(ev,'annulled',False)]
    decision=max(decisions,key=lambda d:(d.created_at,d.id)) if decisions else None
    if not eq.active:
        return 'inativo','Inativo', ['Equipamento retirado de uso']
    if decision is None or decision.decision == 'block':
        messages.append('Sem liberação vigente' if decision is None else 'Bloqueio registrado pela gestão')
    elif any(ev.outcome == 'fail' and ev.created_at >= decision.created_at
             for ev in events):
        messages.append('Ocorrência posterior à liberação requer nova avaliação')
    if decision and decision.decision == 'release' and any(
            getattr(ev,'amendment',None) and ev.amendment.created_at >= decision.created_at
            for ev in all_events):
        messages.append('Retificação posterior à liberação: reavaliar a decisão técnica')
    if decision and decision.decision=='release' and any(
            (r['plan'].mandatory and r['plan'].created_at >= decision.created_at) or
            (r['plan'].retired_at and r['plan'].retired_at >= decision.created_at) for r in controls):
        messages.append('Plano de controle alterado após liberação: reavaliar a decisão técnica')
    # A new calibration or maintenance is a new technical basis for use, even if satisfactory.
    # Routine checks do not require re-release unless a failure, lapse or correction occurred.
    if decision and decision.decision=='release':
        if any(ev.kind in ('calibration','maintenance') and ev.created_at >= decision.created_at for ev in events):
            messages.append('Nova calibração ou manutenção após liberação: avaliar e liberar novamente')
        for kind,required in (('calibration',eq.calibration_required),('check',eq.verification_required)):
            if not required or legacy_covered(controls,kind):continue
            history=sorted([e for e in events if e.kind==kind and not getattr(e,'control_id',None) and e.outcome=='pass'],key=lambda e:(e.performed_on,e.id))
            if any(b.created_at>=decision.created_at and a.next_due and b.performed_on>a.next_due for a,b in zip(history,history[1:])):
                messages.append('Controle geral executado após vencimento: reavaliar liberação')
    # A late renewal of a mandatory plan does not restore the previous release.
    if decision and decision.decision=='release':
        for r in controls:
            p=r['plan']
            if p.retired_at or not p.mandatory:continue
            history=sorted([e for e in events if getattr(e,'control_id',None)==p.id and e.outcome=='pass'],key=lambda e:(e.performed_on,e.id))
            if any(b.created_at>=decision.created_at and b.performed_on>next_control_due(a.performed_on,p.interval_value,p.interval_unit) for a,b in zip(history,history[1:])):
                messages.append(f'Controle individual — {p.title}: execução após vencimento, reavaliar liberação')
    if messages:
        return 'attention','Não liberado',messages
    return 'released','Liberado para uso',[]



def due_overview(eq, events, today=None, controls=(), profile=None):
    """Próximo controle programado ativo, sem confundir prazo com liberação."""
    today = today or date.today()
    dates = []
    for required, kind in ((eq.calibration_required, 'calibration'),
                           (eq.verification_required, 'check')):
        if not required or legacy_covered(controls,kind):
            continue
        event = _latest(events, kind)
        if event and event.outcome == 'pass' and event.next_due:
            dates.append((event.next_due, 'Calibração' if kind=='calibration' else 'Verificação'))
    dates.extend((r['due'],r['plan'].title) for r in controls if not r['plan'].retired_at)
    if (profile or {}).get('type')=='reference' and profile.get('reference_expiry'):
        dates.append((date.fromisoformat(profile['reference_expiry']),'Validade do material de referência'))
    if not eq.active or not dates:
        return None, '', None
    next_due, kind = min(dates)
    days = (next_due - today).days
    return next_due, kind, days



def missing_required_schedule(eq, events, controls=()):
    """Exige data futura definida para cada controle aplicavel; nao usa a liberacao como substituto."""
    if not eq.active:
        return False
    for required, kind in ((eq.calibration_required, 'calibration'),
                           (eq.verification_required, 'check')):
        if required and not legacy_covered(controls,kind):
            event = _latest(events, kind)
            if not event or event.outcome != 'pass' or not event.next_due:
                return True
    return any(r['plan'].mandatory and not r['plan'].retired_at and (not r['last'] or r['state']=='failed') for r in controls)


def agenda_rows(data, today=None):
    """One row per effective control, including pending legacy requirements and reference expiry."""
    today=today or date.today();eq=data['item'];out=[]
    if not eq.active or eq.deleted_at is not None:return out
    def add(title,kind,last,due,state,path,plan=None):
        days=(due-today).days if due else None
        if state=='current' and days is not None and days<=30:state='soon'
        out.append(dict(item=eq,title=title,kind=kind,last=last,due=due,days=days,state=state,path=path,plan=plan))
    for r in data['controls']:
        p=r['plan']
        if p.retired_at:continue
        add(p.title,p.kind,r['last'],r['due'],r['state'],f'/equipment/{eq.id}?sgqpage=controles&control_view=detail&control_id={p.id}',p)
    for required,kind in ((eq.calibration_required,'calibration'),(eq.verification_required,'check'),(False,'maintenance')):
        if legacy_covered(data['controls'],kind):continue
        last=_latest(data['events'],kind)
        if not required and not (last and (last.next_due or last.outcome=='fail')):continue
        due=last.next_due if last else None
        state='failed' if last and last.outcome=='fail' else 'initial' if not last or last.outcome!='pass' or not due else 'overdue' if due<today else 'current'
        add(EVENT_TYPES[kind],kind,last,due,state,f'/equipment/{eq.id}?sgqpage=evento&kind={kind}')
    profile=data['profile']
    if profile.get('type')=='reference' and profile.get('reference_expiry'):
        due=date.fromisoformat(profile['reference_expiry']);add('Validade do material de referência','reference',None,due,'overdue' if due<today else 'current',f'/equipment/{eq.id}?sgqpage=ficha')
    order={'failed':0,'overdue':1,'initial':2,'soon':3,'current':4}
    return sorted(out,key=lambda r:(order[r['state']],r['due'] or date.min,r['title']))


def compose_release_assessment(intended_use, acceptance_criteria, measurement_evaluation,
                               traceability, prior_impact, reason):
    """Memoria tecnica da decisao (append-only), sem substituir certificado ou POP."""
    fields = (
        ('Uso previsto / faixa de trabalho', intended_use),
        ('Critérios objetivos de aceitação / método', acceptance_criteria),
        ('Resultados, incerteza e correções aplicáveis', measurement_evaluation),
        ('Cadeia de rastreabilidade / referência documental', traceability),
        ('Desvios e impacto sobre resultados anteriores', prior_impact),
        ('Justificativa, restrições e decisão técnica', reason),
    )
    for title, value in fields:
        if len((value or '').strip()) < 8:
            raise HTTPException(400, f'Liberação: preencha {title} (mínimo 8 caracteres; justifique se não aplicável).')
    if any(len((value or '').strip()) > 600 for _, value in fields):
        raise HTTPException(400, 'Cada descrição técnica admite no máximo 600 caracteres.')
    text = 'AVALIAÇÃO DE ADEQUAÇÃO AO USO — SGQIA\n' + '\n'.join(
        f'{title}: {(value or "").strip()}' for title, value in fields
    )
    if len(text) > 4000:
        raise HTTPException(400, 'Fundamentação técnica excedeu 4000 caracteres.')
    return text

def equipment_filtered_rows(rows, query='', status='all', due='all'):
    """Mesmos filtros do inventário na tela e na exportação CSV."""
    query = (query or '').casefold().strip()
    if query:
        rows = [r for r in rows if query in (' '.join(
            str(getattr(r['item'], a) or '') for a in
            ('display_code', 'name', 'category', 'model', 'serial', 'location'))).casefold()]
    if status in ('released', 'attention', 'inativo'):
        rows = [r for r in rows if r['state'] == status]
    if due == 'unscheduled':
        rows = [r for r in rows if r['missing_schedule']]
    elif due in ('30', '60'):
        days_limit = int(due)
        rows = [r for r in rows if any(0 <= n <= days_limit for n in r.get('all_due_days', [r['due_in_days']]) if n is not None)]
    elif due == 'overdue':
        rows = [r for r in rows if any(n<0 for n in r.get('all_due_days', [r['due_in_days']]) if n is not None)]
    if due != 'all':
        rows = sorted(rows, key=lambda r: (
            r['next_due'] or date.max, r['item'].code))
    return rows


def excel_safe_cell(value):
    """Proteção contra fórmulas em campos textuais do CSV para Excel."""
    if isinstance(value, int):
        return value
    s = str(value or '').replace('\r', ' ').replace('\n', ' ')
    if s.lstrip().startswith(('=', '+', '-', '@')) or s.startswith(('\t', '\r')):
        return "'" + s
    return s


def _parse_date(value, *, allow_empty=True):
    if not value:
        if allow_empty: return None
        raise HTTPException(400,'Informe a data')
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise HTTPException(400,'Data inválida')


def register_equipment_routes(app, require_user, ctx, render, user_has_module, log):
    def permission(db,user,manage=False):
        if not user_has_module(db,user,'equipment',manage=manage):
            raise HTTPException(403,'Sem acesso ao módulo Equipamentos e calibrações')
        if manage and user.role not in ('master','manager'):
            raise HTTPException(403,'Alterações restritas à gestão autorizada')

    def get_eq(db,user,equipment_id):
        eq=db.query(LaboratoryEquipment).filter_by(id=equipment_id,org_id=user.org_id).first()
        if not eq:raise HTTPException(404,'Equipamento não encontrado')
        return eq

    def require_not_deleted(eq):
        if eq.deleted_at is not None:raise HTTPException(409,'Equipamento excluído: ficha histórica somente para consulta')

    def lock_for_write(db,eq,active_required=False):
        # Serializa a escrita com a exclusão do cadastro.
        require_not_deleted(eq)
        q=db.query(LaboratoryEquipment).filter_by(id=eq.id,org_id=eq.org_id,deleted_at=None)
        if active_required:q=q.filter_by(active=True)
        if q.update({'id':eq.id},synchronize_session=False)!=1:
            db.rollback();raise HTTPException(409,'Cadastro alterado ou excluído. Reabra a ficha.')
        db.refresh(eq)

    def summary(db,eq):
        events=current_events(db,eq.org_id,eq.id)
        decisions=(db.query(EquipmentDecision).filter_by(org_id=eq.org_id,equipment_id=eq.id)
                   .order_by(EquipmentDecision.created_at.desc(),EquipmentDecision.id.desc()).all())
        controls=control_rows(db,eq,events)
        profile_row=profile_latest(db,eq);profile=data_of(profile_row)
        state,label,reasons=equipment_state(eq,events,decisions,controls=controls,profile=profile)
        if eq.deleted_at is not None:label='Excluído';reasons=['Cadastro excluído. Histórico preservado; proibido utilizar.']
        next_due, due_label, due_in_days = due_overview(eq, events,controls=controls,profile=profile)
        all_days=[r['days'] for r in controls if eq.active and not r['plan'].retired_at]
        if eq.active and profile.get('type')=='reference' and profile.get('reference_expiry'):all_days.append((date.fromisoformat(profile['reference_expiry'])-date.today()).days)
        for required,kind in ((eq.calibration_required,'calibration'),(eq.verification_required,'check')):
            ev=_latest(events,kind)
            if eq.active and required and not legacy_covered(controls,kind) and ev and ev.outcome=='pass' and ev.next_due:
                all_days.append((ev.next_due-date.today()).days)
        return {'all_due_days':all_days,'item':eq,'events':events,'decisions':decisions,'state':state,'label':label,'reasons':reasons,
                'cal':_latest(events,'calibration'),'check':_latest(events,'check'),
                'next_due':next_due,'due_label':due_label,'due_in_days':due_in_days,
                'missing_schedule':missing_required_schedule(eq,events,controls), 'controls':controls,
                'latest_decision':decisions[0] if decisions else None, 'profile':profile, 'profile_row':profile_row, 'profile_missing':profile_missing(profile)}

    @app.get('/equipment',response_class=HTMLResponse)
    def equipment_home(request:Request, db:Session=Depends(get_db),user:User=Depends(require_user),
                       q:str='',status:str='all',due:str='all'):
        permission(db,user)
        items=db.query(LaboratoryEquipment).filter_by(org_id=user.org_id,deleted_at=None).order_by(LaboratoryEquipment.code).all()
        summaries=[summary(db,x) for x in items]
        deleted=db.query(LaboratoryEquipment).filter(LaboratoryEquipment.org_id==user.org_id,LaboratoryEquipment.deleted_at.isnot(None)).order_by(LaboratoryEquipment.deleted_at.desc(),LaboratoryEquipment.id.desc())
        deleted_count=deleted.count()
        rows=equipment_filtered_rows([summary(db,x) for x in deleted.all()],q,'all','all') if status=='deleted' else equipment_filtered_rows(summaries,q,status,due)
        totals={'all':len(items),'released':0,'attention':0,'inativo':0,
                'due30':0,'due60':0,'overdue':0,'unscheduled':0}
        for data in summaries:
            totals[data['state']]+=1
            if data['missing_schedule']: totals['unscheduled']+=1
            ns=data['all_due_days']
            if any(n<0 for n in ns): totals['overdue']+=1
            if any(0<=n<=30 for n in ns): totals['due30']+=1
            if any(0<=n<=60 for n in ns): totals['due60']+=1
        can_manage=user.role in ('master','manager') and user_has_module(db,user,'equipment',manage=True)
        legacy_count=0
        if can_manage:
            ids={x.id for x in items}|{x.id for x in deleted.all()}
            if ids:
                linked={x.event_id for x in db.query(EquipmentEvidenceLink).filter_by(org_id=user.org_id).all()}
                legacy_count=sum(1 for ev in db.query(EquipmentEvent).filter_by(org_id=user.org_id).all()
                                 if ev.equipment_id in ids and ev.id not in linked)
        control_items=sorted([(r['item'],c) for r in summaries if r['item'].active for c in r['controls'] if not c['plan'].retired_at],key=lambda pair:(pair[1]['due'],pair[0].code,pair[1]['plan'].id))
        return render('equipment_home.html',ctx(request,db,rows=rows,totals=totals,query=q,status=status,due=due,control_items=control_items,agenda=sorted([c for r in equipment_filtered_rows(summaries,q,'all','all') for c in agenda_rows(r)],key=lambda c:({'failed':0,'overdue':1,'initial':2,'soon':3,'current':4}[c['state']],c['due'] or date.min,c['item'].code)),
                                                can_manage=can_manage,legacy_count=legacy_count,deleted_count=deleted_count))

    @app.get('/equipment/export.csv')
    def equipment_export_csv(db:Session=Depends(get_db),user:User=Depends(require_user),
                             q:str='',status:str='all',due:str='all'):
        """Inventário técnico, protegido pelo mesmo perfil de leitura da tela."""
        permission(db,user)
        items=db.query(LaboratoryEquipment).filter_by(org_id=user.org_id,deleted_at=None).order_by(LaboratoryEquipment.code).all()
        if status=='deleted':
            items=db.query(LaboratoryEquipment).filter(LaboratoryEquipment.org_id==user.org_id,LaboratoryEquipment.deleted_at.isnot(None)).order_by(LaboratoryEquipment.deleted_at.desc(),LaboratoryEquipment.id.desc()).all()
        rows=equipment_filtered_rows([summary(db,x) for x in items],q,status,'all' if status=='deleted' else due)
        out=io.StringIO(newline='')
        writer=csv.writer(out,delimiter=';',lineterminator='\r\n')
        headers=['Código','Equipamento','Categoria','Fabricante','Modelo','Nº de série',
                         'Local','Ativo','Calibração exigida','Verificação exigida',
                         'Última calibração','Próxima calibração',
                         'Última verificação','Próxima verificação',
                         'Próximo controle','Tipo do próximo controle',
                         'Dias para vencer','Situação para uso','Justificativas',
                         'Controle obrigatório sem execução válida ou prazo','Última decisão técnica','Fundamentação da decisão','Uso previsto / observações']
        if status=='deleted':headers+=['ID histórico','Excluído em (UTC)','Excluído por (ID)','Justificativa de exclusão']
        writer.writerow(headers)
        def fmt(v): return v.strftime('%d/%m/%Y') if v else ''
        for r in rows:
            eq=r['item'];cal=r['cal'];check=r['check']
            vals=[eq.display_code,eq.name,eq.category,eq.manufacturer,eq.model,eq.serial,eq.location,
                  'Sim' if eq.active else 'Não',
                  'Sim' if eq.calibration_required else 'Não',
                  'Sim' if eq.verification_required else 'Não',
                  fmt(cal.performed_on) if cal else '',fmt(cal.next_due) if cal else '',
                  fmt(check.performed_on) if check else '',fmt(check.next_due) if check else '',
                  fmt(r['next_due']),r['due_label'],
                  r['due_in_days'] if r['due_in_days'] is not None else '',
                  r['label'],'; '.join(r['reasons']),
                  'Sim' if r['missing_schedule'] else 'Não',
                  ('Liberação' if r['latest_decision'].decision=='release' else 'Bloqueio') if r['latest_decision'] else '',
                  r['latest_decision'].reason if r['latest_decision'] else '', eq.technical_note]
            if status=='deleted':vals += [eq.id,eq.deleted_at.isoformat(),eq.deleted_by_id,eq.deletion_reason]
            writer.writerow([excel_safe_cell(v) for v in vals])
        data='\ufeff'+out.getvalue()
        return Response(content=data,media_type='text/csv; charset=utf-8',headers={
            'Content-Disposition':'attachment; filename="SGQIA_inventario_equipamentos.csv"',
            'Cache-Control':'no-store',
            'X-Content-Type-Options':'nosniff'
        })

    @app.get('/equipment/labels.pdf')
    def equipment_labels(db:Session=Depends(get_db),user:User=Depends(require_user),q:str='',status:str='all',due:str='all'):
        permission(db,user)
        if status=='deleted':raise HTTPException(400,'Não emitir etiquetas de equipamentos excluídos')
        items=db.query(LaboratoryEquipment).filter_by(org_id=user.org_id,deleted_at=None).order_by(LaboratoryEquipment.code).all()
        rows=equipment_filtered_rows([summary(db,x) for x in items],q,status,due)
        if not rows or len(rows)>100:raise HTTPException(400,'Selecione de 1 a 100 equipamentos usando os filtros do inventário')
        from .equipment_labels import labels_pdf
        return Response(labels_pdf(rows),media_type='application/pdf',headers={'Content-Disposition':'attachment; filename="SGQIA_etiquetas.pdf"','Cache-Control':'no-store'})

    @app.get('/equipment/{equipment_id}/label.pdf')
    def equipment_label(equipment_id:int,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user);eq=get_eq(db,user,equipment_id);require_not_deleted(eq)
        from .equipment_labels import labels_pdf
        return Response(labels_pdf([summary(db,eq)]),media_type='application/pdf',headers={'Content-Disposition':'attachment; filename="SGQIA_etiqueta.pdf"','Cache-Control':'no-store'})

    @app.post('/equipment')
    def equipment_create(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user),
                         code:str=Form(...),name:str=Form(...),category:str=Form(''),manufacturer:str=Form(''),
                         model:str=Form(''),serial:str=Form(''),location:str=Form(''),
                         calibration_required:str=Form(''),verification_required:str=Form(''),
                         technical_note:str=Form('')):
        permission(db,user,manage=True)
        code=code.strip().upper();name=name.strip()
        if not code or len(code)>80 or code.startswith(DELETED_CODE_PREFIX) or not name or len(name)>220:
            raise HTTPException(400,'Código ou nome inválido')
        if db.query(LaboratoryEquipment.id).filter_by(org_id=user.org_id,code=code).first():
            raise HTTPException(409,'Código já utilizado neste laboratório')
        eq=LaboratoryEquipment(org_id=user.org_id,code=code,name=name,category=category.strip()[:100],
            manufacturer=manufacturer.strip()[:140],model=model.strip()[:140],serial=serial.strip()[:140],
            location=location.strip()[:150],calibration_required=(calibration_required=='yes'),
            verification_required=(verification_required=='yes'),technical_note=technical_note.strip()[:4000],
            created_by_id=user.id)
        try:
            db.add(eq);db.flush()
            log(db,user.org_id,user.id,'Equipamento cadastrado','equipment',eq.id,code)
            db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Código já utilizado ou alteração concorrente')
        return RedirectResponse(f'/equipment/{eq.id}?notice=created',status_code=303)

    def equipment_snapshot(eq):
        return {k:getattr(eq,k) for k in ('code','name','category','manufacturer','model','serial','location','calibration_required','verification_required','technical_note','active','deleted_at','deleted_by_id','deleted_code','deletion_reason')}

    def equipment_token(eq):
        return hashlib.sha256(json.dumps(equipment_snapshot(eq),sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

    @app.post('/equipment/{equipment_id}/maintain')
    async def equipment_maintain(equipment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        if user.role!='master':raise HTTPException(403,'Manutenção cadastral e retirada restritas ao Master')
        eq=get_eq(db,user,equipment_id);require_not_deleted(eq);f=await request.form();before=equipment_snapshot(eq)
        if f.get('version')!=equipment_token(eq):raise HTTPException(409,'Cadastro alterado. Reabra a ficha.')
        op=str(f.get('operation',''));reason=str(f.get('reason','')).strip()
        if not 5<=len(reason)<=2000:raise HTTPException(400,'Justificativa obrigatória (5 a 2000 caracteres)')
        after=dict(before)
        if op=='edit':
            for k,n in [('code',80),('name',220),('category',100),('manufacturer',140),('model',140),('serial',140),('location',150),('technical_note',4000)]:
                v=str(f.get(k,'')).strip()
                if len(v)>n or (k in ('code','name') and not v):raise HTTPException(400,'Campo inválido: '+k)
                after[k]=v.upper() if k=='code' else v
            if after['code'].startswith(DELETED_CODE_PREFIX):raise HTTPException(400,'Código reservado pelo sistema')
            after.update(calibration_required=f.get('calibration_required')=='yes',verification_required=f.get('verification_required')=='yes')
        elif op in ('archive','restore'):
            if f.get('confirm')!=('RETIRAR' if op=='archive' else 'REATIVAR'):raise HTTPException(400,'Confirme a operação')
            after['active']=op=='restore'
        elif op=='delete':
            if request.session.get('impersonating'):raise HTTPException(403,'Exclusão requer sessão direta do laboratório')
            if f.get('confirm')!='EXCLUIR':raise HTTPException(400,'Digite EXCLUIR para confirmar')
            # A chave original é preservada à parte; o índice único existente continua
            # garantindo um só cadastro não excluído com o código por laboratório.
            after.update(active=False,deleted_at=datetime.utcnow(),deleted_by_id=user.id,
                         deleted_code=eq.code,deletion_reason=reason,
                         code=DELETED_CODE_PREFIX+uuid4().hex.upper())
        else:raise HTTPException(400,'Operação inválida')
        if after==before:raise HTTPException(409,'Nenhuma alteração')
        if db.query(LaboratoryEquipment).filter_by(org_id=user.org_id,code=after['code']).filter(LaboratoryEquipment.id!=eq.id).first():raise HTTPException(409,'Código já utilizado')
        # Toda mudança técnica ou de identidade invalida a decisão anterior. Alterações de localização/nota não fazem isso.
        technical=any(after[k]!=before[k] for k in ('code','name','category','manufacturer','model','serial','calibration_required','verification_required','active','location'))
        try:
            updated=db.query(LaboratoryEquipment).filter_by(id=equipment_id,org_id=user.org_id,**before).update(after,synchronize_session=False)
            if updated!=1:db.rollback();raise HTTPException(409,'Cadastro alterado simultaneamente')
            if technical:
                db.add(EquipmentDecision(org_id=user.org_id,equipment_id=equipment_id,decision='block',reason=('Cadastro excluído; uso proibido: ' if op=='delete' else 'Reavaliar situação após manutenção cadastral/retirada: ')+reason[:500],created_by_id=user.id))
            log(db,user.org_id,user.id,'equipment_'+op,'equipment',equipment_id,json.dumps({'reason':reason,'before':before,'after':after,'technical_block':technical},ensure_ascii=False,default=str));db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Código já utilizado ou alteração concorrente')
        if op=='delete':return RedirectResponse('/equipment?notice=deleted',303)
        return RedirectResponse(f'/equipment/{equipment_id}?sgqpage=cadastro&notice=maintained',303)

    @app.get('/equipment/{equipment_id}',response_class=HTMLResponse)
    def equipment_detail(equipment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user)
        eq=get_eq(db,user,equipment_id)
        data=summary(db,eq)
        can_manage=user.role in ('master','manager') and user_has_module(db,user,'equipment',manage=True)
        can_manage=can_manage and eq.deleted_at is None
        names={x.id:x.name for x in db.query(User).filter_by(org_id=user.org_id).all()}
        links=db.query(EquipmentEvidenceLink).filter_by(org_id=user.org_id,equipment_id=eq.id).all()
        by_event={x.event_id:x.record_id for x in links}
        record_ids=[x.record_id for x in links]
        attached=db.query(EvidenceAttachment).filter(EvidenceAttachment.org_id==user.org_id,
            EvidenceAttachment.record_id.in_(record_ids)).all() if record_ids else []
        attachments={x.record_id:x for x in attached}
        synced={x.attachment_id for x in db.query(EvidenceDriveCopy).filter_by(org_id=user.org_id,drive_id=user.organization.cloud_drive_id).all()}
        amendments=db.query(EquipmentEventAmendment).filter_by(org_id=user.org_id,equipment_id=eq.id).order_by(EquipmentEventAmendment.id.desc()).all()
        audit_amendments={}
        for a in amendments:audit_amendments.setdefault(a.event_id,[]).append(a)
        doc_access=user_has_module(db,user,'documents')
        docs=[d for d in db.query(Document).filter_by(org_id=user.org_id).order_by(Document.code).all() if user_can_access_document(db,user,d)] if doc_access else []
        doc_by_id={d.id:d for d in docs}
        profile_history=db.query(EquipmentProfileRevision).filter_by(org_id=user.org_id,equipment_id=eq.id).order_by(EquipmentProfileRevision.id.desc()).all()
        control_reviews=db.query(EquipmentControlReview).filter_by(org_id=user.org_id,equipment_id=eq.id).order_by(EquipmentControlReview.id.desc()).all()
        return render('equipment_detail.html',ctx(request,db,**data,agenda=agenda_rows(data),can_manage=can_manage,names=names,
                                                  event_types=EVENT_TYPES,by_event=by_event,attachments=attachments,synced=synced,
                                                  profile_types=TYPES,ownership_types=OWNERSHIP,availability_types=AVAILABILITY,profile_fields=FIELDS,profile_history=[(r,data_of(r)) for r in profile_history],profile_docs=doc_by_id,doc_access=doc_access,control_reviews=control_reviews,
                                                  audit_amendments=audit_amendments, equipment_version=equipment_token(eq), original_events={e.id:e for e in db.query(EquipmentEvent).filter_by(org_id=user.org_id,equipment_id=eq.id).all()},
                                                  can_view_records=user_has_module(db,user,'records'),
                                                  equipment_assistant_available=can_manage and eq.active and not request.session.get('impersonating') and equipment_ai_enabled(db,user)))

    @app.post('/equipment/{equipment_id}/profile')
    async def equipment_profile_save(equipment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        eq=get_eq(db,user,equipment_id);lock_for_write(db,eq,active_required=True)
        f=await request.form();previous=profile_latest(db,eq);before=data_of(previous)
        if f.get('version')!=str(previous.id if previous else 0) or f.get('equipment_version')!=equipment_token(eq):
            raise HTTPException(409,'Ficha alterada. Reabra antes de salvar.')
        reason=str(f.get('reason','')).strip();location=str(f.get('location','')).strip()
        if not 5<=len(reason)<=2000 or len(location)>150:raise HTTPException(400,'Informe justificativa e localização válida')
        data=parse_profile(f,before)
        data['location']=location
        # The links are editable only with access to the Document module. Preserve inaccessible links.
        ids=set(before.get('document_ids',[]))
        if user_has_module(db,user,'documents'):
            visible={d.id:d for d in db.query(Document).filter_by(org_id=user.org_id).all() if user_can_access_document(db,user,d)}
            try:requested={int(v) for v in f.getlist('document_ids')}
            except ValueError:raise HTTPException(400,'Documento inválido')
            if len(requested)>100 or any(i not in visible or (visible[i].status!='active' and i not in ids) for i in requested):raise HTTPException(404,'Documento não disponível')
            ids=(ids-set(visible))|requested
        elif f.getlist('document_ids'):raise HTTPException(403,'Sem acesso aos documentos')
        data['document_ids']=sorted(ids)
        if data==before and eq.location==location:raise HTTPException(409,'Nenhuma alteração')
        # Initial completion does not invalidate legacy decisions solely because new fields exist.
        # Actual relocation, unavailability and changes to technical data already documented require reassessment.
        technical=(eq.location or '')!=location or bool(profile_blockers(data)) or bool(previous and any(data.get(k)!=before.get(k) for k in data if k!='location'))
        if not previous and (data['availability']!='available' or f.get('legacy_confirm')!='yes'):
            # Do not silently carry a legacy release over new technical requirements.
            last=db.query(EquipmentDecision).filter_by(org_id=eq.org_id,equipment_id=eq.id).order_by(EquipmentDecision.created_at.desc(),EquipmentDecision.id.desc()).first()
            if data['availability']!='available' or (last and last.decision=='release'):technical=True
        eq.location=location
        row=EquipmentProfileRevision(org_id=user.org_id,equipment_id=eq.id,snapshot=json.dumps(data,ensure_ascii=False,sort_keys=True),reason=reason,created_by_id=user.id)
        db.add(row);db.flush()
        if technical:db.add(EquipmentDecision(org_id=user.org_id,equipment_id=eq.id,decision='block',reason='Reavaliar adequação após alteração da ficha técnica / movimentação: '+reason[:500],created_by_id=user.id))
        log(db,user.org_id,user.id,'Ficha técnica versionada','equipment_profile',row.id,json.dumps({'equipment_id':eq.id,'reason':reason,'before':before,'after':data,'technical_block':technical},ensure_ascii=False));db.commit()
        return RedirectResponse(f'/equipment/{eq.id}?sgqpage=ficha&notice=profile',303)

    @app.post('/equipment/{equipment_id}/controls/{control_id}/review')
    def equipment_control_review(equipment_id:int,control_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user),decision:str=Form(...),reason:str=Form(...),interval_value:int=Form(0),interval_unit:str=Form('months'),first_due:str=Form('')):
        permission(db,user,manage=True);eq=get_eq(db,user,equipment_id);lock_for_write(db,eq,active_required=True)
        plan=db.query(EquipmentControl).filter_by(id=control_id,org_id=user.org_id,equipment_id=eq.id,retired_at=None).first()
        if not plan:raise HTTPException(404,'Plano não encontrado ou retirado')
        if decision not in ('maintain','replace') or not 15<=len(reason.strip())<=2000:raise HTTPException(400,'Informe decisão e fundamentação da análise (mínimo 15 caracteres)')
        new=None
        if decision=='replace':
            rows=control_rows(db,eq,current_events(db,eq.org_id,eq.id))
            if any(r['plan'].id==plan.id and r['state']=='failed' for r in rows):raise HTTPException(409,'Regularize o resultado insatisfatório antes de substituir a periodicidade')
            if interval_unit not in ('days','months') or not 1<=interval_value<=(3650 if interval_unit=='days' else 120):raise HTTPException(400,'Periodicidade inválida')
            due=_parse_date(first_due,allow_empty=False)
            if not date(1900,1,1)<=due<=date(2100,12,31):raise HTTPException(400,'Prazo inválido')
            if (plan.interval_value,plan.interval_unit)==(interval_value,interval_unit):raise HTTPException(400,'Intervalo igual; registre a manutenção da periodicidade')
            plan.retired_at=datetime.utcnow();plan.retired_by_id=user.id;plan.retirement_reason=reason.strip()
            new=EquipmentControl(org_id=user.org_id,equipment_id=eq.id,title=plan.title,kind=plan.kind,interval_value=interval_value,interval_unit=interval_unit,first_due=due,criteria=plan.criteria,method=plan.method,mandatory=plan.mandatory,replaces_legacy=plan.replaces_legacy,created_by_id=user.id)
            db.add(new);db.flush()
        row=EquipmentControlReview(org_id=user.org_id,equipment_id=eq.id,control_id=plan.id,decision=decision,reason=reason.strip(),new_control_id=new.id if new else None,created_by_id=user.id)
        db.add(row);db.flush();log(db,user.org_id,user.id,'Periodicidade analisada','equipment_control_review',row.id,eq.code+' | '+reason.strip());db.commit()
        return RedirectResponse(f'/equipment/{eq.id}?sgqpage=controles&control_view=detail&control_id={new.id if new else plan.id}',303)

    @app.post('/equipment/{equipment_id}/controls')
    def equipment_control_create(equipment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user),
                                 title:str=Form(...),kind:str=Form(...),interval_value:int=Form(...),interval_unit:str=Form(...),
                                 first_due:str=Form(...),criteria:str=Form(...),method:str=Form(...),
                                 mandatory:str=Form(''),replaces_legacy:str=Form('')):
        permission(db,user,manage=True)
        eq=get_eq(db,user,equipment_id)
        if not eq.active:raise HTTPException(400,'Equipamento inativo')
        lock_for_write(db,eq,active_required=True)
        if kind not in ('calibration','check','maintenance') or interval_unit not in ('days','months'):
            raise HTTPException(400,'Tipo ou unidade inválida')
        if not 1<=interval_value<=(3650 if interval_unit=='days' else 120):raise HTTPException(400,'Periodicidade inválida')
        if not 3<=len(title.strip())<=180 or not 5<=len(criteria.strip())<=2000 or not 5<=len(method.strip())<=2000:
            raise HTTPException(400,'Informe nome, método e critérios de aceitação')
        due=_parse_date(first_due,allow_empty=False)
        if not date(1900,1,1)<=due<=date(2100,12,31):raise HTTPException(400,'Data fora da faixa permitida')
        mandatory=mandatory=='yes';replace=replaces_legacy=='yes'
        if replace and not (mandatory and ((kind=='calibration' and eq.calibration_required) or (kind=='check' and eq.verification_required))):
            raise HTTPException(400,'Substituição do controle genérico requer controle obrigatório do mesmo tipo')
        existing=db.query(EquipmentControl).filter_by(org_id=user.org_id,equipment_id=eq.id,retired_at=None).all()
        if any(p.title.casefold()==title.strip().casefold() for p in existing):raise HTTPException(409,'Já existe controle ativo com esse nome')
        plan=EquipmentControl(org_id=user.org_id,equipment_id=eq.id,title=title.strip(),kind=kind,interval_value=interval_value,
          interval_unit=interval_unit,first_due=due,criteria=criteria.strip(),method=method.strip(),mandatory=mandatory,replaces_legacy=replace,created_by_id=user.id)
        db.add(plan);db.flush();log(db,user.org_id,user.id,'Plano metrológico cadastrado','equipment_control',plan.id,eq.code+' | '+plan.title);db.commit()
        return RedirectResponse(f'/equipment/{eq.id}?sgqpage=controles&notice=control',status_code=303)

    @app.post('/equipment/{equipment_id}/controls/{control_id}/retire')
    def equipment_control_retire(equipment_id:int,control_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user),reason:str=Form(...)):
        permission(db,user,manage=True);eq=get_eq(db,user,equipment_id);lock_for_write(db,eq)
        plan=db.query(EquipmentControl).filter_by(id=control_id,org_id=user.org_id,equipment_id=eq.id).first()
        if not plan:raise HTTPException(404,'Controle inexistente')
        if plan.retired_at:raise HTTPException(409,'Controle já retirado')
        if not 15<=len(reason.strip())<=2000:raise HTTPException(400,'Justifique retirada, impacto e tratamento de pendências')
        plan.retired_at=datetime.utcnow();plan.retired_by_id=user.id;plan.retirement_reason=reason.strip()
        log(db,user.org_id,user.id,'Plano metrológico retirado','equipment_control',plan.id,eq.code+' | '+reason.strip()[:180]);db.commit()
        return RedirectResponse(f'/equipment/{eq.id}?sgqpage=controles&notice=control',status_code=303)

    @app.post('/equipment/{equipment_id}/events')
    async def equipment_event(equipment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user),
                              kind:str=Form(...),performed_on:str=Form(...),outcome:str=Form('info'),
                              reference:str=Form(''),provider:str=Form(''),next_due:str=Form(''),
                              note:str=Form(''),evidence:UploadFile|None=File(None),control_id:int=Form(0),intervention:str=Form('')):
        permission(db,user,manage=True)
        eq=get_eq(db,user,equipment_id)
        if not eq.active:raise HTTPException(400,'Equipamento inativo')
        lock_for_write(db,eq,active_required=True)
        plan=None
        if control_id:
            plan=db.query(EquipmentControl).filter_by(id=control_id,org_id=user.org_id,equipment_id=eq.id,retired_at=None).first()
            if not plan:raise HTTPException(404,'Controle individual não encontrado ou retirado')
            kind=plan.kind
            if outcome not in ('pass','fail') or not reference.strip() or not note.strip():
                raise HTTPException(400,'Informe resultado, referência e avaliação dos critérios do controle individual')
        if kind not in EVENT_TYPES or outcome not in ('pass','fail','info'):
            raise HTTPException(400,'Evento ou resultado inválido')
        if kind in ('calibration','check') and outcome=='info':
            raise HTTPException(400,'Informe se a calibração/verificação foi satisfatória')
        day=_parse_date(performed_on,allow_empty=False)
        if day>date.today():raise HTTPException(400,'Evento não pode ter data futura')
        due=(next_control_due(day,plan.interval_value,plan.interval_unit) if outcome=='pass' else day) if plan else _parse_date(next_due)
        if due and due<day:raise HTTPException(400,'Próxima data anterior ao evento')
        if kind=='calibration' and outcome=='pass' and not reference.strip():
            raise HTTPException(400,'Informe a referência do certificado ou registro de calibração')
        if kind in ('calibration','check') and outcome=='pass' and not (reference.strip() or note.strip()):
            raise HTTPException(400,'Informe referência ou evidência de resultado')
        intervention_types={'damage':'Dano / defeito','repair':'Reparo','adjustment':'Ajuste','modification':'Modificação','return':'Retorno ao uso','preventive':'Manutenção preventiva'}
        if intervention and (intervention not in intervention_types or kind not in ('maintenance','occurrence')):raise HTTPException(400,'Classificação de intervenção inválida')
        if intervention=='damage' and outcome!='fail':raise HTTPException(400,'Dano ou defeito deve ser registrado como não satisfatório')
        if intervention and not note.strip():raise HTTPException(400,'Descreva a intervenção e o tratamento')
        if intervention:note=intervention_types[intervention]+': '+note.strip()
        ev=EquipmentEvent(org_id=user.org_id,equipment_id=eq.id,kind=kind,performed_on=day,
                          outcome=outcome,reference=reference.strip()[:180],provider=provider.strip()[:180],
                          next_due=due,note=note.strip()[:4000],stored_file=None,original_filename=None,
                          created_by_id=user.id)
        created=None
        try:
            db.add(ev);db.flush()
            if intervention:db.add(EquipmentDecision(org_id=user.org_id,equipment_id=eq.id,decision='block',reason='Reavaliar após '+intervention_types[intervention]+' | Evento #'+str(ev.id),created_by_id=user.id))
            if plan:db.add(EquipmentControlEvent(org_id=user.org_id,equipment_id=eq.id,control_id=plan.id,event_id=ev.id))
            rec,att,created=link_event(db,user.org_id,ev,eq,user.id,evidence)
            if plan:
                rec.title=f'{eq.code} — {plan.title}'[:220]
                rec.notes=f'Plano individual #{plan.id} | Critérios: {plan.criteria} | '+(rec.notes or '')
            log(db,user.org_id,user.id,'Evento metrológico registrado','equipment_event',ev.id,
                f'{eq.code} | {kind} | {outcome} | {performed_on} | Registro {rec.code}')
            db.commit()
        except Exception:
            db.rollback()
            if created: created.unlink(missing_ok=True)
            raise
        synced=sync_att(db,user.organization,rec,att,user.id)
        warning='&drive_pending=1' if att and not synced and user.organization.cloud_provider=='google_drive' else ''
        return RedirectResponse(f'/equipment/{eq.id}?notice=event{warning}'+('&sgqpage=controles' if plan else ''),status_code=303)

    @app.post('/equipment/import-legacy')
    def equipment_import_legacy(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        # Importacao explicita, idempotente, em lotes pequenos; nada e apagado do legado.
        existing={x.event_id for x in db.query(EquipmentEvidenceLink).filter_by(org_id=user.org_id).all()}
        all_rows=db.query(EquipmentEvent).filter_by(org_id=user.org_id).order_by(EquipmentEvent.id).all()
        count=0;pending=[]
        for ev in all_rows:
            if ev.id in existing:continue
            if count>=50:break
            eq=get_eq(db,user,ev.equipment_id)
            created=None
            try:
                rec,att,created=link_event(db,user.org_id,ev,eq,user.id,migrate_legacy=True)
                log(db,user.org_id,user.id,'Evento antigo integrado a registros','equipment_event',ev.id,rec.code)
                db.commit()
            except Exception:
                db.rollback()
                if created:created.unlink(missing_ok=True)
                raise
            pending.append((rec,att))
            count+=1
        for rec,att in pending:sync_att(db,user.organization,rec,att,user.id)
        return RedirectResponse(f'/equipment?migrated={count}',status_code=303)

    @app.post('/equipment/{equipment_id}/events/{event_id}/amend')
    def equipment_amend(equipment_id:int,event_id:int,request:Request,
                        db:Session=Depends(get_db),user:User=Depends(require_user),
                        action:str=Form(...),performed_on:str=Form(...),outcome:str=Form(...),
                        reference:str=Form(''),provider:str=Form(''),next_due:str=Form(''),
                        note:str=Form(''),justification:str=Form(...),
                        evidence:UploadFile|None=File(None)):
        permission(db,user,manage=True)
        eq=get_eq(db,user,equipment_id);lock_for_write(db,eq)
        ev=db.query(EquipmentEvent).filter_by(id=event_id,equipment_id=equipment_id,org_id=user.org_id).first()
        if not ev:raise HTTPException(404,'Registro inexistente')
        if action not in ('correct','void') or len(justification.strip())<10:
            raise HTTPException(400,'Informe o motivo da retificação/anulação (mínimo 10 caracteres)')
        current=next(e for e in current_events(db,user.org_id,equipment_id) if e.id==event_id)
        if current.annulled:raise HTTPException(409,'Este evento já foi anulado')
        day=_parse_date(performed_on,allow_empty=False)
        plan=db.query(EquipmentControl).filter_by(id=current.control_id,org_id=user.org_id,equipment_id=eq.id).first() if current.control_id else None
        if plan and action=='correct' and (outcome not in ('pass','fail') or not reference.strip() or not note.strip()):
            raise HTTPException(400,'Informe resultado, referência e avaliação dos critérios do controle individual')
        due=(next_control_due(day,plan.interval_value,plan.interval_unit) if outcome=='pass' else day) if plan else _parse_date(next_due)
        if day>date.today() or due and due<day:raise HTTPException(400,'Datas inconsistentes')
        if outcome not in ('pass','fail','info') or ev.kind in ('check','calibration') and outcome=='info':
            raise HTTPException(400,'Resultado inválido para o evento')
        if action=='correct' and outcome=='pass' and ev.kind=='calibration' and not reference.strip():
            raise HTTPException(400,'Informe a referência de calibração')
        if action=='correct' and outcome=='pass' and ev.kind in ('check','calibration') and not (reference.strip() or note.strip()):
            raise HTTPException(400,'Informe a referência ou evidência de resultado')
        previous=f'data={current.performed_on};resultado={current.outcome};proxima={current.next_due};ref={current.reference}'
        amendment=EquipmentEventAmendment(org_id=user.org_id,equipment_id=equipment_id,event_id=event_id,
            action=action,performed_on=day,outcome=outcome,reference=reference.strip()[:180],
            provider=provider.strip()[:180],next_due=due,note=note.strip()[:4000],
            justification=justification.strip()[:2000],changed_by_id=user.id)
        db.add(amendment)
        link=db.query(EquipmentEvidenceLink).filter_by(org_id=user.org_id,event_id=event_id).first()
        created=None;att=None;rec=None
        try:
            if link:
                rec=db.query(EvidenceRecord).filter_by(id=link.record_id,org_id=user.org_id).first()
                if rec:
                    if action=='correct':
                        rec.event_date=day
                        rec.notes=(f'Controle metrológico {eq.code} | Evento #{event_id} | '
                              f'{ev.kind} | Resultado: {outcome} | Ref.: {reference.strip()[:180]} | '
                              f'Próxima: {due or "não definida"}. Retificado; consulte o histórico.')
                        if plan:rec.notes=f'Plano individual #{plan.id} | Critérios: {plan.criteria} | '+rec.notes
                    else:
                        rec.notes=(f'EVENTO ANULADO no controle do equipamento {eq.code}. '
                                   f'Motivo: {justification.strip()[:1600]}. '
                                   'Original e anexos preservados no histórico.')
                    db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                        action='equipment_event_amended',details=f'{action} | anterior: {previous} | motivo: {justification.strip()[:1200]} '
                        f'| atual: data={day};resultado={outcome};proxima={due};ref={reference.strip()[:100]}'))
            if evidence and evidence.filename:
                if action!='correct':raise HTTPException(400,'Anexe evidência somente ao retificar, não ao anular')
                if not rec:raise HTTPException(409,'Integre o registro antigo antes de anexar nova evidência')
                from .records_module import _save_attachment, safe_attachment_path
                original,rel,size,digest,mime=_save_attachment(evidence,user.org_id,rec.id)
                created=safe_attachment_path(user.org_id,rec.id,Path(rel).name)
                att=EvidenceAttachment(org_id=user.org_id,record_id=rec.id,original_name=original,
                     relative_path=rel,size_bytes=size,sha256=digest,mime_type=mime,uploaded_by_id=user.id)
                db.add(att)
                db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                    action='attachment_supplemented',details=f'Anexo complementar à retificação: {original}; SHA-256={digest}'))
            log(db,user.org_id,user.id,'Evento metrológico retificado' if action=='correct' else 'Evento metrológico anulado',
                'equipment_event',event_id,json.dumps({'equipment_id':eq.id,'code':eq.code,'action':action,'reason':justification.strip()[:2000],
                'before':{k:getattr(current,k) for k in ('performed_on','outcome','reference','provider','next_due','note')},
                'after':{k:getattr(amendment,k) for k in ('performed_on','outcome','reference','provider','next_due','note')},
                'record_id':rec.id if rec else None},default=str,ensure_ascii=False))
            db.commit()
        except Exception:
            db.rollback()
            if created:created.unlink(missing_ok=True)
            raise
        if rec and att:sync_att(db,user.organization,rec,att,user.id)
        return RedirectResponse(f'/equipment/{equipment_id}?notice=amended#historico',status_code=303)

    @app.post('/equipment/{equipment_id}/decision')
    def equipment_decision(equipment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user),
                           decision:str=Form(...),reason:str=Form(...),
                           intended_use:str=Form(''),acceptance_criteria:str=Form(''),
                           measurement_evaluation:str=Form(''),traceability:str=Form(''),
                           prior_impact:str=Form('')):
        permission(db,user,manage=True)
        eq=get_eq(db,user,equipment_id)
        if not eq.active:raise HTTPException(400,'Equipamento inativo')
        lock_for_write(db,eq,active_required=True)
        if decision not in ('release','block') or not (5 <= len(reason.strip()) <= 600):
            raise HTTPException(400,'Decisão e justificativa de 5 a 600 caracteres obrigatórias')
        data=summary(db,eq)
        stored_reason = reason.strip()
        if decision == 'release':
            stored_reason = compose_release_assessment(
                intended_use, acceptance_criteria, measurement_evaluation,
                traceability, prior_impact, reason)
        if decision=='release':
            if profile_blockers(data['profile']):raise HTTPException(400,'; '.join(profile_blockers(data['profile'])))
            # Checar requisitos tecnicos separadamente da ultima decisao administrativa.
            blockers=[x for x in data['reasons'] if not x.startswith(('Sem liberação','Bloqueio registrado'))]
            # Uma ocorrência não conforme requer novo evento satisfatório ou tratamento justificado.
            if control_blockers(data['controls']):
                raise HTTPException(400,'Regularize os controles individuais antes de liberar: '+'; '.join(control_blockers(data['controls'])))
            if blockers and any((x.startswith(('Calibração','Verificação'))) for x in blockers):
                raise HTTPException(400,'Regularize calibração/verificação antes de liberar: '+'; '.join(blockers))
            # A successful event in another plan/type never clears a failure.
            retired={r['plan'].id for r in data['controls'] if r['plan'].retired_at}
            groups={}
            for ev in data['events']:
                if ev.annulled or getattr(ev,'control_id',None) in retired:continue
                key=(ev.kind,getattr(ev,'control_id',None))
                groups.setdefault(key,[]).append(ev)
            for group in groups.values():
                failures=[ev for ev in group if ev.outcome=='fail']
                if not failures:continue
                last=max(failures,key=lambda e:(e.performed_on,e.id))
                if not any(ev.outcome=='pass' and ev.performed_on>=last.performed_on and ev.id>last.id for ev in group):
                    raise HTTPException(400,'Existe uma falha registrada sem evidência posterior de regularização no mesmo controle')
        row=EquipmentDecision(org_id=user.org_id,equipment_id=eq.id,decision=decision,
                              reason=stored_reason,created_by_id=user.id)
        db.add(row);db.flush()
        log(db,user.org_id,user.id, 'Liberação para uso' if decision=='release' else 'Bloqueio para uso',
            'equipment_decision',row.id,eq.code+' | '+reason.strip()[:150])
        db.commit()
        return RedirectResponse(f'/equipment/{eq.id}?notice=decision',status_code=303)

    @app.get('/equipment/{equipment_id}/events/{event_id}/evidence')
    def equipment_evidence(equipment_id:int,event_id:int,request:Request,
                           db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user)
        eq=get_eq(db,user,equipment_id)
        ev=db.query(EquipmentEvent).filter_by(id=event_id,equipment_id=eq.id,org_id=user.org_id).first()
        if not ev:raise HTTPException(404)
        link=db.query(EquipmentEvidenceLink).filter_by(org_id=user.org_id,event_id=ev.id).first()
        if not link:
            raise HTTPException(409,'Integre este registro antigo à Gestão de Registros antes de consultar a evidência')
        att=db.query(EvidenceAttachment).filter_by(org_id=user.org_id,record_id=link.record_id).order_by(
            EvidenceAttachment.id.desc()).first()
        if not att:raise HTTPException(404,'Registro sem arquivo anexado')
        return RedirectResponse(f'/evidence/{link.record_id}/{att.id}/view',status_code=303)
