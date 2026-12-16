"""Fluxo aditivo: formulário vigente -> registro com código automático, pessoa, ACL e Drive.

Uso deliberado dos módulos existentes de registro para arquivo, auditoria e cópia remota.
Sem escrita em documentos/revisões originais e sem exclusões de registros.
"""
from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import or_
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import Base, engine, get_db
from .models import (Document, DocumentRevision, EvidenceRecord, EvidenceAttachment,
                     EvidenceEvent, EvidencePermission, EvidenceRetentionPolicy,
                     User, Group, user_groups)
from .personnel_models import LaboratoryPerson
from .record_form_models import FormRecordSequence, FormRecordLink, FormRecordAccountLink
from .records_drive import drive_ready, sync_one, drive_failure_code
from .records_module import _save_attachment, safe_attachment_path
from .services import add_months, user_can_access_document

LOG = logging.getLogger('sgqia.records.form_links')
FORM_TYPES = {'formulário', 'formulario'}


def _valid_form(db: Session, user: User, doc_id: int, *, creating: bool) -> tuple[Document,DocumentRevision|None]:
    doc = db.query(Document).filter(Document.id == doc_id, Document.org_id == user.org_id).first()
    if not doc:
        raise HTTPException(404, 'Formulário não encontrado neste laboratório')
    if not user_can_access_document(db, user, doc):
        raise HTTPException(404, 'Formulário indisponível para este perfil')
    if (doc.doc_type or '').strip().casefold() not in FORM_TYPES:
        raise HTTPException(400, 'O documento não está classificado como Formulário')
    revision = (db.query(DocumentRevision).filter(
        DocumentRevision.id == doc.current_revision_id,
        DocumentRevision.document_id == doc.id).first() if doc.current_revision_id else None)
    if creating and (doc.status != 'active' or not revision or revision.status != 'published'):
        raise HTTPException(409, 'Somente formulário vigente e publicado pode originar novos registros')
    return doc, revision


def _recipients(db, org_id, ids, cls, label):
    selected = set(ids)
    if len(selected)>100:
        raise HTTPException(400, f'Limite de {label} excedido')
    if not selected: return []
    rows = db.query(cls).filter(cls.id.in_(selected),cls.org_id == org_id).all()
    if len(rows)!=len(selected):
        raise HTTPException(400, f'{label} de outro laboratório ou inexistente')
    if cls is User and any(not x.active or x.deleted_at for x in rows):
        raise HTTPException(400, 'Há usuário inativo entre os destinatários')
    return rows


def _next_code(db, org_id: int, doc: Document):
    """Incremento atômico no SQLite; mesmo com POSTs simultâneos não repete números."""
    if db.bind.dialect.name != 'sqlite':
        raise RuntimeError('A geração de sequência requer revisão para este banco de dados')
    table=FormRecordSequence.__table__
    prefix='REG-' + re.sub(r'[^A-Za-z0-9-]', '-', re.sub(r'\s+', '', doc.code.strip())).strip('-')[:75]
    for _ in range(100):
        stmt=sqlite_insert(table).values(org_id=org_id,document_id=doc.id,last_number=1)
        stmt=stmt.on_conflict_do_update(
            index_elements=['org_id','document_id'],
            set_={'last_number': table.c.last_number+1}
        ).returning(table.c.last_number)
        number=db.execute(stmt).scalar_one()
        code=f'{prefix}-{number:04d}'
        if len(code)>100: raise HTTPException(400,'Código de formulário extenso demais')
        if not db.query(EvidenceRecord.id).filter(
             EvidenceRecord.org_id==org_id, EvidenceRecord.code==code).first():
            return code,number
    raise HTTPException(409,'Não foi possível atribuir código sem colisão')


