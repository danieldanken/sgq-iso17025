"""Ponte entre Equipamentos e Gestao de Registros — sem segunda guarda de evidencias.

Eventos originais e retificacoes sao imutaveis. Cada evento e associado a um
EvidenceRecord (categoria equipamento); anexos seguem o viewer e o Drive da Gestao
 de Registros. Migracao de eventos antigos e explicita e auditada.
"""
from __future__ import annotations
from datetime import date
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import mimetypes
import shutil

from fastapi import HTTPException
from .equipment_models import EquipmentEvidenceLink, EquipmentEventAmendment, EquipmentEvent, EquipmentControlEvent, EquipmentControl
from .models import EvidenceRecord, EvidenceAttachment, EvidenceEvent, EvidenceRetentionPolicy
from .records_module import _save_attachment, safe_attachment_path
from .records_drive import drive_ready, sync_one
from .services import add_months
from .storage import ROOT

LABELS={'calibration':'Calibração','check':'Verificação intermediária','maintenance':'Manutenção','occurrence':'Ocorrência'}


def current_events(db, org_id, equip_id):
    """Retorna evento efetivo, mantendo anulados visiveis no historico."""
    originals=db.query(EquipmentEvent).filter_by(org_id=org_id,equipment_id=equip_id).all()
    amendments=db.query(EquipmentEventAmendment).filter_by(org_id=org_id,equipment_id=equip_id).order_by(
        EquipmentEventAmendment.id).all()
    last={a.event_id:a for a in amendments}
    control_links={x.event_id:x.control_id for x in db.query(EquipmentControlEvent).filter_by(org_id=org_id,equipment_id=equip_id).all()}
    control_names={x.id:x.title for x in db.query(EquipmentControl).filter_by(org_id=org_id,equipment_id=equip_id).all()}
    views=[]
    for e in originals:
        a=last.get(e.id)
        values={k:getattr(a or e,k) for k in ('performed_on','outcome','reference','provider','next_due','note')}
        views.append(SimpleNamespace(id=e.id,org_id=e.org_id,equipment_id=e.equipment_id,kind=e.kind,
              created_at=e.created_at,created_by_id=e.created_by_id,
              stored_file=e.stored_file,original_filename=e.original_filename,
              control_id=control_links.get(e.id),control_title=control_names.get(control_links.get(e.id)),
              amended=bool(a),amendment=a,annulled=bool(a and a.action=='void'), **values))
    return sorted(views,key=lambda e:(e.performed_on,e.id),reverse=True)


def _retention(db, org_id, when):
    policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=org_id,category='equipamento').first()
    return (add_months(when,policy.months),policy) if policy else (None,None)


def link_event(db, org_id, event, equipment, user_id, upload=None, *, migrate_legacy=False):
    """Cria um registro real do SGQ e anexo via infraestrutura existente.

    Nao faz commit: chamador controla transacao. Retorna (rec,att,path criado).
    """
    existing=db.query(EquipmentEvidenceLink).filter_by(org_id=org_id,event_id=event.id).first()
    if existing:
        return db.query(EvidenceRecord).filter_by(id=existing.record_id,org_id=org_id).one(),None,None
    retention,policy=_retention(db,org_id,event.performed_on)
    code=f'EQ-{equipment.id}-EV-{event.id}'
    record=EvidenceRecord(org_id=org_id,code=code,category='equipamento',
       title=f'{equipment.display_code} — {LABELS.get(event.kind,event.kind)}',
       event_date=event.performed_on,created_by_id=user_id,
       retention_until=retention,
       notes=f'Gerado pelo controle metrológico | Equipamento: {equipment.display_code} | Evento #{event.id}. '
             f'Resultado: {event.outcome} | Ref.: {event.reference or "não informada"} | '
             f'Próxima data: {event.next_due or "não informada"}. Retificações no histórico do equipamento.')
    db.add(record);db.flush()
    db.add(EquipmentEvidenceLink(org_id=org_id,equipment_id=equipment.id,
        event_id=event.id,record_id=record.id))
    db.add(EvidenceEvent(org_id=org_id,record_id=record.id,user_id=user_id,
        action='created',details=f'Evento #{event.id} do equipamento {equipment.display_code}; origem preservada'))
    if policy:
        db.add(EvidenceEvent(org_id=org_id,record_id=record.id,user_id=user_id,
            action='retention_policy_applied',details=f'Politica #{policy.id}; categoria equipamento; prazo {retention}'))
    att=None;created=None
    if upload is not None and upload.filename:
        original, rel, size, digest, mime=_save_attachment(upload,org_id,record.id)
        created=safe_attachment_path(org_id,record.id,Path(rel).name)
        att=EvidenceAttachment(org_id=org_id,record_id=record.id,original_name=original,
             relative_path=rel,size_bytes=size,sha256=digest,mime_type=mime,uploaded_by_id=user_id)
    elif migrate_legacy and event.stored_file:
        origin=(ROOT/event.stored_file).resolve()
        allowed=(ROOT/str(org_id)/'equipment'/str(equipment.id)).resolve()
        if allowed not in origin.parents or not origin.is_file():
            raise HTTPException(409,f'Evidencia anterior do evento #{event.id} nao localizada')
        ext=origin.suffix.lower()
        if ext not in ('.pdf','.png','.jpg','.jpeg') or origin.stat().st_size>15*1024*1024:
            raise HTTPException(409,f'Evidencia anterior do evento #{event.id} invalida ou muito grande')
        newname=uuid4().hex+ext
        created=safe_attachment_path(org_id,record.id,newname)
        created.parent.mkdir(parents=True,exist_ok=True)
        with origin.open('rb') as inp, created.open('xb') as out:shutil.copyfileobj(inp,out)
        content=created.read_bytes()
        mime=mimetypes.guess_type(newname)[0] or 'application/octet-stream'
        att=EvidenceAttachment(org_id=org_id,record_id=record.id,
             original_name=event.original_filename or newname,relative_path=f'{org_id}/records/{record.id}/{newname}',
             size_bytes=len(content),sha256=sha256(content).hexdigest(),mime_type=mime,
             uploaded_by_id=user_id)
    if att:
        db.add(att)
        db.add(EvidenceEvent(org_id=org_id,record_id=record.id,user_id=user_id,
            action='attachment_created',details=f'Evidencia vinculada ao evento #{event.id}; SHA-256: {att.sha256}'))
    db.flush()
    return record,att,created


def sync_att(db,org,rec,att,user_id):
    """A falha do Drive nao desfaz o registro local e fica pendente para retentativa."""
    if not (att and drive_ready(org)):
        return False
    try:
        sync_one(db,org,rec,att,user_id)
        return True
    except Exception:
        db.rollback()
        return False
