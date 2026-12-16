"""F2.1: cadastro e guarda de evidências com escopo estrito por laboratório.

Decisões: arquivos somente em storage privado; ausência de DELETE; prazo de retenção
explícito no cadastro; sem migração/modificação de linhas documentais existentes.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
import mimetypes
import json
import re
import uuid

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, HTMLResponse, Response
from sqlalchemy import or_, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import get_db
from .models import (
    User, Group, Document, EvidenceRecord, EvidenceAttachment, EvidenceEvent, EvidencePermission,
    EvidenceRetentionPolicy, EvidenceRetentionPolicyEvent, EvidenceDispositionReview, EvidenceDriveCopy, EvidenceAttachmentReplacement, user_groups,
)
from .storage import ROOT as STORAGE_ROOT, safe_name
from .services import add_months
from .records_drive import drive_ready, sync_one, retrieve_remote_verified, drive_failure_code, public_drive_failure

CATEGORIES = {"treinamento":"Treinamento", "competencia":"Competência",
              "equipamento":"Equipamento", "tecnico":"Registro técnico",
              "qualidade":"Gestão da qualidade", "outro":"Outro"}
ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".txt", ".csv", ".xlsx", ".docx"}
MAX_BYTES = 15 * 1024 * 1024


def retention_overview(db: Session, org_id: int, today: date | None = None) -> dict:
    """Alertas por laboratorio, sem transformar prazo atingido em descarte automatico.

    Avaliacao aprovada significa revisada (o registro ainda sera guardado);
    propostas em aberto entram apenas na fila de decisao.
    """
    today = today or date.today()
    pending_ids = db.query(EvidenceDispositionReview.record_id).filter(
        EvidenceDispositionReview.org_id == org_id,
        EvidenceDispositionReview.status == 'pending')
    evaluated_ids = db.query(EvidenceDispositionReview.record_id).filter(
        EvidenceDispositionReview.org_id == org_id,
        EvidenceDispositionReview.status == 'approved')
    base = db.query(EvidenceRecord).filter(EvidenceRecord.org_id == org_id)
    return {
        'needs_review': base.filter(
            EvidenceRecord.retention_until.isnot(None),
            EvidenceRecord.retention_until <= today,
            ~EvidenceRecord.id.in_(pending_ids), ~EvidenceRecord.id.in_(evaluated_ids)
        ).count(),
        'awaiting_decision': db.query(EvidenceDispositionReview).filter(
            EvidenceDispositionReview.org_id == org_id,
            EvidenceDispositionReview.status == 'pending').count(),
        'upcoming': base.filter(EvidenceRecord.retention_until > today,
            EvidenceRecord.retention_until <= today + timedelta(days=30)).count()
    }


def validate_org_document(db: Session, org_id: int, document_id: int | None):
    if document_id is None:
        return None
    doc = db.query(Document).filter(Document.id == document_id, Document.org_id == org_id).first()
    if not doc:
        raise HTTPException(400, "Documento de origem inválido para este laboratório")
    return doc


def _record(db: Session, org_id: int, record_id: int):
    row = db.query(EvidenceRecord).filter(EvidenceRecord.id == record_id, EvidenceRecord.org_id == org_id).first()
    if not row:
        raise HTTPException(404, "Registro não encontrado")
    return row


def safe_attachment_path(org_id: int, record_id: int, stored_name: str) -> Path:
    """O nome interno é gerado pelo servidor; jamais utilizar o nome do cliente como caminho."""
    root = STORAGE_ROOT.resolve()
    target = (root / str(org_id) / 'records' / str(record_id) / stored_name).resolve()
    if not target.is_relative_to(root):
        raise HTTPException(400, "Caminho inválido")
    return target


def _save_attachment(upload: UploadFile, org_id: int, rec_id: int) -> tuple[str,str,int,str,str]:
    original = safe_name(Path(upload.filename or '').name)
    extension = Path(original).suffix.lower()
    if not original or original.startswith('.') or extension not in ALLOWED_EXT:
        raise HTTPException(400, "Formato não permitido. Use PDF, imagem, texto, DOCX ou XLSX.")
    server_name = uuid.uuid4().hex + extension
    target = safe_attachment_path(org_id, rec_id, server_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name('.upload-' + uuid.uuid4().hex + '.part')
    size = 0
    digest = sha256()
    try:
        with temp.open('xb') as out:
            while chunk := upload.file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(413, "Arquivo maior que o limite de 15 MB")
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise HTTPException(400, "Arquivo vazio")
        # Checagem rápida de formatos que podem conter conteúdo ativo/estrutura falsa.
        with temp.open('rb') as inp:
            magic = inp.read(8)
        if extension == '.pdf' and not magic.startswith(b'%PDF-'):
            raise HTTPException(400, "O conteúdo não corresponde a um PDF")
        if extension == '.png' and not magic.startswith(b'\x89PNG\r\n\x1a\n'):
            raise HTTPException(400, "O conteúdo não corresponde a um PNG")
        if extension in ('.jpg','.jpeg') and not magic.startswith(b'\xff\xd8\xff'):
            raise HTTPException(400, "O conteúdo não corresponde a uma imagem JPEG")
        if extension in ('.docx','.xlsx'):
            from zipfile import ZipFile, BadZipFile
            try:
                with ZipFile(temp) as z:
                    entries = z.infolist()
                    if (not z.namelist() or '[Content_Types].xml' not in z.namelist()
                            or len(entries) > 3000 or sum(e.file_size for e in entries) > 100 * 1024 * 1024):
                        raise HTTPException(400, "Arquivo Office inválido")
            except BadZipFile as ex:
                raise HTTPException(400, "Arquivo Office inválido") from ex
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    rel = f'{org_id}/records/{rec_id}/{server_name}'
    return original,rel,size,digest.hexdigest(),(mimetypes.guess_type(original)[0] or 'application/octet-stream')


# Rotulos de auditoria amigaveis, mantendo o identificador tecnico no banco.
EVENT_LABELS = {
    'created':'Registro cadastrado',
    'equipment_event_amended':'Evento metrológico retificado ou anulado',
    'retention_policy_applied':'Política de retenção aplicada',
    'attachment_created':'Evidência inicial anexada',
    'retention_extended':'Prazo de guarda atualizado',
    'metadata_corrected':'Informações corrigidas',
    'attachment_supplemented':'Evidência complementar anexada',
    'attachment_replaced':'Versão de anexo substituída',
    'drive_copy_verified':'Arquivo sincronizado e conferido no Google Drive',
    'access_granted':'Acesso concedido',
    'access_revoked':'Acesso revogado',
    'disposition_requested':'Análise de destinação solicitada',
    'disposition_review_approved':'Análise de destinação aprovada (sem descarte)',
    'disposition_review_rejected':'Análise devolvida para revisão',
}


def _event_presentation(event):
    """Trata correcoes anteriores sem depender de migracao ou mudar trilha original."""
    before = after = None
    reason = None
    if event.action == 'metadata_corrected':
        try:
            obj = json.loads(event.details or '')
            if isinstance(obj, dict) and isinstance(obj.get('antes'), dict) and isinstance(obj.get('depois'), dict):
                before, after = obj['antes'], obj['depois']
                reason = obj.get('motivo', '')
        except (ValueError, TypeError):
            # Alguns eventos legados podem ter detalhes em texto puro.
            pass
    if event.action == 'attachment_replaced':
        try:
            data = json.loads(event.details or '')
            if isinstance(data, dict):
                description = ('Arquivo anterior: ' + str(data.get('anterior', '')) +
                               ' (ID ' + str(data.get('anterior_id','')) + ')'+
                               ' | Versão atual: ' + str(data.get('atual', '')) +
                               ' (ID ' + str(data.get('atual_id','')) + ')'+
                               ' | Motivo: ' + str(data.get('motivo','')))
                return {'event':event,'label':EVENT_LABELS[event.action],
                        'before':None,'after':None,'reason':data.get('motivo',''),
                        'details':description}
        except (ValueError,TypeError):
            pass
    description = event.details or ''
    if event.action in ('access_granted', 'access_revoked'):
        description = re.sub(r'^user:(\d+)', r'Usuário ID \1', description)
        description = re.sub(r'^group:(\d+)', r'Grupo ID \1', description)
    return {'event':event, 'label':EVENT_LABELS.get(event.action, 'Evento registrado'),
            'before':before, 'after':after, 'reason':reason,
            'details':description}


def register_records_routes(app, require_user, ctx, render, user_has_module, log):
    def permission(db: Session, user: User, *, manage=False):
        if not user_has_module(db, user, 'records', manage=manage):
            raise HTTPException(403, 'Sem acesso ao modulo Gestao de registros')
        if manage and user.role not in ('master', 'manager'):
            raise HTTPException(403, 'Gestao de registros restrita a Master ou Gestor')

    def _assigned_record_ids(db: Session, user: User):
        """Subconsulta limitada ao usuario ativo e grupos reais do mesmo laboratorio.

        A permissao no modulo e uma condicao independente validada por permission().
        Uma atribuicao para outro laboratorio nunca concede leitura.
        """
        group_ids = db.query(user_groups.c.group_id).join(
            Group, Group.id == user_groups.c.group_id
        ).filter(user_groups.c.user_id == user.id, Group.org_id == user.org_id)
        return db.query(EvidencePermission.record_id).filter(
            EvidencePermission.org_id == user.org_id,
            EvidencePermission.granted.is_(True),
            or_(EvidencePermission.user_id == user.id,
                EvidencePermission.group_id.in_(group_ids))
        )

    def _equipment_visible(db: Session,user: User, rec: EvidenceRecord) -> bool:
        if not user_has_module(db,user,'equipment') or rec.org_id != user.org_id:
            return False
        from .equipment_models import EquipmentEvidenceLink, LaboratoryEquipment
        return db.query(EquipmentEvidenceLink.id).join(LaboratoryEquipment,
            LaboratoryEquipment.id==EquipmentEvidenceLink.equipment_id).filter(
            EquipmentEvidenceLink.org_id==user.org_id,
            LaboratoryEquipment.org_id==user.org_id,
            EquipmentEvidenceLink.record_id==rec.id).first() is not None

    def _can_read(db: Session, user: User, rec: EvidenceRecord) -> bool:
        if rec.org_id != user.org_id:
            return False
        if user.role in ('master','manager','auditor'):
            return True  # mantem o comportamento administrativo da F2.1
        if _equipment_visible(db,user,rec):return True
        return db.query(EvidencePermission.id).filter(
            EvidencePermission.org_id == user.org_id,
            EvidencePermission.record_id == rec.id,
            EvidencePermission.granted.is_(True),
            or_(EvidencePermission.user_id == user.id,
                EvidencePermission.group_id.in_(
                    db.query(user_groups.c.group_id).join(Group, Group.id == user_groups.c.group_id)
                    .filter(user_groups.c.user_id == user.id, Group.org_id == user.org_id)
                ))
        ).first() is not None

    def _authorized_record(db: Session, user: User, record_id: int) -> EvidenceRecord:
        rec = _record(db, user.org_id, record_id)
        if not _can_read(db, user, rec):
            raise HTTPException(404, 'Registro nao encontrado')
        return rec

    @app.get('/records', response_class=HTMLResponse)
    def records_list(request: Request, q: str = '', retention_filter: str = '', view: str = '', category: str = '', db: Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user)
        q = q.strip()[:100]
        if category and category not in CATEGORIES:
            raise HTTPException(400, 'Categoria de registro invalida')
        query = db.query(EvidenceRecord).filter(EvidenceRecord.org_id == user.org_id)
        if user.role == 'user':
            if user_has_module(db,user,'equipment'):
                from .equipment_models import EquipmentEvidenceLink, LaboratoryEquipment
                visible_equipment=db.query(EquipmentEvidenceLink.record_id).join(
                    LaboratoryEquipment,LaboratoryEquipment.id==EquipmentEvidenceLink.equipment_id).filter(
                    EquipmentEvidenceLink.org_id==user.org_id,LaboratoryEquipment.org_id==user.org_id)
                query=query.filter(or_(EvidenceRecord.id.in_(_assigned_record_ids(db,user)),
                                       EvidenceRecord.id.in_(visible_equipment)))
            else:
                query=query.filter(EvidenceRecord.id.in_(_assigned_record_ids(db,user)))
        now=date.today()
        pending_ids=db.query(EvidenceDispositionReview.record_id).filter(
            EvidenceDispositionReview.org_id==user.org_id, EvidenceDispositionReview.status=='pending')
        reviewed_ids=db.query(EvidenceDispositionReview.record_id).filter(
            EvidenceDispositionReview.org_id==user.org_id, EvidenceDispositionReview.status=='approved')
        if retention_filter=='needs_review':
            query=query.filter(EvidenceRecord.retention_until.isnot(None),
                EvidenceRecord.retention_until<=now, ~EvidenceRecord.id.in_(pending_ids),
                ~EvidenceRecord.id.in_(reviewed_ids))
        elif retention_filter=='awaiting_decision':
            query=query.filter(EvidenceRecord.id.in_(pending_ids))
        elif retention_filter=='expired':
            query=query.filter(EvidenceRecord.retention_until.isnot(None),EvidenceRecord.retention_until<=now)
        elif retention_filter=='upcoming':
            query=query.filter(EvidenceRecord.retention_until>now,
                               EvidenceRecord.retention_until<=now+timedelta(days=30))
        elif retention_filter=='undefined':
            query=query.filter(EvidenceRecord.retention_until.is_(None))
        elif retention_filter:
            raise HTTPException(400,'Filtro de retencao invalido')
        if q:
            query = query.filter(or_(EvidenceRecord.code.ilike(f'%{q}%'), EvidenceRecord.title.ilike(f'%{q}%')))
        if category:
            query = query.filter(EvidenceRecord.category == category)
        rows = query.order_by(EvidenceRecord.created_at.desc()).limit(200).all()
        can_manage=(user.role in ('master','manager') and user_has_module(db,user,'records',manage=True))
        # A navegação muda apenas a apresentação. Os filtros/permissões permanecem no servidor.
        if view not in ('inicio','consultar','pendencias','administrar'):
            view='inicio'
        if view=='inicio' and retention_filter:
            view='pendencias' if can_manage else 'consultar'
        elif view=='inicio' and q:
            view='consultar'
        elif view=='inicio' and (request.query_params.get('drive_error') or request.query_params.get('drive_copied')):
            view='administrar' if can_manage else 'consultar'
        if not can_manage and view in ('pendencias','administrar'):
            view='consultar'
        status_by_id={}
        if can_manage and rows:
            ids=[r.id for r in rows]
            reviews=db.query(EvidenceDispositionReview).filter(
                EvidenceDispositionReview.org_id==user.org_id,
                EvidenceDispositionReview.record_id.in_(ids),
                EvidenceDispositionReview.status.in_(['pending','approved'])).all()
            review_states={r.record_id:r.status for r in reviews}
            for r in rows:
                if review_states.get(r.id)=='pending':status_by_id[r.id]='Aguardando decisão'
                elif review_states.get(r.id)=='approved':status_by_id[r.id]='Analisado; arquivo preservado'
                elif r.retention_until is None:status_by_id[r.id]='Prazo não definido'
                elif r.retention_until<=now:status_by_id[r.id]='Revisar prazo'
                elif r.retention_until<=now+timedelta(days=30):status_by_id[r.id]='Vence em até 30 dias'
                else:status_by_id[r.id]='Em guarda'
        org=user.organization
        drive_enabled=drive_ready(org)
        unsynced_total=0
        if can_manage and drive_enabled:
            unsynced_total=(db.query(EvidenceAttachment).outerjoin(EvidenceDriveCopy,
                EvidenceDriveCopy.attachment_id==EvidenceAttachment.id).filter(
                EvidenceAttachment.org_id==user.org_id,EvidenceDriveCopy.id.is_(None)).count())
        category_counts={}
        if can_manage and view=='inicio':
            category_counts=dict(db.query(EvidenceRecord.category,func.count(EvidenceRecord.id)).filter_by(org_id=user.org_id).group_by(EvidenceRecord.category).all())
        return render('records_list.html',ctx(request,db,category_counts=category_counts,records=rows,q=q,category=category,categories=CATEGORIES,
                            can_manage=can_manage,retention_overview=(retention_overview(db,user.org_id,now) if can_manage else None),
                            retention_filter=retention_filter,view=view,today=now,status_by_id=status_by_id,
                            drive_enabled=drive_enabled,unsynced_total=unsynced_total,
                            drive_error_message=public_drive_failure(request.query_params.get('drive_issue'))))

    # F2.5: migracao controlada de anexos existentes, em lotes pequenos.
    @app.post('/records/drive/sync-pending')
    def records_drive_sync_pending(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        org=user.organization
        if not drive_ready(org):
            raise HTTPException(409,'Google Drive compartilhado nao esta conectado para este laboratorio')
        # Um lote limitado evita resposta muito lenta e dispensa tres cliques para tres anexos.
        # Retentativas seguras continuam possiveis: sync_one procura copia remota identica.
        pending=(db.query(EvidenceAttachment).outerjoin(EvidenceDriveCopy,
            (EvidenceDriveCopy.attachment_id==EvidenceAttachment.id) &
            (EvidenceDriveCopy.org_id==user.org_id)).filter(
            EvidenceAttachment.org_id==user.org_id,EvidenceDriveCopy.id.is_(None))
            .order_by(EvidenceAttachment.id).limit(5).all())
        copied=0; failed=0; first_error=None
        for att in pending:
            try:
                record=_record(db,user.org_id,att.record_id)
                sync_one(db,org,record,att,user.id)
                copied+=1
            except Exception as exc:
                db.rollback()
                import logging
                code=drive_failure_code(exc)
                failed+=1
                if first_error is None:
                    first_error=code
                logging.getLogger('sgqia.records.drive').warning(
                    'Drive sync_failed code=%s org=%s record=%s attachment=%s exception=%s',
                    code, org.id, att.record_id, att.id, type(exc).__name__)
                # Credenciais/permissão invalidas afetam os demais arquivos.
                if code in ('authorization', 'encryption', 'configuration', 'permission'):
                    break
        from urllib.parse import urlencode
        params={'view':'administrar', 'drive_copied':copied, 'drive_failed':failed}
        if first_error:
            params.update(drive_error=1,drive_issue=first_error)
        return RedirectResponse('/records?'+urlencode(params),status_code=303)

    @app.post('/records/{record_id}/drive/sync')
    def records_drive_sync_one(record_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        record=_record(db,user.org_id,record_id)
        org=user.organization
        if not drive_ready(org):
            raise HTTPException(409,'Google Drive compartilhado nao esta conectado para este laboratorio')
        pending=(db.query(EvidenceAttachment).outerjoin(EvidenceDriveCopy,
            EvidenceDriveCopy.attachment_id==EvidenceAttachment.id).filter(
            EvidenceAttachment.org_id==user.org_id,EvidenceAttachment.record_id==record.id,
            EvidenceDriveCopy.id.is_(None)).order_by(EvidenceAttachment.id).limit(2).all())
        copied=0
        for att in pending:
            try:
                sync_one(db,org,record,att,user.id)
                copied+=1
            except Exception as exc:
                db.rollback()
                import logging
                code=drive_failure_code(exc)
                logging.getLogger('sgqia.records.drive').warning('Drive sync_failed code=%s org=%s record=%s attachment=%s exception=%s',code,org.id,record.id,att.id,type(exc).__name__)
                return RedirectResponse(f'/records/{record.id}?drive_error=1&drive_issue={code}#evidence',status_code=303)
        return RedirectResponse(f'/records/{record.id}?drive_copied={copied}#evidence',status_code=303)

    @app.get('/records/retention-policies', response_class=HTMLResponse)
    def retention_policies(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rows=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id).all()
        by_category={p.category:p for p in rows}
        changes=db.query(EvidenceRetentionPolicyEvent).filter_by(org_id=user.org_id).order_by(
            EvidenceRetentionPolicyEvent.id.desc()).limit(50).all()
        editor_ids={event.user_id for event in changes if event.user_id is not None}
        editor_names=dict(db.query(User.id, User.name).filter(
            User.org_id == user.org_id, User.id.in_(editor_ids)).all()) if editor_ids else {}
        return render('records_retention_policies.html',ctx(request,db,policies=by_category,
                            changes=changes,categories=CATEGORIES,policy_categories={p.id:p.category for p in rows},
                            editor_names=editor_names, can_edit=(user.role=='master')))

    @app.post('/records/retention-policies')
    def retention_policy_save(request:Request, category:str=Form(...),months:int=Form(...),
            legal_basis:str=Form(...),justification:str=Form(...),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        if user.role!='master':raise HTTPException(403,'Somente Master define politicas de retencao')
        basis=legal_basis.strip();reason=justification.strip()
        if category not in CATEGORIES or not 1<=months<=600 or not 8<=len(basis)<=2000 or not 8<=len(reason)<=1000:
            raise HTTPException(400,'Categoria, prazo, fundamento ou justificativa invalida')
        row=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category=category).first()
        if row and row.months==months and row.legal_basis==basis:
            raise HTTPException(409,'Politica sem alteracoes')
        old_months,old_basis=(row.months,row.legal_basis) if row else (None,None)
        if not row:
            row=EvidenceRetentionPolicy(org_id=user.org_id,category=category,months=months,
                                        legal_basis=basis,updated_by_id=user.id)
            db.add(row);db.flush()
        else:
            row.months=months;row.legal_basis=basis;row.updated_by_id=user.id;row.updated_at=datetime.utcnow()
        db.add(EvidenceRetentionPolicyEvent(org_id=user.org_id,policy_id=row.id,user_id=user.id,
            old_months=old_months,new_months=months,old_basis=old_basis,new_basis=basis,justification=reason))
        log(db,user.org_id,user.id,'Politica de retencao configurada','evidence_retention_policy',row.id,
            f'{category}: {old_months} -> {months} meses; {reason[:180]}')
        db.commit()
        return RedirectResponse('/records/retention-policies',status_code=303)

    @app.get('/records/new', response_class=HTMLResponse)
    def records_new(request: Request, db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        docs=(db.query(Document).filter(Document.org_id==user.org_id,Document.status=='active').order_by(Document.code).limit(500).all()
              if user_has_module(db,user,'documents') else [])
        policies=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id).all()
        return render('records_new.html',ctx(request,db,docs=docs,categories=CATEGORIES,
                      retention_policies={p.category:p for p in policies}))

    @app.post('/records')
    def records_create(request: Request, code:str=Form(...),title:str=Form(...),category:str=Form(...),
                      event_date:str=Form(...),retention_until:str=Form(''),origin_document_id:str=Form(''),
                      notes:str=Form(''),attachment:UploadFile|None=File(None),
                      db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        code=code.strip(); title=title.strip(); notes=notes.strip()
        if code.upper().startswith('EXC-TRE-') or not (1<=len(code)<=100 and re.fullmatch(r'[A-Za-z0-9_.\-/]+',code)):
            raise HTTPException(400,'Código inválido (sem espaços)')
        if not 1<=len(title)<=300 or category not in CATEGORIES or len(notes)>3000:
            raise HTTPException(400,'Título, categoria ou observação inválida')
        try:
            event_day=date.fromisoformat(event_date)
            retention=date.fromisoformat(retention_until) if retention_until.strip() else None
        except ValueError as ex:
            raise HTTPException(400,'Data inválida') from ex
        if retention is not None and retention<event_day:
            raise HTTPException(400,'Retenção não pode terminar antes do evento')
        policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category=category).first()
        minimum=None
        if policy:
            try:
                minimum=add_months(event_day,policy.months)
            except (ValueError,OverflowError) as ex:
                raise HTTPException(400,'Data do evento nao permite calcular retencao') from ex
            if retention is None:
                retention=minimum
            elif retention<minimum:
                raise HTTPException(400,f'Retencao menor que a politica vigente: minimo {minimum.isoformat()}')
        try:
            doc_id=int(origin_document_id) if origin_document_id.strip() else None
        except ValueError as ex:
            raise HTTPException(400,'Documento de origem inválido') from ex
        if doc_id is not None and not user_has_module(db,user,'documents'):
            raise HTTPException(403,'Sem permissão para vincular documentos')
        origin=validate_org_document(db,user.org_id,doc_id)
        prior=db.query(EvidenceRecord).filter_by(org_id=user.org_id,code=code).first()
        if prior:
            raise HTTPException(409,'Já existe registro com este código no laboratório')
        r=EvidenceRecord(org_id=user.org_id,code=code,title=title,category=category,
                         event_date=event_day,created_by_id=user.id,origin_document_id=(origin.id if origin else None),
                         origin_revision_id=(origin.current_revision_id if origin else None),
                         retention_until=retention,notes=notes)
        files=[]
        try:
            db.add(r);db.flush()
            db.add(EvidenceEvent(org_id=user.org_id,record_id=r.id,user_id=user.id,
                                 action='created',details='Registro cadastrado; sem substituição de dados originais'))
            if policy:
                db.add(EvidenceEvent(org_id=user.org_id,record_id=r.id,user_id=user.id,
                    action='retention_policy_applied',details=f'Politica #{policy.id}; {policy.months} meses; minimo={minimum}; guarda={retention}; fundamento={policy.legal_basis[:300]}'))
            if attachment is not None and attachment.filename:
                name, rel, size, hash_value, mime = _save_attachment(attachment,user.org_id,r.id)
                files.append(safe_attachment_path(user.org_id,r.id,Path(rel).name))
                db.add(EvidenceAttachment(org_id=user.org_id,record_id=r.id,original_name=name,
                                          relative_path=rel,size_bytes=size,sha256=hash_value,mime_type=mime,
                                          uploaded_by_id=user.id))
                db.add(EvidenceEvent(org_id=user.org_id,record_id=r.id,user_id=user.id,
                                     action='attachment_created',details=f'{name} / sha256={hash_value}'))
            log(db,user.org_id,user.id,'Registro criado','evidence_record',r.id,f'{code} / {category}')
            db.commit()
        except IntegrityError as ex:
            db.rollback()
            for f in files:f.unlink(missing_ok=True)
            raise HTTPException(409,'Código já existente neste laboratório') from ex
        except Exception:
            db.rollback()
            for f in files:f.unlink(missing_ok=True)
            raise
        # Primeiro garante cadastro e arquivo local; somente depois tenta Drive.
        if drive_ready(user.organization) and attachment is not None and attachment.filename:
            evidence=db.query(EvidenceAttachment).filter_by(org_id=user.org_id,record_id=r.id).order_by(
                EvidenceAttachment.id.desc()).first()
            if evidence:
                try:
                    sync_one(db,user.organization,r,evidence,user.id)
                except Exception as exc:
                    db.rollback()
                    import logging
                    code=drive_failure_code(exc)
                    logging.getLogger('sgqia.records.drive').warning('Drive upload_failed code=%s org=%s record=%s exception=%s', code, user.org_id, r.id, type(exc).__name__)
                    return RedirectResponse(f'/records/{r.id}?drive_error=1&drive_issue={code}#evidence',status_code=303)
        return RedirectResponse(f'/records/{r.id}',status_code=303)

    # F2.4: corrigir metadados sem apagar o valor anterior. Campos de identidade,
    # data do evento, origem e prazo permanecem sob os controles existentes.
    @app.post('/records/{record_id}/correct')
    def records_correct_metadata(record_id:int, request:Request, title:str=Form(...),
            notes:str=Form(''), justification:str=Form(...),
            db:Session=Depends(get_db), user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rec=_record(db,user.org_id,record_id)
        if rec.category=='equipamento':
            from .equipment_models import EquipmentEvidenceLink
            if db.query(EquipmentEvidenceLink.id).filter_by(org_id=user.org_id,record_id=rec.id).first():
                raise HTTPException(409,'Para corrigir os dados técnicos, utilize a ficha do equipamento. A gestão de registros mantém as evidências, retenção e histórico.')
        new_title=title.strip()
        new_notes=notes.strip()
        reason=justification.strip()
        if not 1<=len(new_title)<=300 or len(new_notes)>3000:
            raise HTTPException(400,'Titulo ou observacoes invalidos')
        if not 8<=len(reason)<=1200:
            raise HTTPException(400,'Informe uma justificativa de 8 a 1200 caracteres')
        if new_title==rec.title and new_notes==(rec.notes or ''):
            raise HTTPException(409,'Nenhum dado foi alterado')
        # Guardar INTEGRALMENTE os valores anteriores e novos antes de atualizar;
        # o evento permanece visivel mesmo apos novas retificacoes.
        detail=json.dumps({
            'motivo':reason,
            'antes':{'titulo':rec.title,'observacoes':rec.notes or ''},
            'depois':{'titulo':new_title,'observacoes':new_notes}
        },ensure_ascii=False,indent=2)
        rec.title=new_title
        rec.notes=new_notes
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='metadata_corrected',details=detail))
        log(db,user.org_id,user.id,'Metadados de registro retificados',
            'evidence_record',rec.id,f'{rec.code}; motivo: {reason[:150]}')
        db.commit()
        return RedirectResponse(f'/records/{rec.id}#history',status_code=303)

    # F2.4: complementar anexos sem substituir ou apagar evidencias ja recebidas.
    @app.post('/records/{record_id}/supplement')
    def records_supplement(record_id:int,request:Request,
            justification:str=Form(...), attachment:UploadFile=File(...),
            db:Session=Depends(get_db), user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rec=_record(db,user.org_id,record_id)
        reason=justification.strip()
        if not 8<=len(reason)<=1200:
            raise HTTPException(400,'Informe uma justificativa de 8 a 1200 caracteres')
        if not attachment.filename:
            raise HTTPException(400,'Selecione um arquivo de evidencia')
        target=None
        try:
            name,rel,size,digest,mime=_save_attachment(attachment,user.org_id,rec.id)
            target=safe_attachment_path(user.org_id,rec.id,Path(rel).name)
            row=EvidenceAttachment(org_id=user.org_id,record_id=rec.id,
                     original_name=name,relative_path=rel,size_bytes=size,
                     sha256=digest,mime_type=mime,uploaded_by_id=user.id)
            db.add(row)
            db.flush()
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='attachment_supplemented',
                details=f'Anexo #{row.id}: {name} | SHA-256: {digest} | Motivo: {reason}'))
            log(db,user.org_id,user.id,'Complemento de evidencia anexado',
                'evidence_record',rec.id,f'{rec.code}; anexo #{row.id}: {name}')
            db.commit()
        except Exception:
            db.rollback()
            if target is not None:
                target.unlink(missing_ok=True)
            raise
        if drive_ready(user.organization):
            evidence=db.query(EvidenceAttachment).filter_by(org_id=user.org_id,record_id=rec.id).order_by(
                EvidenceAttachment.id.desc()).first()
            if evidence:
                try:
                    sync_one(db,user.organization,rec,evidence,user.id)
                except Exception as exc:
                    db.rollback()
                    import logging
                    code=drive_failure_code(exc)
                    logging.getLogger('sgqia.records.drive').warning('Drive upload_failed code=%s org=%s record=%s exception=%s', code, user.org_id, rec.id, type(exc).__name__)
                    return RedirectResponse(f'/records/{rec.id}?drive_error=1&drive_issue={code}#evidence',status_code=303)
        return RedirectResponse(f'/records/{rec.id}#evidence',status_code=303)

    # F2.6: substituir versao ativa. Mantem evidencia anterior, hashes e referencias Drive.
    @app.post('/records/{record_id}/files/{file_id}/replace')
    def records_replace_attachment(record_id:int,file_id:int,request:Request,
            justification:str=Form(...), attachment:UploadFile=File(...),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rec=_record(db,user.org_id,record_id)
        previous=db.query(EvidenceAttachment).filter_by(
            id=file_id,org_id=user.org_id,record_id=rec.id).first()
        if not previous:
            raise HTTPException(404,'Anexo nao encontrado neste laboratorio')
        if db.query(EvidenceAttachmentReplacement.id).filter_by(
                org_id=user.org_id,record_id=rec.id,previous_attachment_id=previous.id).first():
            raise HTTPException(409,'Esta versao ja foi substituida. Escolha o arquivo atual.')
        reason=justification.strip()
        if not 8<=len(reason)<=1200:
            raise HTTPException(400,'Informe justificativa de 8 a 1200 caracteres')
        if not attachment.filename:
            raise HTTPException(400,'Selecione o arquivo atualizado')
        new_path=None
        try:
            name,rel,size,digest,mime=_save_attachment(attachment,user.org_id,rec.id)
            new_path=safe_attachment_path(user.org_id,rec.id,Path(rel).name)
            if digest==previous.sha256:
                raise HTTPException(409,'O arquivo e identico ao anterior; nenhuma substituicao necessaria')
            # Protecao concorrente adicional: UNIQUE(previous_attachment_id) no SQLite.
            row=EvidenceAttachment(org_id=user.org_id,record_id=rec.id,
                  original_name=name,relative_path=rel,size_bytes=size,sha256=digest,
                  mime_type=mime,uploaded_by_id=user.id)
            db.add(row)
            db.flush()
            db.add(EvidenceAttachmentReplacement(org_id=user.org_id,record_id=rec.id,
                previous_attachment_id=previous.id,replacement_attachment_id=row.id,
                changed_by_id=user.id,justification=reason))
            info=json.dumps({'anterior_id':previous.id,'anterior':previous.original_name,
                'anterior_sha256':previous.sha256,'atual_id':row.id,'atual':name,
                'atual_sha256':digest,'motivo':reason},ensure_ascii=False)
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='attachment_replaced',details=info))
            log(db,user.org_id,user.id,'Substituicao controlada de anexo',
                'evidence_record',rec.id,f'{rec.code}: anexo #{previous.id} -> #{row.id}; {reason[:150]}')
            db.commit()
        except Exception:
            db.rollback()
            if new_path is not None: new_path.unlink(missing_ok=True)
            raise
        if drive_ready(user.organization):
            try:
                sync_one(db,user.organization,rec,row,user.id)
            except Exception as exc:
                db.rollback()
                import logging
                code=drive_failure_code(exc)
                logging.getLogger('sgqia.records.drive').warning('Drive replace_failed code=%s org=%s record=%s exception=%s', code, user.org_id, rec.id, type(exc).__name__)
                return RedirectResponse(f'/records/{rec.id}?drive_error=1&drive_issue={code}#evidence',status_code=303)
        return RedirectResponse(f'/records/{rec.id}?replaced=1#evidence',status_code=303)

    @app.get('/records/{record_id}',response_class=HTMLResponse)
    def records_detail(record_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user)
        rec=_authorized_record(db,user,record_id)
        can_manage=(user.role in ('master','manager') and user_has_module(db,user,'records',manage=True))
        files=db.query(EvidenceAttachment).filter_by(record_id=rec.id,org_id=user.org_id).order_by(EvidenceAttachment.id).all()
        replacements=db.query(EvidenceAttachmentReplacement).filter_by(
            org_id=user.org_id,record_id=rec.id).all()
        superseded_ids={r.previous_attachment_id for r in replacements}
        successor_ids={r.replacement_attachment_id for r in replacements}
        # Usuarios comuns veem so arquivos atuais; administradores veem historico.
        visible_files=files if user.role in ('master','manager','auditor') else [
            f for f in files if f.id not in superseded_ids]
        visible_files=sorted(visible_files,key=lambda f:(f.id in superseded_ids,f.id))
        events=db.query(EvidenceEvent).filter_by(record_id=rec.id,org_id=user.org_id).order_by(EvidenceEvent.id).all()
        doc=(db.query(Document).filter_by(id=rec.origin_document_id,org_id=user.org_id).first()
             if rec.origin_document_id and user_has_module(db,user,'documents') else None)
        reviews=db.query(EvidenceDispositionReview).filter_by(org_id=user.org_id,record_id=rec.id).order_by(
            EvidenceDispositionReview.id.desc()).all() if can_manage else []
        pending=next((r for r in reviews if r.status=='pending'),None)
        approved=next((r for r in reviews if r.status=='approved'),None)
        grants = db.query(EvidencePermission).filter_by(org_id=user.org_id,record_id=rec.id,granted=True).all() if can_manage else []
        people = (db.query(User).filter(User.org_id == user.org_id,User.active.is_(True),
                  User.deleted_at.is_(None)).order_by(User.name).all() if can_manage else [])
        groups = (db.query(Group).filter_by(org_id=user.org_id).order_by(Group.name).all() if can_manage else [])
        user_names = {u.id:u.name for u in people}
        # Nomes dos autores de eventos, inclusive usuarios atualmente inativos.
        audit_ids={e.user_id for e in events} | {rec.created_by_id}
        if audit_ids:
            audit_users=db.query(User).filter(User.org_id==user.org_id,User.id.in_(audit_ids)).all()
            user_names.update({u.id:u.name for u in audit_users})
        group_names = {g.id:g.name for g in groups}
        history=[_event_presentation(ev) for ev in reversed(events)]
        corrections=sum(ev.action=='metadata_corrected' for ev in events)
        supplemental_ids=set()
        for ev in events:
            if ev.action=='attachment_supplemented':
                match=re.search(r'Anexo #(\d+):',ev.details or '')
                if match:supplemental_ids.add(int(match.group(1)))
        file_kinds={f.id:('Complemento' if f.id in supplemental_ids else
                           'Evidência inicial' if f.id==files[0].id else 'Evidência anexada') for f in files}
        links=db.query(EvidenceDriveCopy).filter(EvidenceDriveCopy.org_id==user.org_id,
            EvidenceDriveCopy.attachment_id.in_([f.id for f in files])).all() if files else []
        synced_ids={a.attachment_id for a in links if a.drive_id==user.organization.cloud_drive_id}
        has_unsynced=any(f.id not in synced_ids for f in files)
        unsynced_count=sum(f.id not in synced_ids for f in files)
        previewable={f.id for f in files if Path(f.original_name).suffix.lower() in ('.pdf','.png','.jpg','.jpeg')}
        equipment_origin=None
        if rec.category=='equipamento' and user_has_module(db,user,'equipment'):
            from .equipment_models import EquipmentEvidenceLink
            equipment_origin=db.query(EquipmentEvidenceLink).filter_by(org_id=user.org_id,record_id=rec.id).first()
        return render('records_detail.html',ctx(request,db,record=rec,files=visible_files,events=events,
                        doc=doc,categories=CATEGORIES,can_manage=can_manage,
                        grants=grants,people=people,groups=groups,user_names=user_names,group_names=group_names,
                        history=history,correction_count=corrections,file_kinds=file_kinds,previewable=previewable,
                        superseded_ids=superseded_ids,successor_ids=successor_ids,
                        reviews=reviews,pending_review=pending,approved_review=approved,today=date.today(),
                        drive_enabled=drive_ready(user.organization),synced_ids=synced_ids,
                        has_unsynced=has_unsynced,unsynced_count=unsynced_count,
                        drive_error_message=public_drive_failure(request.query_params.get('drive_issue')),equipment_origin=equipment_origin))

    def _checked_file(db: Session, user: User, record_id: int, file_id: int):
        """Mesmo acesso e mesma checagem SHA-256 para visualizar e baixar."""
        permission(db,user)
        rec=_authorized_record(db,user,record_id)
        att=(db.query(EvidenceAttachment).filter(EvidenceAttachment.id==file_id,
                   EvidenceAttachment.org_id==user.org_id,EvidenceAttachment.record_id==rec.id).first())
        if not att:
            raise HTTPException(404,'Evidência não encontrada')
        if user.role not in ('master','manager','auditor'):
            if db.query(EvidenceAttachmentReplacement.id).filter_by(
                    org_id=user.org_id,record_id=rec.id,
                    previous_attachment_id=att.id).first():
                raise HTTPException(403,'Esta versao foi substituida. Consulte a versao atual.')
        fname=Path(att.relative_path).name
        target=safe_attachment_path(user.org_id,rec.id,fname)
        if att.relative_path != f'{user.org_id}/records/{rec.id}/{fname}':
            raise HTTPException(404,'Caminho da evidencia invalido')
        if target.is_file():
            digest=sha256()
            with target.open('rb') as f:
                while chunk:=f.read(1024*1024):digest.update(chunk)
            if digest.hexdigest()!=att.sha256:
                raise HTTPException(409,'Copia local falhou na verificacao de integridade')
            return target,att
        link=db.query(EvidenceDriveCopy).filter_by(org_id=user.org_id,attachment_id=att.id).first()
        if not link:
            raise HTTPException(404,'Arquivo local ausente e sem copia verificada no Drive')
        try:
            blob=retrieve_remote_verified(user.organization,att,link)
        except Exception as exc:
            raise HTTPException(503,'Copia local ausente; nao foi possivel verificar copia remota') from exc
        return blob,att

    @app.get('/records/{record_id}/files/{file_id}')
    def records_download(record_id:int,file_id:int,db:Session=Depends(get_db),user:User=Depends(require_user)):
        # Nunca entregar PDF/arquivo bruto a usuario comum, mesmo com URL antiga.
        permission(db,user,manage=True)
        target,att=_checked_file(db,user,record_id,file_id)
        if isinstance(target, bytes):
            from urllib.parse import quote
            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff',
                'Content-Disposition':"attachment; filename*=UTF-8''"+quote(att.original_name)}
            return Response(content=target,media_type='application/octet-stream',headers=headers)
        return FileResponse(path=target,filename=att.original_name,media_type='application/octet-stream',
                            content_disposition_type='attachment',
                            headers={'Cache-Control':'no-store','X-Content-Type-Options':'nosniff'})

    @app.get('/records/{record_id}/files/{file_id}/preview')
    def records_preview(record_id:int,file_id:int,db:Session=Depends(get_db),user:User=Depends(require_user)):
        # Compatibilidade com links antigos, sem distribuir PDF bruto via navegador.
        _checked_file(db,user,record_id,file_id)  # Permissao e integridade existentes.
        return RedirectResponse(f'/evidence/{record_id}/{file_id}/view',status_code=303)

    @app.post('/records/{record_id}/access')
    def records_set_access(record_id: int, request: Request, recipient_type: str=Form(...),
                           recipient_id: int=Form(...), action: str=Form(...),
                           db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db, user, manage=True)
        rec = _record(db,user.org_id,record_id)
        if recipient_type not in ('user','group') or action not in ('grant','revoke'):
            raise HTTPException(400,'Operacao de acesso invalida')
        if recipient_id <= 0:
            raise HTTPException(400,'Destinatario invalido')
        if recipient_type == 'user':
            target=db.query(User).filter(User.id == recipient_id,User.org_id == user.org_id,
                   User.active.is_(True),User.deleted_at.is_(None)).first()
            if not target: raise HTTPException(404,'Usuario nao encontrado neste laboratorio')
        else:
            target=db.query(Group).filter(Group.id == recipient_id,Group.org_id == user.org_id).first()
            if not target: raise HTTPException(404,'Grupo nao encontrado neste laboratorio')
        key = {'user_id': recipient_id,'group_id':None} if recipient_type=='user' else {'group_id':recipient_id,'user_id':None}
        acl=db.query(EvidencePermission).filter_by(org_id=user.org_id,record_id=rec.id,**key).first()
        active=(action == 'grant')
        if not acl:
            if not active: raise HTTPException(400,'Atribuicao ainda inexistente')
            acl=EvidencePermission(org_id=user.org_id,record_id=rec.id,granted=True,
                                   updated_by_id=user.id,**key)
            db.add(acl)
        elif bool(acl.granted)==active:
            raise HTTPException(409,'Permissao ja esta no estado solicitado')
        else:
            acl.granted=active
            acl.updated_by_id=user.id
            acl.updated_at=datetime.utcnow()
        description=f"{recipient_type}:{recipient_id} ({target.name})"
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='access_granted' if active else 'access_revoked',details=description))
        log(db,user.org_id,user.id,'Acesso a registro concedido' if active else 'Acesso a registro revogado',
            'evidence_record',rec.id,f'{rec.code} / {description}')
        db.commit()
        return RedirectResponse(f'/records/{rec.id}#sharing',status_code=303)


    @app.post('/records/{record_id}/retention/extend')
    def retention_extend(record_id:int,request:Request,retention_until:str=Form(...),
            justification:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rec=_record(db,user.org_id,record_id)
        reason=justification.strip()
        if len(reason)<8 or len(reason)>1500:
            raise HTTPException(400,'Justificativa deve ter de 8 a 1500 caracteres')
        try:new_date=date.fromisoformat(retention_until)
        except ValueError as ex:raise HTTPException(400,'Data invalida') from ex
        if new_date<rec.event_date or (rec.retention_until is not None and new_date<=rec.retention_until):
            raise HTTPException(400,'Somente e permitido definir ou ampliar o prazo de guarda')
        if db.query(EvidenceDispositionReview.id).filter(
            EvidenceDispositionReview.org_id==user.org_id,EvidenceDispositionReview.record_id==rec.id,
            EvidenceDispositionReview.status.in_(['pending','approved'])).first():
            raise HTTPException(409,'Ha analise de destinacao pendente ou aprovada; encerre a analise antes de prorrogar')
        prior=rec.retention_until
        rec.retention_until=new_date
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
            action='retention_extended',details=f'De {prior or "nao definido"} para {new_date}; motivo: {reason}'))
        log(db,user.org_id,user.id,'Prazo de guarda definido/prorrogado','evidence_record',rec.id,reason[:200])
        db.commit()
        return RedirectResponse(f'/records/{rec.id}#retention',status_code=303)

    @app.post('/records/{record_id}/disposition/request')
    def disposition_request(record_id:int,request:Request,justification:str=Form(...),
            db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rec=_record(db,user.org_id,record_id)
        reason=justification.strip()
        if len(reason)<12 or len(reason)>2000:
            raise HTTPException(400,'Fundamentacao da proposta deve conter entre 12 e 2000 caracteres')
        if rec.retention_until is None or rec.retention_until>date.today():
            raise HTTPException(409,'Registro ainda nao atingiu o prazo minimo definido')
        if db.query(EvidenceDispositionReview.id).filter(
            EvidenceDispositionReview.org_id==user.org_id,
            EvidenceDispositionReview.record_id==rec.id,
            EvidenceDispositionReview.status.in_(['pending','approved'])).first():
            raise HTTPException(409,'Ja existe analise pendente ou aprovada para este registro')
        row=EvidenceDispositionReview(org_id=user.org_id,record_id=rec.id,
                                      requested_by_id=user.id,justification=reason,status='pending')
        db.add(row);db.flush()
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
            action='disposition_requested',details=f'Proposta de analise #{row.id}; {reason}'))
        log(db,user.org_id,user.id,'Analise de destinacao solicitada','evidence_record',rec.id,f'#{row.id}')
        db.commit()
        return RedirectResponse(f'/records/{rec.id}#retention',status_code=303)

    @app.post('/records/{record_id}/disposition/{review_id}/decide')
    def disposition_decide(record_id:int,review_id:int,request:Request,decision:str=Form(...),
            justification:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        permission(db,user,manage=True)
        rec=_record(db,user.org_id,record_id)
        review=db.query(EvidenceDispositionReview).filter_by(org_id=user.org_id,record_id=rec.id,
                                                               id=review_id,status='pending').first()
        if not review:raise HTTPException(404,'Proposta pendente nao encontrada')
        if review.requested_by_id==user.id:
            raise HTTPException(403,'O solicitante nao pode decidir a propria analise')
        reason=justification.strip()
        if decision not in ('approved','rejected') or not 12<=len(reason)<=2000:
            raise HTTPException(400,'Decisao ou justificativa invalida')
        if decision=='approved' and (rec.retention_until is None or rec.retention_until>date.today()):
            raise HTTPException(409,'Prazo foi prorrogado; nao e possivel aprovar esta proposta')
        review.status=decision;review.decided_by_id=user.id;review.decided_at=datetime.utcnow()
        review.decision_reason=reason
        db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
            action='disposition_review_'+decision,details=f'Analise #{review.id}; {reason}; sem eliminacao de arquivo'))
        log(db,user.org_id,user.id,'Analise de destinacao decidida','evidence_record',rec.id,
            f'#{review.id} / {decision} / {reason[:130]}')
        db.commit()
        return RedirectResponse(f'/records/{rec.id}#retention',status_code=303)
