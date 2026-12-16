from datetime import datetime, date
import calendar
from sqlalchemy.orm import Session
from sqlalchemy import or_
from .models import (
    AuditLog, User, Group, Document, DocumentAssignment, DocumentRevision,
    Acknowledgement, TrainingRequirement, OrganizationModule, UserModuleAccess
)

def log(db: Session, org_id: int, user_id: int | None, action: str, entity_type=None, entity_id=None, details=None):
    db.add(AuditLog(org_id=org_id, user_id=user_id, action=action, entity_type=entity_type, entity_id=entity_id, details=details))

def assigned_user_ids(db: Session, document: Document) -> set[int]:
    # Consultar o banco evita colecoes ORM em cache quando uma distribuicao
    # acabou de ser adicionada na mesma transacao.
    ids: set[int] = set()
    for a in db.query(DocumentAssignment).filter_by(document_id=document.id).all():
        if a.user_id:
            direct_user = db.get(User, a.user_id)
            if direct_user and direct_user.org_id == document.org_id and direct_user.active and direct_user.deleted_at is None:
                ids.add(a.user_id)
        if a.group_id:
            group = db.get(Group, a.group_id)
            if group and group.org_id == document.org_id:
                ids.update(u.id for u in group.users if u.org_id == document.org_id and u.active and u.deleted_at is None)
    return ids

def add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)

def _applicable_requirements(db: Session, revision: DocumentRevision):
    """Demanda efetiva por usuário: união de regras diretas e de grupos.

    NULL herda a exigência histórica da revisão. True/False explicita a escolha.
    A regra mais forte prevalece por componente: ciência OU treinamento.
    """
    doc = revision.document
    effective = {}
    for assignment in db.query(DocumentAssignment).filter_by(document_id=doc.id).all():
        need_ack = (bool(revision.requires_ack) if assignment.require_ack_override is None
                    else bool(assignment.require_ack_override))
        need_training = (bool(revision.requires_training) if assignment.require_training_override is None
                         else bool(assignment.require_training_override))
        targets = []
        if assignment.user_id is not None:
            targets = [db.get(User, assignment.user_id)]
        elif assignment.group_id is not None:
            group = db.get(Group, assignment.group_id)
            if group is not None and group.org_id == doc.org_id:
                targets = list(group.users)
        for person in targets:
            if (person is None or person.org_id != doc.org_id or not person.active
                    or person.deleted_at is not None):
                continue
            previous = effective.get(person.id, (False, False))
            effective[person.id] = (previous[0] or need_ack, previous[1] or need_training)
    return effective


def sync_revision_requirements(db: Session, revision: DocumentRevision):
    """Reconcilia tarefas sem apagar evidências concluídas nem misturar clientes."""
    db.flush()
    if (revision is None or revision.status != "published" or revision.document.status != "active"
            or revision.document.current_revision_id != revision.id):
        return
    # Revisões publicadas depois da configuração individual devem refletir,
    # também nos filtros legados, a presença de qualquer obrigação programada.
    rules = db.query(DocumentAssignment).filter_by(document_id=revision.document_id).all()
    if rules and all(r.require_ack_override is not None and r.require_training_override is not None for r in rules):
        revision.requires_ack = any(bool(r.require_ack_override) for r in rules)
        revision.requires_training = any(bool(r.require_training_override) for r in rules)
    needs = _applicable_requirements(db, revision)
    acknowledgements = db.query(Acknowledgement).filter_by(revision_id=revision.id).all()
    trainings = db.query(TrainingRequirement).filter_by(revision_id=revision.id).all()
    ack_by_user = {row.user_id: row for row in acknowledgements}
    training_by_user = {row.user_id: row for row in trainings}
    for ack in acknowledgements:
        if not needs.get(ack.user_id, (False, False))[0] and ack.status == 'pending':
            ack.status = 'cancelled'
    for training in trainings:
        if not needs.get(training.user_id, (False, False))[1] and training.status == 'pending':
            training.status = 'cancelled'
    now = datetime.utcnow()
    for uid, (ack_needed, training_needed) in needs.items():
        if ack_needed:
            record = ack_by_user.get(uid)
            if record is None:
                db.add(Acknowledgement(revision_id=revision.id, user_id=uid))
            elif record.status == 'cancelled':
                record.status = 'pending'
                record.assigned_at = now
                record.acknowledged_at = None
        if training_needed:
            record = training_by_user.get(uid)
            if record is None:
                db.add(TrainingRequirement(revision_id=revision.id, user_id=uid))
            elif record.status == 'cancelled':
                record.status = 'pending'
                record.assigned_at = now
                record.completed_at = None
                record.evidence = None



