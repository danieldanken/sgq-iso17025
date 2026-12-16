"""F3.2.1 - consulta protegida de evidencias, sem distribuir PDF/imagem originais.

A autorizacao e revalidada a cada requisicao de pagina. O usuario comum recebe
apenas PNG renderizado no servidor. Nao oferece DRM contra screenshots.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from sqlalchemy import or_
from sqlalchemy.orm import Session

from .database import get_db
from .models import (User, Group, EvidenceRecord, EvidenceAttachment, EvidencePermission,
                     EvidenceAttachmentReplacement, EvidenceDriveCopy, user_groups)
from .personnel_models import LaboratoryPerson
from .personnel_workflow_models import PersonnelSupervisor, PersonnelTraining, PersonnelEvaluation
from .records_module import safe_attachment_path
from .records_drive import retrieve_remote_verified
from .document_viewer import get_cached_pdf, pdf_page_count, render_page, search_pages

HEADERS = {'Cache-Control': 'private, no-store, no-cache, must-revalidate',
           'Pragma': 'no-cache', 'X-Content-Type-Options': 'nosniff'}
PREVIEWABLE = {'.pdf', '.png', '.jpg', '.jpeg'}
MAX_BYTES = 16 * 1024 * 1024


def _personnel_record(db, user, record_id, user_has_module):
    """Evidencia gerada no modulo Pessoal, e nao um registro generico com mesmo codigo."""
    if not user_has_module(db, user, 'personnel'):
        return False
    person_ids = {x.person_id for x in db.query(PersonnelTraining).filter_by(
        org_id=user.org_id, evidence_record_id=record_id).all()}
    person_ids.update(x.person_id for x in db.query(PersonnelEvaluation).filter_by(
        org_id=user.org_id, evidence_record_id=record_id).all())
    if not person_ids:
        return False
    for person_id in person_ids:
        person = db.query(LaboratoryPerson).filter_by(org_id=user.org_id, id=person_id).first()
        if not person:
            continue
        if (user.role in ('master', 'manager') and
                user_has_module(db, user, 'personnel', manage=True)):
            return True
        if person.linked_user_id == user.id:
            return True
        if db.query(PersonnelSupervisor.id).filter_by(org_id=user.org_id,
                person_id=person.id, user_id=user.id, active=True).first():
            return True
    return False



def _central_training_record(db, user, record_id, user_has_module):
    """Consulta a evidencia de evento coletivo com controle por participante/tenant.

    Master/Gestor de Pessoal acessa eventos de seu laboratorio. Usuario comum
    so acessa evento em que participou; supervisor designado tem acesso a
    evidencia da pessoa sob seu acompanhamento, sem permissao global.
    """
    if not (user_has_module(db, user, 'personnel') or
            user_has_module(db, user, 'documents')):
        return False
    from .training_center_models import TrainingEvent, TrainingAttendance
    ev = db.query(TrainingEvent).filter_by(org_id=user.org_id,
                         evidence_record_id=record_id).first()
    if not ev:
        return False
    from .personnel_models import PersonnelExcludedEntry
    if db.query(PersonnelExcludedEntry).filter_by(org_id=user.org_id,kind='training',entity_id=ev.id).first():
        return user.role=='master' and user_has_module(db,user,'personnel',manage=True)
    if (user.role in ('master','manager') and
            user_has_module(db, user, 'personnel', manage=True)):
        return True
    att = db.query(TrainingAttendance).filter_by(org_id=user.org_id,
                                                 event_id=ev.id).all()
    if any(a.user_id == user.id for a in att):
        return True
    person_ids={a.person_id for a in att if a.person_id}
    if not person_ids:return False
    if db.query(LaboratoryPerson.id).filter(
            LaboratoryPerson.org_id==user.org_id,
            LaboratoryPerson.id.in_(person_ids),
            LaboratoryPerson.linked_user_id==user.id).first():
        return True
    if user_has_module(db, user, 'personnel') and db.query(PersonnelSupervisor.id).filter(
            PersonnelSupervisor.org_id==user.org_id,
            PersonnelSupervisor.person_id.in_(person_ids),
            PersonnelSupervisor.user_id==user.id,
            PersonnelSupervisor.active.is_(True)).first():
        return True
    return False


def _equipment_record(db, user, record_id, user_has_module):
    """Evidencia metrologica segue permissao de consulta do equipamento."""
    if not user_has_module(db,user,'equipment'):
        return False
    from .equipment_models import EquipmentEvidenceLink, LaboratoryEquipment
    return db.query(EquipmentEvidenceLink.id).join(
        LaboratoryEquipment,LaboratoryEquipment.id==EquipmentEvidenceLink.equipment_id).filter(
        EquipmentEvidenceLink.record_id==record_id,
        EquipmentEvidenceLink.org_id==user.org_id,
        LaboratoryEquipment.org_id==user.org_id).first() is not None


def _records_grant(db, user, record_id, user_has_module):
    if not user_has_module(db, user, 'records'):
        return False
    if user.role in ('master', 'manager', 'auditor'):
        return True
    teams = db.query(user_groups.c.group_id).join(Group,
                Group.id == user_groups.c.group_id).filter(
                user_groups.c.user_id == user.id, Group.org_id == user.org_id)
    return db.query(EvidencePermission.id).filter(
        EvidencePermission.org_id == user.org_id,
        EvidencePermission.record_id == record_id,
        EvidencePermission.granted.is_(True),
        or_(EvidencePermission.user_id == user.id,
            EvidencePermission.group_id.in_(teams))).first() is not None


def authorized(db, user, record_id, attachment_id, user_has_module):
    rec = db.query(EvidenceRecord).filter_by(id=record_id, org_id=user.org_id).first()
    if rec is None:
        raise HTTPException(404, 'Registro não encontrado neste laboratório')
    if not (_records_grant(db, user, record_id, user_has_module) or
            _personnel_record(db, user, record_id, user_has_module) or
            _central_training_record(db, user, record_id, user_has_module) or
            _equipment_record(db, user, record_id, user_has_module)):
        raise HTTPException(403, 'Sem permissão para esta evidência')
    att = db.query(EvidenceAttachment).filter_by(id=attachment_id,
                        org_id=user.org_id, record_id=rec.id).first()
    if not att:
        raise HTTPException(404, 'Anexo não encontrado para o registro')
    prior = db.query(EvidenceAttachmentReplacement.id).filter_by(
        org_id=user.org_id, record_id=rec.id,
        previous_attachment_id=att.id).first()
    if prior and user.role not in ('master', 'manager', 'auditor'):
        raise HTTPException(403, 'Versão substituída; consulte a versão atual')
    return rec, att


def can_download(db, user, rec, user_has_module):
    if user.role not in ('master', 'manager'):
        return False
    return ((user_has_module(db, user, 'records', manage=True) and
             _records_grant(db, user, rec.id, user_has_module)) or
            (user_has_module(db, user, 'personnel', manage=True) and
             (_personnel_record(db, user, rec.id, user_has_module) or
              _central_training_record(db, user, rec.id, user_has_module))) or
            (user_has_module(db,user,'equipment',manage=True) and
             _equipment_record(db,user,rec.id,user_has_module)))


def _bytes_checked(db, user, att):
    name = Path(att.relative_path).name
    if not name or name.startswith('.') or att.relative_path != (
            f'{user.org_id}/records/{att.record_id}/{name}'):
        raise HTTPException(404, 'Local de armazenamento inválido')
    target = safe_attachment_path(user.org_id, att.record_id, name)
    if target.is_file():
        content = target.read_bytes()
    else:
        link = db.query(EvidenceDriveCopy).filter_by(org_id=user.org_id,
                          attachment_id=att.id).first()
        if not link:
            raise HTTPException(404, 'Arquivo não disponível localmente nem no Drive')
        try:
            content = retrieve_remote_verified(user.organization, att, link)
        except Exception as exc:
            raise HTTPException(503, 'Cópia no Drive não pôde ser conferida') from exc
    if (len(content) == 0 or len(content) > MAX_BYTES or len(content) != att.size_bytes
            or sha256(content).hexdigest() != att.sha256):
        raise HTTPException(409, 'Integridade da evidência não confirmada')
    return content


def _pdf_content(db, user, att):
    try:
        return get_cached_pdf(('evidence', user.org_id, att.id, att.sha256),
                   lambda: _bytes_checked(db, user, att))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _image_page(content, att, user, now):
    from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError
    Image.MAX_IMAGE_PIXELS = 25_000_000
    try:
        with Image.open(BytesIO(content)) as opened:
            if opened.width * opened.height > 25_000_000:
                raise ValueError('Imagem muito grande')
            image = ImageOps.exif_transpose(opened).convert('RGB')
    except (UnidentifiedImageError, ValueError, OSError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, 'Imagem não pode ser exibida') from exc
    image.thumbnail((1700, 2500))
    footer = 36
    result = Image.new('RGB', (image.width, image.height + footer), '#f1f4f7')
    result.paste(image, (0, 0))
    draw = ImageDraw.Draw(result)
    label = (user.name or 'Usuário').replace('\n', ' ')[:50]
    draw.text((12, image.height + 10),
              f'CONSULTA SGQIA | {label} | {now} | evidencia {att.id}',
              fill='#334155', font=ImageFont.load_default())
    out = BytesIO()
    result.save(out, format='PNG')
    return out.getvalue()


def register_secure_evidence_routes(app, require_user, ctx, render, user_has_module, log):
    @app.get('/evidence/{record_id}/{attachment_id}/view', response_class=HTMLResponse)
    def evidence_view(record_id:int, attachment_id:int, request:Request,
             db:Session=Depends(get_db), user:User=Depends(require_user)):
        rec, att = authorized(db, user, record_id, attachment_id, user_has_module)
        ext=Path(att.original_name).suffix.lower()
        if ext not in PREVIEWABLE:
            raise HTTPException(415, 'Formato sem visualização protegida. Solicite versão em PDF.')
        pdf=(ext=='.pdf')
        try:
            pages=pdf_page_count(_pdf_content(db,user,att)) if pdf else 1
        except ValueError as exc:
            raise HTTPException(422, 'PDF não pode ser exibido') from exc
        log(db, user.org_id, user.id, 'Consulta protegida de evidência', 'evidence_attachment',
            att.id, f'Registro {rec.code}; anexo {att.id}')
        db.commit()
        return render('evidence_secure_view.html', ctx(request, db, record=rec, attachment=att,
            page_count=pages, pdf=pdf,
            page_base=f'/evidence/{rec.id}/{att.id}/view',
            show_download=can_download(db,user,rec,user_has_module)))

    @app.get('/evidence/{record_id}/{attachment_id}/view/page/{page_number}')
    def evidence_page(record_id:int, attachment_id:int, page_number:int,
             db:Session=Depends(get_db), user:User=Depends(require_user)):
        rec,att=authorized(db,user,record_id,attachment_id,user_has_module)
        ext=Path(att.original_name).suffix.lower()
        if ext not in PREVIEWABLE or page_number < 1:
            raise HTTPException(404, 'Página não disponível')
        stamp=datetime.now().strftime('%d/%m/%Y %H:%M')
        if ext=='.pdf':
            try:
                result=render_page(_pdf_content(db,user,att),page_number,user.name,stamp)
            except IndexError:
                raise HTTPException(404, 'Página inexistente')
            except ValueError as exc:
                raise HTTPException(422, 'PDF inválido') from exc
        else:
            if page_number!=1:raise HTTPException(404, 'Página inexistente')
            result=_image_page(_bytes_checked(db,user,att),att,user,stamp)
        return Response(result,media_type='image/png',headers=HEADERS)

    @app.get('/evidence/{record_id}/{attachment_id}/view/search')
    def evidence_search(record_id:int, attachment_id:int, q:str='',
             db:Session=Depends(get_db), user:User=Depends(require_user)):
        _,att=authorized(db,user,record_id,attachment_id,user_has_module)
        if Path(att.original_name).suffix.lower()!='.pdf':
            raise HTTPException(415, 'Busca disponível apenas para PDF')
        if len(q)>80:raise HTTPException(400,'Pesquisa muito longa')
        result=search_pages(_pdf_content(db,user,att),q)
        return JSONResponse({'pages':result},headers=HEADERS)

    @app.get('/evidence/{record_id}/{attachment_id}/download')
    def evidence_download(record_id:int, attachment_id:int,
             db:Session=Depends(get_db), user:User=Depends(require_user)):
        rec,att=authorized(db,user,record_id,attachment_id,user_has_module)
        if not can_download(db,user,rec,user_has_module):
            raise HTTPException(403,'Arquivo original restrito à gestão autorizada')
        data=_bytes_checked(db,user,att)
        mime='application/octet-stream'
        return Response(data,media_type=mime,headers={**HEADERS,
            'Content-Disposition':"attachment; filename*=UTF-8''"+quote(att.original_name)})
