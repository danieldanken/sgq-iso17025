"""SGQIA 0.9.8.63 -- documentos em elaboração/aprovação no Drive do cliente.

Nenhuma API externa é chamada durante importação. Arquivos históricos locais NÃO
são apagados. As permissões são revalidadas em todas as consultas.
"""
from __future__ import annotations

import hashlib
import html
import io
import mimetypes
import os
from pathlib import Path
import re
import uuid
import shutil
import subprocess
import tempfile
from time import perf_counter
from datetime import datetime
from urllib.parse import quote

from fastapi import HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Session

from .database import Base
from .models import DocumentRevision, Organization, User
from .storage import ROOT, safe_name

MARKER = 'SGQIA_PENDING_DRIVE_09863'
SCHEME = 'pending-drive:'
MAX_BYTES = 40 * 1024 * 1024


class PendingRevisionFile(Base):
    __tablename__ = 'pending_revision_drive_files'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    revision_id = Column(Integer, ForeignKey('document_revisions.id'), nullable=False, index=True)
    drive_file_id = Column(String(255), nullable=False)
    drive_parent_id = Column(String(255), nullable=False)
    original_filename = Column(String(255), nullable=False)
    mime_type = Column(String(200), nullable=False)
    sha256 = Column(String(64), nullable=False)
    md5 = Column(String(32), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    state = Column(String(20), nullable=False, default='active')  # active, superseded, published
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    note = Column(Text, nullable=True)


def is_pending_ref(path):
    return isinstance(path, str) and path.startswith(SCHEME)


def current_file(db: Session, rev: DocumentRevision):
    return (db.query(PendingRevisionFile)
            .filter_by(org_id=rev.document.org_id, revision_id=rev.id, state='active')
            .order_by(PendingRevisionFile.id.desc()).first())


def _api():
    # Import tardio: evita ciclo enquanto main.py registra modelos e rotas.
    from . import main
    return main


def _service(org):
    if not org.google_oauth_token or not org.cloud_drive_id:
        raise HTTPException(409, 'Conecte o Google Drive do laboratório antes de anexar revisões. Nenhum arquivo foi salvo localmente.')
    return _api().google_service_for_org(org)


def _folder(service, org, doc_id):
    api = _api()
    root = api.google_ensure_folder(service, org.cloud_drive_id, '99_SISTEMA', org.cloud_drive_id)
    reserved = api.google_ensure_folder(service, root, 'DOCUMENTOS_EM_APROVACAO', org.cloud_drive_id)
    return api.google_ensure_folder(service, reserved, f'DOC_{doc_id}', org.cloud_drive_id)


def _hash_stream(stream):
    h = hashlib.sha256()
    m = hashlib.md5()  # noqa: S324 - usado apenas para conferir checksum do Drive, não para segurança
    size = 0
    stream.seek(0)
    while True:
        b = stream.read(1024 * 1024)
        if not b:
            break
        size += len(b)
        if size > MAX_BYTES:
            raise HTTPException(400, 'Documento acima do limite de 40 MB.')
        h.update(b)
        m.update(b)
    stream.seek(0)
    if not size:
        raise HTTPException(400, 'O arquivo está vazio.')
    return size, h.hexdigest(), m.hexdigest()


def _resumable(service, org, folder_id, name, stream, mime, size):
    """Upload retomável para arquivos maiores que 5 MiB (sem salvar em disco)."""
    import json
    import requests
    from .google_drive import _requests_ipv4_only
    url = 'https://www.googleapis.com/upload/drive/v3/files'
    headers = {
        'Authorization': f'Bearer {service._ensure_token()}',
        'Content-Type': 'application/json; charset=UTF-8',
        'X-Upload-Content-Type': mime,
        'X-Upload-Content-Length': str(size),
    }
    params = {'uploadType': 'resumable', 'supportsAllDrives': 'true',
              'fields': 'id,name,mimeType,parents,size,md5Checksum,webViewLink'}
    try:
        with _requests_ipv4_only():
            init = service.session.post(url, params=params, headers=headers,
                                        data=json.dumps({'name': name, 'parents': [folder_id]}), timeout=(15,60))
        init.raise_for_status()
        session = init.headers.get('Location')
        if not session or not session.startswith('https://www.googleapis.com/'):
            raise RuntimeError('Drive não confirmou uma sessão HTTPS de upload.')
        stream.seek(0)
        uploaded = 0
        step = 8 * 1024 * 1024
        while uploaded < size:
            chunk = stream.read(min(step, size-uploaded))
            if not chunk:
                raise RuntimeError('Arquivo local interrompido durante upload.')
            end = uploaded + len(chunk) - 1
            with _requests_ipv4_only():
                result = service.session.put(session, data=chunk, headers={
                    'Authorization': f'Bearer {service._ensure_token()}',
                    'Content-Type': mime,
                    'Content-Length': str(len(chunk)),
                    'Content-Range': f'bytes {uploaded}-{end}/{size}',
                }, timeout=(15,180))
            if result.status_code == 308:
                uploaded = end + 1
                continue
            result.raise_for_status()
            if end != size-1:
                raise RuntimeError('Upload finalizado antes do último bloco.')
            return result.json()
        raise RuntimeError('Upload não retornou metadados finais.')
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError('Falha no upload retomável para o Google Drive.') from exc


def _verify_remote(service, row):
    api = _api()
    meta = api.google_get_drive_file(service, row.drive_file_id)
    if meta.get('trashed') or row.drive_parent_id not in (meta.get('parents') or []):
        raise RuntimeError('Arquivo não está na pasta reservada do laboratório.')
    if str(meta.get('size','')) != str(row.size_bytes):
        raise RuntimeError('Tamanho remoto diferente do arquivo recebido.')
    if meta.get('md5Checksum') and meta['md5Checksum'].lower() != row.md5.lower():
        raise RuntimeError('Checksum MD5 do Drive divergente.')
    raw, _ = api.google_download_drive_file(service, row.drive_file_id, row.mime_type)
    if len(raw) != row.size_bytes or hashlib.sha256(raw).hexdigest() != row.sha256:
        raise RuntimeError('SHA-256 remoto divergente; documento não pode ser utilizado.')
    return meta


def _allowed_ext(name):
    if Path(name).suffix.lower() not in _api()._REVISION_ALLOWED_EXT:
        raise HTTPException(400, 'Formato de revisão não permitido.')


def _log_upload_performance(org_id, size, metodo, etapas, status):
    """Tempos tecnicos sem nomes de arquivo, IDs do Drive ou dados pessoais.

    Falha de telemetria nunca interfere no armazenamento documental.
    """
    try:
        import logging
        from logging.handlers import RotatingFileHandler
        logger = logging.getLogger('sgqia.upload_timing_09867')
        if not logger.handlers:
            logs = Path(__file__).resolve().parents[2] / 'Logs'
            logs.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(str(logs / 'upload-performance.log'),
                                          maxBytes=2 * 1024 * 1024, backupCount=2, encoding='utf-8')
            handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
            logger.propagate = False
        fields = ' '.join(f'{key}={value}' for key, value in etapas.items())
        logger.info('org=%s bytes=%s metodo=%s status=%s %s', org_id, size, metodo, status, fields)
    except Exception:
        pass


def upload_stream(db: Session, rev, user, stream, filename, note=''):
    """Upload com SHA-256 remoto preservado, caminho curto para arquivos pequenos.

    Nao remove versoes anteriores; nao faz commit do chamador. O arquivo enviado
    so e vinculado ao registro APOS validacao do conteudo baixado do Drive.
    """
    total_start = perf_counter()
    etapas = {}
    metodo = 'nao_iniciado'
    status = 'falha'
    size = 0
    org = user.organization
    created_id = None
    svc = None
    try:
        _allowed_ext(filename)
        name = safe_name(Path(filename).name)
        tick = perf_counter()
        size, sha, md5 = _hash_stream(stream)
        etapas['hash_ms'] = round((perf_counter() - tick) * 1000)
        tick = perf_counter()
        creds, svc = _service(org)
        etapas['oauth_ms'] = round((perf_counter() - tick) * 1000)
        tick = perf_counter()
        folder_id = _folder(svc, org, rev.document_id)
        etapas['pasta_ms'] = round((perf_counter() - tick) * 1000)
        unique_name = f'PEND_DOC{rev.document_id}_REV{safe_name(rev.revision)}_{rev.id}_{uuid.uuid4().hex[:12]}_{name}'
        mime = mimetypes.guess_type(name)[0] or 'application/octet-stream'
        stream.seek(0)
        tick = perf_counter()
        # O Google recomenda multipart em uma solicitacao para anexos ate 5 MB.
        # Acima desse limite, mantemos o envio retomavel por blocos de 8 MiB.
        if size <= 5 * 1024 * 1024:
            metodo = 'multipart'
            meta = _api().google_upload_drive_file(svc, org.cloud_drive_id,
                                                   folder_id, unique_name, stream, mime)
        else:
            metodo = 'retomavel'
            meta = _resumable(svc, org, folder_id, unique_name, stream, mime, size)
        etapas['envio_ms'] = round((perf_counter() - tick) * 1000)
        created_id = meta.get('id')
        if not created_id:
            raise RuntimeError('Google Drive não retornou identificador de arquivo.')
        new = PendingRevisionFile(
            org_id=org.id, revision_id=rev.id, drive_file_id=created_id,
            drive_parent_id=folder_id, original_filename=name, mime_type=mime,
            sha256=sha, md5=md5, size_bytes=size, state='active',
            created_by_id=user.id, note=note,
        )
        tick = perf_counter()
        _verify_remote(svc, new)
        etapas['verificacao_ms'] = round((perf_counter() - tick) * 1000)
        prior = current_file(db, rev)
        if prior:
            prior.state = 'superseded'
        db.add(new)
        rev.file_path = SCHEME + str(rev.id)
        _api().persist_google_credentials(org, creds)
        _api().log(db, org.id, user.id, 'Revisão armazenada no Drive antes da aprovação',
                   'revision', rev.id, f'{rev.document.code} Rev.{rev.revision}; Drive {created_id}; SHA256 {sha[:16]}')
        status = 'ok'
        return new
    except Exception:
        if created_id and svc:
            try:
                _api().google_trash_drive_file(svc, created_id)
            except Exception:
                pass  # Nunca remove versoes anteriores; apenas upload novo que falhou.
        raise
    finally:
        etapas['total_ms'] = round((perf_counter() - total_start) * 1000)
        _log_upload_performance(org.id, size, metodo, etapas, status)


def upload_revision(db, rev, user, upload):
    return upload_stream(db, rev, user, upload.file, upload.filename or '', 'Anexo pelo SGQIA')


def ensure_revision_ready(db, rev, user):
    """Valida que o documento enviado ao aprovador é o objeto exato e imutável do Drive."""
    if rev.document.org_id != user.org_id:
        raise HTTPException(404)
    if is_pending_ref(rev.file_path):
        row = current_file(db, rev)
        if not row:
            raise HTTPException(409, 'O vínculo do arquivo pendente não foi localizado.')
        creds, svc = _service(user.organization)
        try:
            _verify_remote(svc, row)
            _api().persist_google_credentials(user.organization, creds)
        except Exception as exc:
            raise HTTPException(502, f'Não foi possível confirmar o arquivo pendente no Drive: {exc}') from exc
        return row
    # Caso legado: migração sob demanda, sempre preservando arquivo local.
    path = _api()._valid_revision_file(rev.file_path)
    if rev.status not in ('draft', 'pending'):
        raise HTTPException(409, 'Revisão não está aguardando publicação.')
    _service(user.organization)
    with path.open('rb') as fp:
        upload_stream(db, rev, user, fp, path.name, 'Migração sob demanda; cópia local preservada')
    return current_file(db, rev)


def _can_view(db, rev, user):
    api = _api()
    if rev.document.org_id != user.org_id or not api.user_has_module(db, user, 'documents'):
        return False
    if user.role == 'auditor':
        return rev.status in ('published','obsolete')
    if not api.user_has_module(db, user, 'documents', manage=True):
        return False
    if rev.status == 'draft':
        return user.role == 'master' or rev.created_by_id == user.id
    if rev.status == 'pending':
        return user.role == 'master' or rev.created_by_id == user.id or rev.assigned_approver_id == user.id
    if rev.status in ('published', 'obsolete'):
        return user.role in ('master', 'manager', 'auditor')
    return False


def _office_converter():
    configured = os.getenv('SGQIA_OFFICE_CONVERTER','').strip()
    candidates = [configured, shutil.which('soffice'), shutil.which('libreoffice'),
                  r'C:\Program Files\LibreOffice\program\soffice.exe',
                  r'C:\Program Files (x86)\LibreOffice\program\soffice.exe']
    return next((x for x in candidates if x and Path(x).is_file()), None)


def _convert_office_to_pdf(raw, filename):
    exe = _office_converter()
    if not exe:
        raise HTTPException(415, 'Visualização Office indisponível no servidor. Faça download autenticado do original.')
    # Conversão local e transitória; não envia conteúdo a servidores de terceiros.
    with tempfile.TemporaryDirectory(prefix='sgqia-visualizar-') as tmp:
        base=Path(tmp)
        name=safe_name(filename)
        source=base/name
        source.write_bytes(raw)
        profile=(base/'perfil').as_uri()
        proc=subprocess.run([exe, '-env:UserInstallation='+profile,'--headless',
                             '--convert-to','pdf','--outdir',str(base),str(source)],
                            cwd=str(base),stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                            timeout=55,check=False)
        target=source.with_suffix('.pdf')
        if proc.returncode != 0 or not target.is_file():
            raise HTTPException(422, 'Não foi possível converter este documento para visualização PDF. Consulte o original.')
        content=target.read_bytes()
        if not content.startswith(b'%PDF-') or len(content)>MAX_BYTES:
            raise HTTPException(422, 'Arquivo convertido inválido ou acima do limite. Consulte o original.')
        return content


def deliver(db, rev, user, preview_pdf=False):
    api = _api()
    if not _can_view(db, rev, user):
        raise HTTPException(404)
    row = current_file(db, rev)
    if not row:
        row = (db.query(PendingRevisionFile).filter_by(org_id=user.org_id, revision_id=rev.id)
               .order_by(PendingRevisionFile.id.desc()).first())
    if not row:
        raise HTTPException(404, 'Arquivo remoto não localizado.')
    creds, svc = _service(user.organization)
    try:
        # O objeto pode ser movido para a pasta publicada; a integridade de bytes continua conferida.
        meta = api.google_get_drive_file(svc, row.drive_file_id)
        raw, mime = api.google_download_drive_file(svc, row.drive_file_id, row.mime_type)
        if (meta.get('trashed') or len(raw) != row.size_bytes or
                hashlib.sha256(raw).hexdigest() != row.sha256):
            raise RuntimeError('Arquivo indisponível ou com integridade diferente do original.')
        api.persist_google_credentials(user.organization, creds)
        api.log(db, user.org_id, user.id, 'Revisão consultada pelo SGQIA', 'revision', rev.id,
                f'{rev.document.code} Rev.{rev.revision}')
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(502, 'Não foi possível recuperar a revisão no Google Drive.') from exc
    mime = (mime or row.mime_type).split(';')[0].strip()
    is_pdf = row.original_filename.lower().endswith('.pdf') and raw.startswith(b'%PDF-')
    if preview_pdf and not is_pdf:
        raw = _convert_office_to_pdf(raw, row.original_filename)
        is_pdf = True
    disposition = 'inline' if is_pdf else 'attachment'
    headers = dict(api._RESTRICTED_HEADERS)
    headers['Content-Security-Policy'] = "frame-ancestors 'self'"
    headers['Content-Disposition'] = f"{disposition}; filename*=UTF-8''{quote(row.original_filename)}"
    return StreamingResponse(io.BytesIO(raw), media_type='application/pdf' if is_pdf else 'application/octet-stream',
                             headers=headers)


def preview(db, rev, user):
    if not _can_view(db,rev,user):
        raise HTTPException(404)
    row = current_file(db, rev) or (db.query(PendingRevisionFile)
        .filter_by(org_id=user.org_id,revision_id=rev.id).order_by(PendingRevisionFile.id.desc()).first())
    if not row:
        raise HTTPException(404, 'Esta revisão ainda não está no Drive.')
    title = html.escape(f'{rev.document.code} · Rev. {rev.revision}')
    if row.original_filename.lower().endswith('.pdf') or _office_converter():
        viewer = (f'<iframe title="Visualização controlada" '
                  f'src="/revisions/{rev.id}/file?preview=1" loading="eager"></iframe>'
                  f'<p class="small">Se a prévia não abrir, '
                  f'<a href="/revisions/{rev.id}/file">consultar arquivo original</a>.</p>')
    else:
        viewer = (f'<div class="note">A visualização PDF deste formato requer LibreOffice no servidor. '
                  f'<a href="/revisions/{rev.id}/file">Baixar arquivo autorizado para conferência</a>. '
                  'Nenhum serviço externo de conversão é utilizado.</div>')
    page = ('''<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>SGQIA · Revisão</title>
<style>body{margin:0;background:#f3f7f5;color:#16362c;font:15px system-ui,sans-serif}.top{padding:15px 22px;background:#fff;border-bottom:1px solid #d8e5df;display:flex;justify-content:space-between;align-items:center;gap:16px}h1{margin:0;font-size:18px}.small{color:#63796f;font-size:12px}.top a,.note a{color:#156f51;font-weight:650}main{max-width:1100px;margin:15px auto;padding:0 12px}iframe{width:100%;height:calc(100vh - 110px);border:1px solid #d8e5df;background:#fff;border-radius:9px}.note{background:#fff;border:1px solid #d8e5df;border-radius:10px;padding:32px}</style></head><body>
<header class="top"><div><div class="small">SGQIA · Revisão sob controle</div><h1>''' + title + '''</h1></div><a href="/documents/''' + str(rev.document_id) + '''">Voltar ao documento</a></header><main>''' + viewer + '''</main></body></html>''')
    return HTMLResponse(page,headers={
        'Cache-Control':'private, no-store','X-Frame-Options':'SAMEORIGIN',
        'Content-Security-Policy':"default-src 'none'; frame-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'self'",
        'Referrer-Policy':'no-referrer',
    })


def publish_pending(db, rev, approver):
    api = _api()
    org = approver.organization
    if rev.document.org_id != org.id or rev.status != 'pending':
        raise HTTPException(409, 'Situação de aprovação inválida.')
    row = ensure_revision_ready(db, rev, approver)
    creds, svc = _service(org)
    structure = api._cloud_structure(org)
    target_key = api._target_folder_key(rev.document)
    folder = structure.get(target_key) or structure.get('01_DOCUMENTOS_VIGENTES')
    obsolete = structure.get('04_OBSOLETOS')
    if not folder or not obsolete:
        raise HTTPException(409, 'Estrutura do Drive incompleta. Verifique as pastas antes de aprovar.')
    old = api._active_drive_link(db, rev.document)
    moved_new = moved_old = None
    try:
        _verify_remote(svc, row)
        if folder != row.drive_parent_id:
            api.google_move_drive_file(svc, row.drive_file_id, row.drive_parent_id, folder)
            moved_new = (row.drive_file_id, folder, row.drive_parent_id)
        meta = api.google_get_drive_file(svc, row.drive_file_id)
        if folder not in (meta.get('parents') or []) or str(meta.get('size')) != str(row.size_bytes):
            raise RuntimeError('Drive não confirmou a pasta de publicação e o tamanho do arquivo.')
        if old and old.provider_file_id != row.drive_file_id:
            shared = db.query(api.DocumentFileLink.id).filter(
                api.DocumentFileLink.org_id==org.id,
                api.DocumentFileLink.provider_file_id==old.provider_file_id,
                api.DocumentFileLink.document_id!=rev.document_id,
                api.DocumentFileLink.active==True).first()
            old_meta = api.google_get_drive_file(svc, old.provider_file_id)
            old_parents = old_meta.get('parents') or []
            old_folder = old.parent_id
            if not shared and old_folder and old_folder in old_parents:
                archivedir = api.google_ensure_folder(svc, obsolete, safe_name(rev.document.code), org.cloud_drive_id)
                api.google_move_drive_file(svc, old.provider_file_id, old_folder, archivedir)
                moved_old = (old.provider_file_id, archivedir, old_folder)
                old.parent_id = archivedir
        api._save_published_drive_link(db, rev.document, rev, approver, meta)
        api.publish_revision(db, rev, approver)
        row.state = 'published'
        api.persist_google_credentials(org, creds)
        api.log(db, org.id, approver.id, 'Revisão publicada a partir do arquivo pendente no Drive',
                'revision', rev.id, f'Drive ID {row.drive_file_id}; SHA256 {row.sha256[:16]}')
        db.commit()
    except Exception as exc:
        db.rollback()
        issues=[]
        for moved in (moved_old,moved_new):
            if moved:
                try:
                    api.google_move_drive_file(svc,*moved)
                except Exception:
                    issues.append(moved[0])
        extra = (' Movimentos exigem conciliação manual: '+', '.join(issues)) if issues else ''
        raise HTTPException(502, 'Não foi possível concluir a publicação no Drive; revisão permanece pendente.'+extra) from exc


def migrate_pending(db: Session, only_org=None):
    """Migra rascunhos/pendentes locais, sem apagar originais. Processo reexecutável."""
    from .models import Document
    rows = (db.query(DocumentRevision).join(Document, DocumentRevision.document_id == Document.id)
            .filter(DocumentRevision.status.in_(('draft','pending'))).order_by(DocumentRevision.id).all())
    result = {'migrated': [], 'already_remote': [], 'skipped_no_file': [], 'skipped_no_drive': [], 'errors': []}
    for rev in rows:
        if only_org is not None and rev.document.org_id != only_org:
            continue
        if is_pending_ref(rev.file_path):
            result['already_remote'].append(rev.id)
            continue
        if not rev.file_path:
            result['skipped_no_file'].append(rev.id)
            continue
        org = db.get(Organization, rev.document.org_id)
        if not org or not org.google_oauth_token or not org.cloud_drive_id:
            result['skipped_no_drive'].append(rev.id)
            continue
        path=Path(rev.file_path)
        try:
            source=path.resolve(strict=True)
            root=ROOT.resolve(strict=True)
            if not source.is_relative_to(root) or not source.is_file():
                raise RuntimeError('Arquivo fora da pasta de armazenamento controlada.')
            if current_file(db,rev):
                raise RuntimeError('Há vínculo pendente sem referência de revisão; conciliar manualmente.')
            user = db.get(User, rev.created_by_id)
            if not user or user.org_id != org.id:
                raise RuntimeError('Elaborador da revisão não encontrado na organização.')
            with source.open('rb') as fp:
                upload_stream(db,rev,user,fp,source.name,'Migração do armazenamento local; original preservado')
            db.commit()
            result['migrated'].append(rev.id)
        except Exception as exc:
            db.rollback()
            result['errors'].append({'revision_id':rev.id,'reason':str(exc)[:250]})
    return result