def ensure_all_group(db: Session, org_id: int):
    group = db.query(Group).filter_by(org_id=org_id, name="Todos").first()
    if group is None:
        group = Group(org_id=org_id, name="Todos", description="Documentos aplicáveis a todo o pessoal")
        db.add(group)
        db.flush()
    return group


def ensure_all_membership(db: Session, user: User):
    group = ensure_all_group(db, user.org_id)
    if group not in user.groups:
        user.groups.append(group)
        return True
    return False


def current_distributed_revisions(db: Session, org_id: int):
    return db.query(DocumentRevision).join(Document, Document.current_revision_id == DocumentRevision.id).filter(
        Document.org_id == org_id, Document.status == "active", DocumentRevision.status == "published",
        DocumentRevision.document_id == Document.id)


def reconcile_document_distribution(db: Session, org_id: int):
    """Somente versões vigentes deste laboratório; sem commit ou alterações em concluídos."""
    db.flush()
    revisions = current_distributed_revisions(db, org_id).all()
    for revision in revisions:
        sync_revision_requirements(db, revision)
    db.flush()
    return len(revisions)


def document_pending_counts(db: Session, org_id: int, uid: int | None = None):
    db.flush()
    revisions = current_distributed_revisions(db, org_id).with_entities(DocumentRevision.id)
    result = []
    for model in (Acknowledgement, TrainingRequirement):
        query = db.query(model).join(User, User.id == model.user_id).filter(
            model.revision_id.in_(revisions), model.status == "pending", User.org_id == org_id,
            User.active.is_(True), User.deleted_at.is_(None))
        if uid is not None:
            query = query.filter(model.user_id == uid)
        result.append(query.count())
    return tuple(result)


def has_individual_distribution(document: Document):
    return any(a.require_ack_override is not None or a.require_training_override is not None
               for a in document.assignments)


def inherited_distribution_flags(document: Document, current):
    # Regras NULL legadas mantêm a exigência vigente por componente.
    # Regras explícitas são aplicadas por destinatário na publicação.
    return (bool(current.requires_ack if current else document.requires_ack_default),
            bool(current.requires_training if current else False))


def publish_revision(db: Session, revision: DocumentRevision, approver: User):
    doc = revision.document
    previous_revision_id = doc.current_revision_id
    for old in doc.revisions:
        if old.id != revision.id and old.status == "published":
            old.status = "obsolete"
            # A nova revisão substitui a anterior: não manter tarefas antigas
            # pendentes, mas preservar as já concluídas como evidência histórica.
            for acknowledgement in old.acknowledgements:
                if acknowledgement.status == "pending":
                    acknowledgement.status = "cancelled"
            for training in old.trainings:
                if training.status == "pending":
                    training.status = "cancelled"
    revision.status = "published"
    revision.approved_by_id = approver.id
    revision.approval_date = datetime.utcnow()
    if not revision.effective_date:
        revision.effective_date = datetime.utcnow().date()
    doc.current_revision_id = revision.id
    doc.status = "active"
    base_date = revision.effective_date or datetime.utcnow().date()
    doc.next_review_date = add_months(base_date, doc.review_interval_months or 12)
    if doc.external:
        doc.external.next_verification = doc.next_review_date
    sync_revision_requirements(db, revision)
    # Calcular o padrão depois de reconciliar as exigências individualizadas.
    doc.requires_ack_default = bool(revision.requires_ack)
    from .competency_cycle import queue_revision_impact
    queue_revision_impact(db,doc,revision,previous_revision_id)

def user_can_access_document(db: Session, user: User, document: Document) -> bool:
    if document.org_id != user.org_id:
        return False
    if user.role in ("master", "manager", "auditor"):
        return True
    # Cadastro cancelado não é distribuído, mesmo que persista atribuição antiga.
    if document.status != "active":
        return False
    direct = any(a.user_id == user.id for a in document.assignments)
    if direct:
        return True
    gids = {g.id for g in user.groups}
    return any(a.group_id in gids for a in document.assignments if a.group_id)


