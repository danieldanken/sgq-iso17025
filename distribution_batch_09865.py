"""SGQIA 0.9.8.65 — distribuição de documentos e exigências por lote.

Não altera autorização de acesso. A lista explícita substitui as regras de
um documento numa transação única. A política por usuário é a união das
políticas de todos os grupos/usuários que o alcançam.
"""
from __future__ import annotations
import json
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from .database import get_db
from .models import Document, DocumentAssignment, DocumentRevision, User, Group
from .services import sync_revision_requirements, log

MODES = {'none': (False, False), 'ack': (True, False),
         'training': (False, True), 'both': (True, True)}


def _parse_plan(db, doc, raw):
    if len(raw or '') > 64000:
        raise HTTPException(413, 'Distribuição grande demais.')
    try:
        planned = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(422, 'Lista de distribuição inválida.') from exc
    if not isinstance(planned, list) or len(planned) > 400:
        raise HTTPException(422, 'Informe uma lista com até 400 destinatários.')
    seen, result = set(), []
    for row in planned:
        if not isinstance(row, dict) or set(row) != {'kind','id','mode'}:
            raise HTTPException(422, 'Há uma regra de distribuição incorreta.')
        kind, ident, mode = row['kind'], row['id'], row['mode']
        if kind not in ('group','user') or type(ident) is not int or ident <= 0 or mode not in MODES:
            raise HTTPException(422, 'Destinatário ou exigência inválidos.')
        key = (kind, ident)
        if key in seen:
            raise HTTPException(422, 'Destinatário repetido no planejamento.')
        seen.add(key)
        if kind == 'group':
            target = db.get(Group, ident)
            if not target or target.org_id != doc.org_id:
                raise HTTPException(422, 'Grupo não pertence a este laboratório.')
        else:
            target = db.get(User, ident)
            if (not target or target.org_id != doc.org_id or
                    not target.active or target.deleted_at is not None):
                raise HTTPException(422, 'Usuário não está ativo neste laboratório.')
        result.append((kind, ident, mode))
    return result


def apply_distribution_plan(db, document, planned, actor):
    """Chamada após _parse_plan, sem commit; permite rollback integral."""
    previous = db.query(DocumentAssignment).filter_by(document_id=document.id).all()
    existing = {(('user' if a.user_id else 'group'), a.user_id or a.group_id): a for a in previous}
    if len(existing) != len(previous):
        raise HTTPException(409, 'Há distribuições duplicadas no cadastro. Solicite conferência antes da edição em lote.')
    before = [(key[0], key[1], ('legacy' if a.require_ack_override is None else
              ('both' if a.require_ack_override and a.require_training_override else
               'ack' if a.require_ack_override else 'training' if a.require_training_override else 'none')))
              for key, a in existing.items()]
    desired = {(kind, ident):mode for kind, ident, mode in planned}
    for key, record in existing.items():
        if key not in desired:
            db.delete(record)
    for (kind, ident), mode in desired.items():
        record = existing.get((kind, ident))
        if record is None:
            record = DocumentAssignment(document_id=document.id,
                                        user_id=ident if kind == 'user' else None,
                                        group_id=ident if kind == 'group' else None)
            db.add(record)
        record.require_ack_override, record.require_training_override = MODES[mode]
    db.flush()
    rev = db.get(DocumentRevision, document.current_revision_id) if document.current_revision_id else None
    ack_any = any(MODES[mode][0] for mode in desired.values())
    training_any = any(MODES[mode][1] for mode in desired.values())
    document.requires_ack_default = ack_any
    if rev is not None:
        rev.requires_ack, rev.requires_training = ack_any, training_any
        sync_revision_requirements(db, rev)
    # Revisões ainda não aprovadas recebem a política programada para a publicação.
    for upcoming in document.revisions:
        if upcoming.id != document.current_revision_id and upcoming.status in ('draft','pending'):
            upcoming.requires_ack, upcoming.requires_training = ack_any, training_any
    log(db,document.org_id,actor.id,'Distribuição e exigências atualizadas em lote',
          'document',document.id,
          json.dumps({'antes':before, 'depois':planned}, ensure_ascii=False))
    db.commit()


def register_distribution_batch_routes(app):
    from . import main as m

    @app.post('/documents/{doc_id}/distribution-batch')
    def update_distribution_batch(doc_id: int, request: Request,
                                  plan_json: str = Form(...),
                                  db: Session = Depends(get_db),
                                  user=Depends(m.require_user)):
        m.document_management_only(db, user)
        doc = db.get(Document, doc_id)
        if doc is None or doc.org_id != user.org_id:
            raise HTTPException(404)
        if doc.status != 'active':
            raise HTTPException(409, 'Documento cancelado: não é possível modificar distribuição.')
        plan = _parse_plan(db, doc, plan_json)
        try:
            apply_distribution_plan(db, doc, plan, user)
        except Exception:
            db.rollback()
            raise
        return RedirectResponse(f'/documents/{doc.id}?requirements=updated#doc-distribution', status_code=303)
