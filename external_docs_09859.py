"""Compatibilidade SGQIA 0.9.8.66: conferência SEM publicação implícita.

A atualização de PDF agora passa por /external/{id}/stage; a rota antiga é
bloqueada de propósito para impedir a publicação automática, mesmo via POST antigo.
"""
from datetime import date, timedelta
from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from .database import get_db
from .models import Document, DocumentRevision
from .document_analysis import register_analysis


def process_external_verify(doc_id, request, edition, next_verification,
                            impact_assessment, source_url, db, user):
    from . import main as m
    m.document_management_only(db,user)
    doc=db.get(Document,doc_id)
    if not doc or doc.org_id != user.org_id or not doc.external:
        raise HTTPException(404)
    if doc.status!='active':raise HTTPException(409,'Documento cancelado.')
    edition=(edition or '').strip()
    current=db.get(DocumentRevision,doc.current_revision_id) if doc.current_revision_id else None
    if edition != (doc.external.edition or '').strip():
        raise HTTPException(409,'Registrar conferência não altera a edição publicada. Para atualizar a edição, prepare uma proposta; para corrigir erro material, use Editar dados.')
    if len(edition)>30 or not edition:
        raise HTTPException(422,'Edição não informada ou muito longa.')
    url=(doc.external.source_url or '').strip() if source_url is None else source_url.strip()
    if len(url)>1000 or (url and not m.valid_external_url(url)):
        raise HTTPException(422,'Fonte oficial inválida.')
    if current and not url and (doc.external.source_url or "") and not m._active_drive_link(db,doc):
        raise HTTPException(422,'Documento vigente precisa ter fonte oficial ou PDF disponível.')
    if len(impact_assessment or '')>5000:
        raise HTTPException(422,'Avaliação de impacto acima do limite.')
    next_date=m.parse_optional_date(next_verification)
    doc.external.impact_assessment=(impact_assessment or '').strip()
    if url != (doc.external.source_url or ''):
        m.log(db,doc.org_id,user.id,'Fonte oficial retificada pela rota legada','document',doc.id,
              f'{doc.external.source_url or "—"} → {url or "—"}')
    doc.external.source_url=url
    register_analysis(db,doc,user,'maintained',next_date,impact_assessment)
    db.commit()
    return RedirectResponse(f'/documents/{doc.id}#document-actions',status_code=303)


def register_external_routes(app):
    from . import main as m
    @app.post('/external/{doc_id}/upload-pdf')
    def legacy_external_upload_disabled(doc_id:int,request:Request,db:Session=Depends(get_db),
                                        user=Depends(m.require_user)):
        m.document_management_only(db,user)
        doc=db.get(Document,doc_id)
        if not doc or doc.org_id!=user.org_id or not doc.external:raise HTTPException(404)
        raise HTTPException(409,'O upload externo agora é uma proposta controlada. Use Preparar edição na ficha do documento; nada foi publicado.')