MODULE_CATALOG = [
    {"key":"documents","name":"Controle documental","short":"DOC","description":"Documentos, revisões, distribuição, ciência, treinamento e documentos externos.","implemented":True,"order":10},
    {"key":"records","name":"Gestão de registros","short":"REG","description":"Registros, evidências, retenção e rastreabilidade.","implemented":True,"order":15},
    {"key":"personnel","name":"Pessoal e competências","short":"PES","description":"Equipe, atividades e requisitos de competência (F3.1).","implemented":True,"order":17},
    {"key":"equipment","name":"Equipamentos e calibrações","short":"EQP","description":"Inventário, calibrações, verificações, manutenção e liberação para uso (6.4/6.5).","implemented":True,"order":18},
    {"key":"suppliers","name":"Fornecedores e compras","short":"FOR","description":"Qualificação, compras técnicas, recebimento e reavaliação.","implemented":True,"order":19},
    {"key":"risks","name":"Riscos e oportunidades","short":"RIS","description":"Identificação, avaliação, tratamento e acompanhamento de riscos e oportunidades.","implemented":True,"order":20},
    {"key":"improvement","name":"Melhoria","short":"MEL","description":"Melhorias, pesquisa de satisfação e oportunidades de aperfeiçoamento.","implemented":False,"order":30},
    {"key":"corrective","name":"Não conformidades","short":"AC","description":"Trabalhos não conformes, análise de causas, ações e verificação de eficácia.","implemented":True,"order":40},
    {"key":"audits","name":"Auditorias internas","short":"AUD","description":"Programa, planejamento, execução, constatações e acompanhamento de auditorias.","implemented":False,"order":50},
    {"key":"management_review","name":"Análise crítica pela gerência","short":"ACG","description":"Entradas, decisões, ações e acompanhamento das análises críticas pela gerência.","implemented":False,"order":60},
]

def module_meta(key: str):
    return next((m for m in MODULE_CATALOG if m["key"] == key), None)

def ensure_org_modules(db: Session, org_id: int):
    existing = {m.module_key:m for m in db.query(OrganizationModule).filter_by(org_id=org_id).all()}
    changed = False
    for meta in MODULE_CATALOG:
        if meta["key"] not in existing:
            row = OrganizationModule(org_id=org_id, module_key=meta["key"], enabled=(meta["key"] == "documents"))
            db.add(row); existing[meta["key"]] = row; changed = True
    if changed:
        db.flush()
    return existing

def ensure_user_module_defaults(db: Session, user: User):
    existing = {m.module_key:m for m in db.query(UserModuleAccess).filter_by(user_id=user.id).all()}
    if "documents" not in existing:
        level = "manage" if user.role in ("master","manager") else "view"
        row = UserModuleAccess(user_id=user.id,module_key="documents",access_level=level)
        db.add(row); existing["documents"] = row; db.flush()
    return existing

def organization_module_enabled(db: Session, org_id: int, module_key: str) -> bool:
    rows = ensure_org_modules(db, org_id)
    row = rows.get(module_key)
    return bool(row and row.enabled)

def user_module_level(db: Session, user: User, module_key: str) -> str:
    if not organization_module_enabled(db,user.org_id,module_key):
        return "none"
    if user.role == "master":
        return "manage"
    rows = ensure_user_module_defaults(db,user)
    row = rows.get(module_key)
    if row:
        return row.access_level
    return "none"

def user_has_module(db: Session, user: User, module_key: str, manage: bool=False) -> bool:
    level = user_module_level(db,user,module_key)
    return level == "manage" if manage else level in ("view","manage")

def visible_modules(db: Session, user: User):
    org_rows = ensure_org_modules(db,user.org_id)
    result=[]
    for meta in MODULE_CATALOG:
        if meta["key"] in ("corrective","risks","suppliers") and user.role not in ("master","manager","auditor"):continue
        if not meta["implemented"]:
            continue  # módulos futuros não aparecem em ambientes operacionais
        row=org_rows.get(meta["key"])
        enabled=bool(row and row.enabled)
        level=user_module_level(db,user,meta["key"]) if enabled else "none"
        if enabled and level != "none":
            item=dict(meta); item["access_level"]=level; item["enabled"]=True; result.append(item)
    return result