def register_form_record_routes(app, require_user, ctx, render, user_has_module, log):
    # Tabelas ADITIVAS; nunca ALTER/DROP em tabelas existentes.
    Base.metadata.create_all(bind=engine, tables=[
        FormRecordSequence.__table__,FormRecordLink.__table__,FormRecordAccountLink.__table__], checkfirst=True)

    def _access(db, user, *, manage=False):
        if not user_has_module(db,user,'records',manage=manage):
            raise HTTPException(403,'Sem acesso à Gestão de Registros')
        if not user_has_module(db,user,'documents'):
            raise HTTPException(403,'Sem acesso ao Controle Documental')
        if manage and user.role not in ('master','manager'):
            raise HTTPException(403,'Somente Master ou Gestor cria registros por formulário')

    def _visible_query(db, user, query):
        if user.role in ('master','manager','auditor'):
            return query
        # Mesmo critério de ACL do módulo Gestão de Registros, sem ampliar acesso.
        groups=db.query(user_groups.c.group_id).join(
            Group,Group.id==user_groups.c.group_id).filter(
            user_groups.c.user_id==user.id,Group.org_id==user.org_id)
        permitted=db.query(EvidencePermission.record_id).filter(
            EvidencePermission.org_id==user.org_id,EvidencePermission.granted.is_(True),
            or_(EvidencePermission.user_id==user.id,EvidencePermission.group_id.in_(groups)))
        return query.filter(EvidenceRecord.id.in_(permitted))

    @app.get('/records/forms', response_class=HTMLResponse)
    def list_forms(request:Request, db:Session=Depends(get_db), user:User=Depends(require_user)):
        _access(db,user)
        docs=db.query(Document).filter(Document.org_id==user.org_id,Document.status=='active').order_by(Document.code).all()
        forms=[]
        for doc in docs:
            if (doc.doc_type or '').casefold() not in FORM_TYPES:continue
            rev=db.get(DocumentRevision,doc.current_revision_id) if doc.current_revision_id else None
            if not rev or rev.document_id!=doc.id or rev.status!='published':continue
            if user_can_access_document(db,user,doc):forms.append((doc,rev))
        return render('record_forms_index.html',ctx(request,db,forms=forms,can_create=(user.role in ('master','manager') and user_has_module(db,user,'records',manage=True))))

    @app.get('/records/from-form/{document_id}', response_class=HTMLResponse)
    def new_form_record(document_id:int, request:Request, db:Session=Depends(get_db),user:User=Depends(require_user)):
        _access(db,user,manage=True)
        doc,rev=_valid_form(db,user,document_id,creating=True)
        # Pessoas registradas no cadastro + contas sem ficha de Pessoal.
        # Não usa distribuição/ciência do documento para compor o seletor.
        people=db.query(LaboratoryPerson).filter_by(org_id=user.org_id,active=True).order_by(LaboratoryPerson.name).all()
        users=db.query(User).filter(User.org_id==user.org_id,User.active.is_(True),User.deleted_at.is_(None)).order_by(User.name).all()
        all_people_with_login=db.query(LaboratoryPerson.linked_user_id).filter(
            LaboratoryPerson.org_id==user.org_id,LaboratoryPerson.linked_user_id.isnot(None)).all()
        with_profile={id_ for (id_,) in all_people_with_login}
        standalone_accounts=[u for u in users if u.id not in with_profile]
        groups=db.query(Group).filter_by(org_id=user.org_id).order_by(Group.name).all()
        policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category='qualidade').first()
        return render('record_form_new.html',ctx(request,db,doc=doc,revision=rev,people=people,
                    recipients=users,standalone_accounts=standalone_accounts,
                    groups=groups,policy=policy, today=date.today()))

    @app.post('/records/from-form/{document_id}')
    def create_form_record(document_id:int,request:Request,
        event_date:str=Form(...), person_type:str=Form(...), person_id:str=Form(''),
        external_name:str=Form(''), title:str=Form(''), notes:str=Form(''),
        retention_until:str=Form(''), visibility:str=Form('restricted'),
        user_ids:list[int]=Form([]), group_ids:list[int]=Form([]),
        attachment:UploadFile|None=File(None),
        db:Session=Depends(get_db),user:User=Depends(require_user)):
        _access(db,user,manage=True)
        doc,rev=_valid_form(db,user,document_id,creating=True)
        if person_type not in ('interno','externo') or visibility not in ('restricted','person','custom'):
            raise HTTPException(400,'Tipo de pessoa ou visibilidade inválida')
        try:
            day=date.fromisoformat(event_date)
            retention=date.fromisoformat(retention_until) if retention_until.strip() else None
        except ValueError as exc:raise HTTPException(400,'Data inválida') from exc
        if day>date.today():
            raise HTTPException(400,'A data de assinatura não pode estar no futuro')
        if retention and retention<day:
            raise HTTPException(400,'Prazo de guarda anterior à assinatura')
        person=None
        selected_account=None
        selection=person_id.strip()
        if selection.startswith('user:'):
            if person_type!='interno':
                raise HTTPException(400,'Conta de colaborador só pode ser vinculada como interna')
            try: account_id=int(selection.split(':',1)[1])
            except ValueError as exc:raise HTTPException(400,'Conta interna inválida') from exc
            selected_account=db.query(User).filter(User.id==account_id,User.org_id==user.org_id,
                User.active.is_(True),User.deleted_at.is_(None)).first()
            if selected_account is None:raise HTTPException(400,'Conta não está ativa neste laboratório')
            # Impede o desvio de uma ficha externa/arquivada por seleção manual.
            existing=db.query(LaboratoryPerson).filter_by(
                org_id=user.org_id,linked_user_id=selected_account.id).first()
            if existing:
                if not existing.active or existing.relation!='employee':
                    raise HTTPException(400,'Conta vinculada a ficha externa ou arquivada')
                person=existing
        elif selection:
            try:pid=int(selection.removeprefix('person:'))
            except ValueError as exc:raise HTTPException(400,'Pessoa inválida') from exc
            person=db.query(LaboratoryPerson).filter_by(id=pid,org_id=user.org_id,active=True).first()
            if not person:raise HTTPException(400,'Pessoa não encontrada no laboratório')
            if person_type=='interno' and person.relation!='employee':
                raise HTTPException(400,'Selecione um colaborador interno')
        elif person_type=='interno':
            raise HTTPException(400,'Selecione um colaborador interno')
        name=person.name if person else (selected_account.name if selected_account else external_name.strip())
        if not 2<=len(name)<=200:
            raise HTTPException(400,'Informe a pessoa externa ou selecione uma pessoa cadastrada')
        if person_type=='externo' and person and person.relation=='employee':
            raise HTTPException(400,'Pessoa cadastrada como colaborador interno')
        if len(notes.strip())>3000 or len(title.strip())>300:
            raise HTTPException(400,'Título ou observação muito longo')
        filename=bool(attachment and attachment.filename)
        if not filename:
            raise HTTPException(400,'Anexe o formulário preenchido ou assinado antes de criar o registro')
        selected_users=_recipients(db,user.org_id,user_ids,User,'Usuários')
        selected_groups=_recipients(db,user.org_id,group_ids,Group,'Grupos')
        if visibility=='custom' and not (selected_users or selected_groups):
            raise HTTPException(400,'Selecione destinatários para visibilidade personalizada')
        if visibility!='custom' and (selected_users or selected_groups):
            raise HTTPException(400,'Destinatários só são permitidos na opção personalizada')
        linked_user=(db.query(User).filter(User.id==person.linked_user_id,User.org_id==user.org_id,
                      User.active.is_(True),User.deleted_at.is_(None)).first()
                     if person and person.linked_user_id else selected_account)
        if visibility=='person' and linked_user is None:
            raise HTTPException(400,'Pessoa sem usuário ativo no SGQIA; selecione acesso restrito ou destinatários específicos')
        policy=db.query(EvidenceRetentionPolicy).filter_by(org_id=user.org_id,category='qualidade').first()
        if policy:
            minimum=add_months(day,policy.months)
            if retention is None: retention=minimum
            if retention<minimum:
                raise HTTPException(400,f'Guarda inferior à política: mínimo {minimum.isoformat()}')
        record_title=title.strip() or f'{doc.code} — {name}'
        if len(record_title)>300:record_title=record_title[:300]
        saved=[]
        try:
            code,number=_next_code(db,user.org_id,doc)
            rec=EvidenceRecord(org_id=user.org_id,code=code,title=record_title,
                category='qualidade',event_date=day,created_by_id=user.id,
                origin_document_id=doc.id,origin_revision_id=rev.id,
                retention_until=retention,notes=notes.strip())
            db.add(rec);db.flush()
            db.add(FormRecordLink(org_id=user.org_id,record_id=rec.id,document_id=doc.id,
                revision_id=rev.id,person_id=person.id if person else None,
                person_type=person_type,person_name=name,number=number,
                document_code_at_creation=doc.code,revision_at_creation=rev.revision))
            if selected_account and person is None:
                db.add(FormRecordAccountLink(org_id=user.org_id,record_id=rec.id,
                     user_id=selected_account.id))
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='created',details='Registro de formulário vigente; código automático; origem e revisão congeladas'))
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='form_person_linked',details=f'Pessoa vinculada: {person_type}; {name}; ID {person.id if person else "externo sem cadastro"}'))
            if policy:
                db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                    action='retention_policy_applied',details=f'Categoria qualidade; política {policy.id}; retenção mínima {retention}'))
            original,rel,size,digest,mime=_save_attachment(attachment,user.org_id,rec.id)
            saved.append(safe_attachment_path(user.org_id,rec.id,Path(rel).name))
            att=EvidenceAttachment(org_id=user.org_id,record_id=rec.id,
                 original_name=original,relative_path=rel,size_bytes=size,sha256=digest,
                 mime_type=mime,uploaded_by_id=user.id)
            db.add(att)
            db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                action='attachment_created',details=f'{original} / sha256={digest}'))
            grants=[]
            if visibility=='person':grants=[('user',linked_user.id)]
            if visibility=='custom':grants=[('user',x.id) for x in selected_users]+[('group',g.id) for g in selected_groups]
            for kind,id_ in grants:
                kwargs={'user_id':id_} if kind=='user' else {'group_id':id_}
                db.add(EvidencePermission(org_id=user.org_id,record_id=rec.id,granted=True,
                     updated_by_id=user.id,**kwargs))
                db.add(EvidenceEvent(org_id=user.org_id,record_id=rec.id,user_id=user.id,
                     action='access_granted',details=f'{kind}:{id_}'))
            log(db,user.org_id,user.id,'Registro de formulário gerado','evidence_record',rec.id,
                f'{code} / {doc.code} / Rev. {rev.revision} / {person_type}')
            db.commit()
        except IntegrityError as ex:
            db.rollback()
            for path in saved:path.unlink(missing_ok=True)
            raise HTTPException(409,'Conflito de código/numeração: tente novamente') from ex
        except Exception:
            db.rollback()
            for path in saved:path.unlink(missing_ok=True)
            raise
        # Mesmo processo e verificação de integridade do Drive já usado pelo SGQIA.
        if drive_ready(user.organization):
            try:
                sync_one(db,user.organization,rec,att,user.id)
            except Exception as exc:
                db.rollback()
                code=drive_failure_code(exc)
                LOG.warning('form_record_drive_pending org=%s record=%s code=%s exc=%s',
                            user.org_id,rec.id,code,type(exc).__name__)
                return RedirectResponse(f'/records/{rec.id}?drive_error=1&drive_issue={code}#evidence',status_code=303)
        return RedirectResponse(f'/records/{rec.id}',status_code=303)

    @app.get('/documents/{document_id}/records',response_class=HTMLResponse)
    def form_records(document_id:int,request:Request, q:str='',
        db:Session=Depends(get_db),user:User=Depends(require_user)):
        _access(db,user)
        doc,rev=_valid_form(db,user,document_id,creating=False)
        query=db.query(EvidenceRecord,FormRecordLink).join(
            FormRecordLink,FormRecordLink.record_id==EvidenceRecord.id).filter(
            EvidenceRecord.org_id==user.org_id,FormRecordLink.org_id==user.org_id,
            FormRecordLink.document_id==doc.id)
        query=_visible_query(db,user,query)
        # Contagem sujeita à mesma ACL da tabela (não divulga registros restritos).
        total=query.count()
        if q.strip():
            search=f'%{q.strip()[:100]}%'
            query=query.filter(or_(EvidenceRecord.code.ilike(search),
                 FormRecordLink.person_name.ilike(search),EvidenceRecord.title.ilike(search)))
        rows=query.order_by(EvidenceRecord.created_at.desc()).limit(300).all()
        can_create=(user.role in ('master','manager') and
                    user_has_module(db,user,'records',manage=True) and doc.status=='active'
                    and rev is not None and rev.status=='published')
        return render('record_form_list.html',ctx(request,db,doc=doc,revision=rev,
                    rows=rows,q=q.strip()[:100],total=total,can_create=can_create))

    @app.get('/records/{record_id}/form-origin', response_class=HTMLResponse)
    def form_record_origin(record_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        _access(db,user)
        rec=db.query(EvidenceRecord).filter_by(id=record_id,org_id=user.org_id).first()
        if rec is None:raise HTTPException(404,'Registro não encontrado')
        query=_visible_query(db,user,db.query(EvidenceRecord.id).filter(EvidenceRecord.id==rec.id))
        if query.first() is None:raise HTTPException(404,'Registro não encontrado')
        link=db.query(FormRecordLink).filter_by(record_id=rec.id,org_id=user.org_id).first()
        if link is None:raise HTTPException(404,'Registro sem vínculo a formulário')
        doc=db.query(Document).filter_by(id=link.document_id,org_id=user.org_id).first()
        # O link documental é exibido somente quando o usuário tem acesso ao documento.
        accessible_doc=doc if (doc and user_can_access_document(db,user,doc)) else None
        return render('record_form_origin.html',ctx(request,db,record=rec,link=link,doc=accessible_doc))


def person_records_for_profile(db:Session,user:User,p:LaboratoryPerson,user_has_module):
    """Somente registros com ACL de leitura do usuário; perfis e anexos não são públicos."""
    if not user_has_module(db,user,'records') or p.org_id!=user.org_id:
        return []
    person_links=db.query(FormRecordLink.record_id).filter(
        FormRecordLink.org_id==user.org_id,FormRecordLink.person_id==p.id)
    if p.linked_user_id:
        account_links=db.query(FormRecordAccountLink.record_id).filter(
            FormRecordAccountLink.org_id==user.org_id,
            FormRecordAccountLink.user_id==p.linked_user_id)
        ids=person_links.union(account_links)
    else:
        ids=person_links
    query=db.query(EvidenceRecord,FormRecordLink).join(
        FormRecordLink,FormRecordLink.record_id==EvidenceRecord.id).filter(
        EvidenceRecord.org_id==user.org_id,FormRecordLink.org_id==user.org_id,
        EvidenceRecord.id.in_(ids))
    if user.role not in ('master','manager','auditor'):
        group_ids=db.query(user_groups.c.group_id).join(Group,Group.id==user_groups.c.group_id).filter(
            user_groups.c.user_id==user.id,Group.org_id==user.org_id)
        allowed=db.query(EvidencePermission.record_id).filter(
            EvidencePermission.org_id==user.org_id,EvidencePermission.granted.is_(True),
            or_(EvidencePermission.user_id==user.id,EvidencePermission.group_id.in_(group_ids)))
        query=query.filter(EvidenceRecord.id.in_(allowed))
    return query.order_by(EvidenceRecord.event_date.desc(),EvidenceRecord.id.desc()).limit(100).all()
