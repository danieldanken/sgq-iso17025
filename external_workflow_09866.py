"""SGQIA 0.9.8.66 — controle de alterações de referências externas.

Propostas ficam em rascunho ou aguardando aprovação. Arquivos são enviados ao
Drive privado antes da publicação. A edição vigente só muda por ação explícita.
Nenhum arquivo antigo é excluído. Tabelas novas via create_all; banco legado intacto.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
import hashlib
import io
import uuid

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, String, Text, Boolean, Index
from sqlalchemy.orm import Session

from .database import Base, get_db
from .models import Document, DocumentRevision, DocumentFileLink, User
from .storage import safe_name
from .services import publish_revision, log, user_has_module, add_months
from .document_analysis import register_analysis


class ExternalEditionProposal(Base):
    __tablename__ = 'external_edition_proposals'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey('documents.id'), nullable=False, index=True)
    edition = Column(String(30), nullable=False)
    source_url = Column(String(1000), nullable=True)
    next_verification = Column(Date, nullable=False)
    impact_assessment = Column(Text, nullable=True)
    reason = Column(String(500), nullable=False)
    kind = Column(String(24), nullable=False)  # nova_edicao | ajuste_pdf
    status = Column(String(20), nullable=False, default='draft')
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    assigned_approver_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    published_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    submitted_at = Column(DateTime, nullable=True)
    published_at = Column(DateTime, nullable=True)
    file_id = Column(String(255), nullable=True)
    file_parent_id = Column(String(255), nullable=True)
    file_name = Column(String(255), nullable=True)
    file_sha256 = Column(String(64), nullable=True)
    file_md5 = Column(String(32), nullable=True)
    file_size = Column(Integer, nullable=True)
    license_confirmed = Column(Boolean, nullable=False, default=False)


# Apenas uma proposta aberta por documento, inclusive sob solicitações simultâneas.
Index('uq_sgq66_external_proposal_open', ExternalEditionProposal.document_id, unique=True,
      sqlite_where=ExternalEditionProposal.status.in_(('draft', 'pending')))


def _manager(db, user, doc_id):
    from . import main as m
    m.document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id or not doc.external:
        raise HTTPException(404)
    if doc.status != 'active':
        raise HTTPException(409, 'Documento cancelado não pode ser alterado.')
    return doc


def _proposal(db, user, ident):
    result = db.get(ExternalEditionProposal, ident)
    if not result or result.org_id != user.org_id:
        raise HTTPException(404)
    doc = _manager(db, user, result.document_id)
    if result.document_id != doc.id:
        raise HTTPException(404)
    return result, doc


def _live(db, doc):
    return (db.query(ExternalEditionProposal).filter(
        ExternalEditionProposal.org_id == doc.org_id,
        ExternalEditionProposal.document_id == doc.id,
        ExternalEditionProposal.status.in_(('draft','pending'))
    ).order_by(ExternalEditionProposal.id.desc()).first())


def _date(raw):
    try:
        result = date.fromisoformat(raw) if raw else date.today() + timedelta(days=90)
    except ValueError as exc:
        raise HTTPException(422, 'Data de conferência inválida.') from exc
    if result < date.today():
        raise HTTPException(422, 'A próxima conferência deve ser hoje ou uma data futura.')
    return result


def _validate(db, doc, edition, source_url, next_verification, impact, reason, has_pdf, replace_existing=False):
    from . import main as m
    label=' '.join((edition or '').strip().split())
    url=(source_url or '').strip()
    impact=(impact or '').strip()
    reason=' '.join((reason or '').strip().split())
    if not label or len(label)>30 or any(ord(c)<32 or ord(c)==127 for c in label):
        raise HTTPException(422,'Identifique a edição (até 30 caracteres).')
    if len(url)>1000 or (url and not m.valid_external_url(url)):
        raise HTTPException(422,'URL de fonte oficial inválida.')
    if len(impact)>5000 or len(reason)<8 or len(reason)>500:
        raise HTTPException(422,'Informe uma justificativa (8 a 500 caracteres) e uma avaliação de impacto de até 5.000 caracteres.')
    current=db.get(DocumentRevision,doc.current_revision_id) if doc.current_revision_id else None
    active_label=(doc.external.edition or '').strip()
    same=bool(current and current.status=='published' and label == active_label)
    if same:
        if not has_pdf or not replace_existing:
            raise HTTPException(409,'A mesma edição só pode receber substituição controlada de PDF. Marque a confirmação e anexe o arquivo.')
        kind='ajuste_pdf'
    else:
        kind='nova_edicao'
        if db.query(DocumentRevision.id).filter_by(document_id=doc.id, revision=label).first():
            raise HTTPException(409,'Esta edição já existe no histórico. Para corrigir erro material do cadastro vigente, use Editar dados.')
        if any(r.status in ('draft','pending') for r in doc.revisions):
            raise HTTPException(409,'Existe uma revisão pendente. Resolva-a antes de iniciar outra edição externa.')
    if not has_pdf and not url:
        raise HTTPException(422,'Informe a fonte oficial ou anexe um PDF autorizado.')
    if kind=='nova_edicao' and m._active_drive_link(db, doc) and not has_pdf:
        raise HTTPException(409,'A edição vigente possui PDF armazenado. Anexe o PDF da nova edição para não manter arquivo antigo como vigente.')
    return label,url,_date(next_verification) if next_verification else add_months(date.today(), doc.review_interval_months or 12),impact,reason,kind


def _upload_pdf(user, doc, upload, edition):
    """PDF externo: caminho curto ate 5MB + verificacao SHA256 remota completa."""
    from time import perf_counter
    from . import main as m
    from . import pending_drive as p
    inicio = perf_counter()
    etapas = {}
    metodo = 'nao_iniciado'
    status = 'falha'
    size = 0
    try:
        if not upload.filename or Path(upload.filename).suffix.lower()!='.pdf':
            raise HTTPException(422,'Selecione um PDF válido.')
        stream=upload.file
        stream.seek(0)
        if stream.read(5)!=b'%PDF-':
            raise HTTPException(422,'O arquivo não tem assinatura PDF.')
        stream.seek(0)
        tick=perf_counter()
        size,sha,md5 = p._hash_stream(stream)
        etapas['hash_ms']=round((perf_counter()-tick)*1000)
        if size<8:
            raise HTTPException(422,'PDF incompleto.')
        tick=perf_counter()
        creds,service=p._service(user.organization)
        etapas['oauth_ms']=round((perf_counter()-tick)*1000)
        tick=perf_counter()
        folder=p._folder(service,user.organization,doc.id)
        etapas['pasta_ms']=round((perf_counter()-tick)*1000)
        filename=safe_name(f'{doc.code}_Ed{edition}_{uuid.uuid4().hex[:10]}.pdf')
        created=None
        try:
            tick=perf_counter()
            stream.seek(0)
            if size <= 5 * 1024 * 1024:
                metodo='multipart'
                meta=m.google_upload_drive_file(service,user.organization.cloud_drive_id,
                                                folder,filename,stream,'application/pdf')
            else:
                metodo='retomavel'
                meta=p._resumable(service,user.organization,folder,filename,stream,'application/pdf',size)
            etapas['envio_ms']=round((perf_counter()-tick)*1000)
            created=meta.get('id')
            if not created:raise RuntimeError('Google Drive não retornou o ID do arquivo.')
            fake=SimpleNamespace(drive_file_id=created,drive_parent_id=folder,size_bytes=size,
                                 sha256=sha,md5=md5,mime_type='application/pdf')
            tick=perf_counter()
            p._verify_remote(service,fake)
            etapas['verificacao_ms']=round((perf_counter()-tick)*1000)
            m.persist_google_credentials(user.organization,creds)
            status='ok'
            return dict(file_id=created,file_parent_id=folder,file_name=filename,
                        file_sha256=sha,file_md5=md5,file_size=size,license_confirmed=True)
        except Exception as exc:
            if created:
                try:m.google_trash_drive_file(service,created)
                except Exception as cleanup:
                    raise HTTPException(502,f'Envio falhou e restou um arquivo pendente no Drive ({created}). Solicite conciliação antes de reenviar.') from cleanup
            if isinstance(exc,HTTPException):raise
            raise HTTPException(502,'Google Drive não confirmou o PDF. Nada foi publicado.') from exc
    finally:
        etapas['total_ms']=round((perf_counter()-inicio)*1000)
        p._log_upload_performance(user.organization.id,size,'externo_'+metodo,etapas,status)


def _check_remote(user, proposal):
    from . import main as m
    from . import pending_drive as p
    creds,service=p._service(user.organization)
    fake=SimpleNamespace(drive_file_id=proposal.file_id,drive_parent_id=proposal.file_parent_id,
                         size_bytes=proposal.file_size,sha256=proposal.file_sha256,
                         md5=proposal.file_md5,mime_type='application/pdf')
    p._verify_remote(service,fake)
    m.persist_google_credentials(user.organization,creds)
    return service


def _approvers(db, user, created_by_id):
    rows=db.query(User).filter(User.org_id==user.org_id,
        User.role.in_(('master','manager')),User.active==True,
        User.deleted_at==None,User.id != created_by_id).order_by(User.name).all()
    return [row for row in rows if user_has_module(db,row,'documents',manage=True)]


def register_external_workflow_routes(app):
    from . import main as m

    @app.post('/external/{doc_id}/stage')
    def stage(doc_id:int,request:Request,edition:str=Form(...),source_url:str=Form(''),
              next_verification:str=Form(''),impact_assessment:str=Form(''),
              reason:str=Form(...),file:UploadFile|None=File(None),
              license_confirmed:bool=Form(False),replace_existing:bool=Form(False),
              db:Session=Depends(get_db),user=Depends(m.require_user)):
        doc=_manager(db,user,doc_id)
        if _live(db,doc):
            raise HTTPException(409,'Já existe uma proposta em andamento. Conclua ou descarte antes de criar outra.')
        has_pdf=bool(file and file.filename)
        label,url,next_date,impact,reason,kind=_validate(
            db,doc,edition,source_url,next_verification,impact_assessment,reason,has_pdf,replace_existing)
        if has_pdf and not license_confirmed:
            raise HTTPException(422,'Confirme a autorização de licença para armazenar o PDF.')
        proposal=ExternalEditionProposal(org_id=doc.org_id,document_id=doc.id,edition=label,
            source_url=url,next_verification=next_date,impact_assessment=impact,reason=reason,
            kind=kind,created_by_id=user.id,status='draft')
        created_file_id=None
        try:
            if has_pdf:
                for key,value in _upload_pdf(user,doc,file,label).items():
                    setattr(proposal,key,value)
                created_file_id=proposal.file_id
            db.add(proposal);db.flush()
            log(db,doc.org_id,user.id,'Proposta externa preparada (não publicada)','document',doc.id,
                f'{doc.code}; proposta={proposal.id}; edição={label}; tipo={kind}; PDF={bool(has_pdf)}; motivo={reason}')
            db.commit()
        except Exception as exc:
            db.rollback()
            if created_file_id:
                try:
                    creds,svc=m.google_service_for_org(user.organization)
                    m.google_trash_drive_file(svc,created_file_id)
                except Exception as cleanup:
                    raise HTTPException(502, f'Falha no cadastro. PDF {created_file_id} pode ter ficado órfão no Drive; confira antes de tentar novamente.') from cleanup
            raise
        return RedirectResponse(f'/documents/{doc.id}?external=staged#external-control',status_code=303)

    @app.post('/external/proposals/{ident}/edit')
    def edit(ident:int,request:Request,edition:str=Form(...),source_url:str=Form(''),
             next_verification:str=Form(''),impact_assessment:str=Form(''),
             reason:str=Form(...),db:Session=Depends(get_db),user=Depends(m.require_user)):
        proposal,doc=_proposal(db,user,ident)
        if proposal.status!='draft':
            raise HTTPException(409,'Somente propostas em elaboração podem ser corrigidas.')
        if user.role!='master' and proposal.created_by_id!=user.id:
            raise HTTPException(403)
        label,url,when,impact,reason,kind=_validate(
            db,doc,edition,source_url,next_verification,impact_assessment,reason,
            bool(proposal.file_id),proposal.kind=='ajuste_pdf')
        if kind!=proposal.kind:
            raise HTTPException(409,'O tipo de atualização mudou. Descarte esta proposta e crie outra.')
        if not next_verification:
            when=proposal.next_verification  # preservar previsão histórica da proposta
        changes=[]
        for key,value in [('edition',label),('source_url',url),('next_verification',when),
                          ('impact_assessment',impact),('reason',reason)]:
            prior=getattr(proposal,key)
            if prior!=value:
                changes.append(f'{key}: {prior!s} → {value!s}')
                setattr(proposal,key,value)
        if changes:
            log(db,doc.org_id,user.id,'Proposta externa corrigida','document',doc.id,
                f'proposta={ident}; '+ '; '.join(changes)[:2500])
            db.commit()
        return RedirectResponse(f'/documents/{doc.id}#external-control',status_code=303)

    @app.post('/external/proposals/{ident}/submit')
    def submit(ident:int,request:Request,approver_id:int=Form(...),
               db:Session=Depends(get_db),user=Depends(m.require_user)):
        proposal,doc=_proposal(db,user,ident)
        if proposal.status!='draft':raise HTTPException(409,'A proposta não está em rascunho.')
        if user.role!='master' and proposal.created_by_id!=user.id:raise HTTPException(403)
        choices={a.id:a for a in _approvers(db,user,proposal.created_by_id)}
        if approver_id not in choices:raise HTTPException(422,'Selecione aprovador ativo, autorizado e diferente do elaborador.')
        proposal.status='pending';proposal.assigned_approver_id=approver_id
        proposal.submitted_at=datetime.utcnow()
        log(db,doc.org_id,user.id,'Proposta externa encaminhada para aprovação','document',doc.id,
            f'proposta={ident}; responsável={choices[approver_id].name}')
        db.commit()
        return RedirectResponse(f'/documents/{doc.id}#external-control',status_code=303)

    @app.post('/external/proposals/{ident}/discard')
    def discard(ident:int,request:Request,reason:str=Form(...),
                db:Session=Depends(get_db),user=Depends(m.require_user)):
        proposal,doc=_proposal(db,user,ident)
        if proposal.status not in ('draft','pending'):
            raise HTTPException(409,'Esta proposta já foi concluída.')
        if user.role!='master' and proposal.created_by_id!=user.id:
            raise HTTPException(403)
        if len(reason.strip())<8:raise HTTPException(422,'Descreva o motivo do descarte (mínimo 8 caracteres).')
        proposal.status='discarded'
        log(db,doc.org_id,user.id,'Proposta externa descartada','document',doc.id,
            f'proposta={ident}; motivo={reason.strip()[:500]}; arquivo pendente mantido para conciliação')
        db.commit()
        return RedirectResponse(f'/documents/{doc.id}#external-control',status_code=303)

    @app.get('/external/proposals/{ident}/file')
    def download(ident:int,request:Request,db:Session=Depends(get_db),user=Depends(m.require_user)):
        proposal,doc=_proposal(db,user,ident)
        if not proposal.file_id:raise HTTPException(404)
        try:
            svc=_check_remote(user,proposal)
            raw,_=m.google_download_drive_file(svc,proposal.file_id,'application/pdf')
            if len(raw)!=proposal.file_size or hashlib.sha256(raw).hexdigest()!=proposal.file_sha256:
                raise RuntimeError('Integridade remota divergente.')
            m.log(db,doc.org_id,user.id,'Proposta externa consultada','document',doc.id,f'proposta={ident}')
            db.commit()
        except Exception as exc:
            db.rollback()
            raise HTTPException(502,'Não foi possível recuperar o PDF da proposta no Drive.') from exc
        return StreamingResponse(io.BytesIO(raw),media_type='application/pdf',headers={
            'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff',
            'Content-Disposition':f"inline; filename*=UTF-8''{quote(proposal.file_name or 'referencia.pdf')}",
            'Content-Security-Policy':"frame-ancestors 'self'"})

    @app.post('/external/proposals/{ident}/publish')
    def publish(ident:int,request:Request,confirm:bool=Form(False),
                db:Session=Depends(get_db),user=Depends(m.require_user)):
        proposal,doc=_proposal(db,user,ident)
        if not confirm:raise HTTPException(422,'Confirme expressamente a publicação.')
        if proposal.status=='draft':
            if user.role!='master':
                raise HTTPException(403,'Somente o Master pode publicar diretamente uma referência sem segundo aprovador.')
        elif proposal.status=='pending':
            if proposal.assigned_approver_id != user.id or proposal.created_by_id == user.id:
                raise HTTPException(403,'A publicação deve ser realizada pelo aprovador designado, diferente do elaborador.')
        else:raise HTTPException(409,'Proposta não está disponível para publicação.')
        if _live(db,doc).id != proposal.id:
            raise HTTPException(409,'Há outra proposta em andamento.')
        current=db.get(DocumentRevision,doc.current_revision_id) if doc.current_revision_id else None
        previous=m._active_drive_link(db,doc)
        previous_due=doc.analysis_due
        if proposal.kind=='nova_edicao':
            if db.query(DocumentRevision.id).filter_by(document_id=doc.id,revision=proposal.edition).first():
                raise HTTPException(409,'A edição já foi utilizada. Confirme o histórico antes de publicar.')
            if previous and not proposal.file_id:
                raise HTTPException(409,'Não publique edição nova sem substituir o PDF vigente.')
        elif proposal.kind=='ajuste_pdf':
            if not current or current.status!='published' or proposal.edition!=(doc.external.edition or '').strip() or not proposal.file_id:
                raise HTTPException(409,'A edição ou o arquivo vigente mudou. Prepare nova proposta.')
        else:raise HTTPException(409,'Tipo de proposta desconhecido.')
        org=user.organization
        from . import pending_drive as p
        creds=svc=None
        new_move=old_move=None
        try:
            if proposal.file_id:
                creds,svc=p._service(org)
                fake=SimpleNamespace(drive_file_id=proposal.file_id,drive_parent_id=proposal.file_parent_id,
                                     size_bytes=proposal.file_size,sha256=proposal.file_sha256,
                                     md5=proposal.file_md5,mime_type='application/pdf')
                p._verify_remote(svc,fake)
                folder_map=m._cloud_structure(org)
                folder=folder_map.get(m._target_folder_key(doc)) or folder_map.get('02_DOCUMENTOS_EXTERNOS')
                archive=folder_map.get('04_OBSOLETOS')
                if not folder or not archive:raise HTTPException(409,'Pastas oficiais do Google Drive não estão mapeadas.')
                if folder!=proposal.file_parent_id:
                    m.google_move_drive_file(svc,proposal.file_id,proposal.file_parent_id,folder)
                    new_move=(proposal.file_id,folder,proposal.file_parent_id)
                meta=m.google_get_drive_file(svc,proposal.file_id)
                if (folder not in (meta.get('parents') or []) or str(meta.get('size'))!=str(proposal.file_size)
                      or meta.get('md5Checksum','').lower()!=proposal.file_md5.lower()):
                    raise RuntimeError('O Drive não confirmou pasta e checksum do PDF publicado.')
                if previous and previous.provider_file_id!=proposal.file_id:
                    used_elsewhere=db.query(DocumentFileLink.id).filter(
                        DocumentFileLink.org_id==doc.org_id,
                        DocumentFileLink.provider_file_id==previous.provider_file_id,
                        DocumentFileLink.document_id!=doc.id,DocumentFileLink.active==True).first()
                    old_meta=m.google_get_drive_file(svc,previous.provider_file_id)
                    parents=old_meta.get('parents') or []
                    if not used_elsewhere and previous.parent_id and previous.parent_id in parents:
                        archive_doc=m.google_ensure_folder(svc,archive,safe_name(doc.code),org.cloud_drive_id)
                        if archive_doc!=previous.parent_id:
                            m.google_move_drive_file(svc,previous.provider_file_id,previous.parent_id,archive_doc)
                            old_move=(previous.provider_file_id,archive_doc,previous.parent_id)
                            previous.parent_id=archive_doc
            if proposal.kind=='nova_edicao':
                rev=DocumentRevision(document_id=doc.id,revision=proposal.edition,
                    status='draft',created_by_id=proposal.created_by_id,
                    change_summary=f'Edição externa conferida; {proposal.reason}',
                    requires_ack=bool(current.requires_ack if current else doc.requires_ack_default),
                    requires_training=bool(current.requires_training if current else False))
                db.add(rev);db.flush()
                publish_revision(db,rev,user)
                doc.external.edition=proposal.edition
            else:
                rev=current
            if proposal.file_id:
                m._save_published_drive_link(db,doc,rev,user,meta)
            doc.external.source_url=proposal.source_url
            if proposal.kind=='nova_edicao':
                register_analysis(db,doc,user,'maintained',max(proposal.next_verification, date.today()),
                    ('Edição publicada explicitamente. '+(proposal.impact_assessment or ''))[:5000])
            else:
                # Troca do arquivo, não uma nova conferência de atualidade.
                doc.next_review_date=previous_due
                doc.external.next_verification=previous_due
            doc.external.impact_assessment=proposal.impact_assessment
            proposal.status='published';proposal.published_by_id=user.id
            proposal.published_at=datetime.utcnow()
            if creds:m.persist_google_credentials(org,creds)
            log(db,doc.org_id,user.id,'Referência externa publicada explicitamente','document',doc.id,
                f'proposta={ident}; tipo={proposal.kind}; edição={proposal.edition}; aprovador={user.id}; '
                f'PDF={proposal.file_id or "não anexado"}; motivo={proposal.reason}')
            db.commit()
        except Exception as exc:
            db.rollback()
            errors=[]
            for item in (old_move,new_move):
                if item and svc:
                    try:m.google_move_drive_file(svc,*item)
                    except Exception:errors.append(item[0])
            if errors:
                raise HTTPException(502,'Publicação não concluída; conferir movimentos no Drive: '+','.join(errors)) from exc
            if isinstance(exc,HTTPException):raise
            raise HTTPException(502,'Falha na publicação. A referência anterior permanece vigente.') from exc
        return RedirectResponse(f'/documents/{doc.id}?external=published#external-control',status_code=303)
