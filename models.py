from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, DateTime, Date, Boolean, ForeignKey, Text, Table, UniqueConstraint, CheckConstraint
)
from sqlalchemy.orm import relationship, object_session
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy import select, case, func, and_, or_, exists
from .database import Base

user_groups = Table(
    "user_groups", Base.metadata,
    Column("user_id", ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    Column("group_id", ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
)

class Organization(Base):
    __tablename__ = "organizations"
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    slug = Column(String(80), unique=True, nullable=False)
    primary_color = Column(String(20), default="#1f6b4f")
    secondary_color = Column(String(20), default="#eef6f1")
    logo_path = Column(String(500), nullable=True)
    active = Column(Boolean, default=True, nullable=False)
    commercial_note = Column(Text, nullable=True)
    implementation_status = Column(String(30), default="pilot", nullable=False)
    commercial_status = Column(String(30), default="pilot", nullable=False)
    contract_start = Column(Date, nullable=True)
    support_until = Column(Date, nullable=True)
    deployed_version = Column(String(40), nullable=True)
    technical_note = Column(Text, nullable=True)
    cloud_provider = Column(String(40), default="local", nullable=False)
    cloud_ownership = Column(String(30), default="client", nullable=False)
    cloud_status = Column(String(30), default="not_configured", nullable=False)
    cloud_account = Column(String(255), nullable=True)
    cloud_drive_id = Column(String(255), nullable=True)
    cloud_root_folder_id = Column(String(255), nullable=True)
    cloud_note = Column(Text, nullable=True)
    google_oauth_token = Column(Text, nullable=True)
    google_connected_at = Column(DateTime, nullable=True)
    google_last_test_at = Column(DateTime, nullable=True)
    google_last_error = Column(Text, nullable=True)
    cloud_structure_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    users = relationship("User", back_populates="organization", cascade="all, delete-orphan")

class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    email = Column(String(255), nullable=False)
    password_hash = Column(String(500), nullable=False)
    role = Column(String(30), default="user", nullable=False)  # master, manager, user, auditor
    active = Column(Boolean, default=True, nullable=False)
    deleted_at = Column(DateTime, nullable=True)
    password_changed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    organization = relationship("Organization", back_populates="users")
    groups = relationship("Group", secondary=user_groups, back_populates="users")
    __table_args__ = (UniqueConstraint("org_id", "email", name="uq_user_org_email"),)

class Group(Base):
    __tablename__ = "groups"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(160), nullable=False)
    description = Column(Text, nullable=True)
    users = relationship("User", secondary=user_groups, back_populates="groups")
    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_group_org_name"),)

class Document(Base):
    __tablename__ = "documents"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    code = Column(String(80), nullable=False)
    title = Column(String(300), nullable=False)
    doc_type = Column(String(50), nullable=False, default="Procedimento")
    area = Column(String(120), nullable=True)
    status = Column(String(30), default="active", nullable=False)
    review_interval_months = Column(Integer, default=12, nullable=False)
    next_review_date = Column(Date, nullable=True)
    requires_ack_default = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    current_revision_id = Column(Integer, ForeignKey("document_revisions.id", use_alter=True), nullable=True)
    revisions = relationship("DocumentRevision", foreign_keys="DocumentRevision.document_id", back_populates="document", cascade="all, delete-orphan")
    assignments = relationship("DocumentAssignment", back_populates="document", cascade="all, delete-orphan")
    external = relationship("ExternalReference", back_populates="document", uselist=False, cascade="all, delete-orphan")
    __table_args__ = (UniqueConstraint("org_id", "code", name="uq_document_org_code"),)

    @hybrid_property
    def analysis_due(self):
        """Prazo operacional único. Metadados legados não são sobrescritos na leitura."""
        if self.status != 'active':
            return None
        if not self.external:
            return self.next_review_date if self.current_revision_id else None
        session = object_session(self)
        if session is None:
            return self.external.next_verification
        return session.query(Document.analysis_due).filter(Document.id == self.id).scalar()

    @analysis_due.expression
    def analysis_due(cls):
        ref_date = select(ExternalReference.next_verification).where(
            ExternalReference.document_id == cls.id).correlate(cls).scalar_subquery()
        ref_last = select(ExternalReference.last_verified).where(
            ExternalReference.document_id == cls.id).correlate(cls).scalar_subquery()
        ref_exists = exists(select(ExternalReference.id).where(
            ExternalReference.document_id == cls.id).correlate(cls))
        review = select(DocumentReview.reviewed_at).where(
            DocumentReview.document_id == cls.id).order_by(
            DocumentReview.reviewed_at.desc(), DocumentReview.id.desc()).limit(1).correlate(cls).scalar_subquery()
        review_due = select(DocumentReview.next_review_date).where(
            DocumentReview.document_id == cls.id).order_by(
            DocumentReview.reviewed_at.desc(), DocumentReview.id.desc()).limit(1).correlate(cls).scalar_subquery()
        # Nos cadastros antigos, a última verificação só tinha data. O evento de
        # auditoria resolve a ordem de duas ações registradas no mesmo dia.
        ext_event = select(AuditLog.created_at).where(
            AuditLog.org_id == cls.org_id, AuditLog.entity_type == 'document',
            AuditLog.entity_id == cls.id, AuditLog.action.in_((
                'Atualidade externa conferida sem publicação',
                'Referência externa publicada explicitamente'))).order_by(
            AuditLog.created_at.desc(), AuditLog.id.desc()).limit(1).correlate(cls).scalar_subquery()
        review_is_latest = and_(review.isnot(None),
            or_(ref_last.is_(None), func.date(review) >= ref_last),
            or_(ext_event.is_(None), review >= ext_event))
        return case((cls.status != 'active', None),
            (ref_exists, case((review_is_latest,
                func.coalesce(review_due, cls.next_review_date, ref_date)), else_=ref_date)),
            (cls.current_revision_id.isnot(None), cls.next_review_date), else_=None)

class DocumentRevision(Base):
    __tablename__ = "document_revisions"
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    revision = Column(String(30), nullable=False)
    status = Column(String(30), default="draft", nullable=False)  # draft, pending, published, obsolete
    file_path = Column(String(500), nullable=True)
    change_summary = Column(Text, nullable=True)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    approved_by_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    assigned_approver_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    approval_date = Column(DateTime, nullable=True)
    effective_date = Column(Date, nullable=True)
    requires_ack = Column(Boolean, default=True, nullable=False)
    requires_training = Column(Boolean, default=False, nullable=False)
    document = relationship("Document", foreign_keys=[document_id], back_populates="revisions")
    created_by = relationship("User", foreign_keys=[created_by_id])
    approved_by = relationship("User", foreign_keys=[approved_by_id])
    assigned_approver = relationship("User", foreign_keys=[assigned_approver_id])
    acknowledgements = relationship("Acknowledgement", back_populates="revision", cascade="all, delete-orphan")
    trainings = relationship("TrainingRequirement", back_populates="revision", cascade="all, delete-orphan")
    __table_args__ = (UniqueConstraint("document_id", "revision", name="uq_revision_document"),)


class DocumentReview(Base):
    __tablename__ = "document_reviews"
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    reviewed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    outcome = Column(String(40), nullable=False, default="maintained")  # maintained, revision_required, cancelled
    next_review_date = Column(Date, nullable=True)
    notes = Column(Text, nullable=True)
    document = relationship("Document")
    user = relationship("User")

class DocumentCancellation(Base):
    """Evento permanente de cancelamento da aplicação de um documento.

    Mantém a última revisão e seu histórico associados ao cadastro. O motivo
    e a identidade do gestor que realizou o cancelamento permanecem auditáveis.
    """
    __tablename__ = "document_cancellations"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey("documents.id"), nullable=False, unique=True, index=True)
    last_revision_id = Column(Integer, ForeignKey("document_revisions.id"), nullable=True)
    authorized_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    cancelled_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    reason = Column(Text, nullable=False)
    open_copies_on_cancellation = Column(Integer, default=0, nullable=False)
    drive_disposition = Column(String(80), nullable=False, default="sem arquivo vinculado")
    related_documents_note = Column(Text, nullable=True)
    authorized_by = relationship("User")
    last_revision = relationship("DocumentRevision")


class DocumentAssignment(Base):
    __tablename__ = "document_assignments"
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"), nullable=True)
    access_level = Column(String(20), default="read", nullable=False)
    require_ack_override = Column(Boolean, nullable=True)  # NULL: política legada da revisão
    require_training_override = Column(Boolean, nullable=True)
    assigned_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    document = relationship("Document", back_populates="assignments")
    user = relationship("User")
    group = relationship("Group")

class Acknowledgement(Base):
    __tablename__ = "acknowledgements"
    id = Column(Integer, primary_key=True)
    revision_id = Column(Integer, ForeignKey("document_revisions.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(20), default="pending", nullable=False)
    assigned_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    acknowledged_at = Column(DateTime, nullable=True)
    revision = relationship("DocumentRevision", back_populates="acknowledgements")
    user = relationship("User")
    __table_args__ = (UniqueConstraint("revision_id", "user_id", name="uq_ack_revision_user"),)

class TrainingRequirement(Base):
    __tablename__ = "training_requirements"
    id = Column(Integer, primary_key=True)
    revision_id = Column(Integer, ForeignKey("document_revisions.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(20), default="pending", nullable=False)
    assigned_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    completed_at = Column(DateTime, nullable=True)
    evidence = Column(Text, nullable=True)
    revision = relationship("DocumentRevision", back_populates="trainings")
    user = relationship("User")
    __table_args__ = (UniqueConstraint("revision_id", "user_id", name="uq_training_revision_user"),)

class ExternalReference(Base):
    __tablename__ = "external_references"
    id = Column(Integer, primary_key=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, unique=True)
    issuing_body = Column(String(200), nullable=True)
    source_url = Column(String(1000), nullable=True)
    edition = Column(String(100), nullable=True)
    last_verified = Column(Date, nullable=True)
    next_verification = Column(Date, nullable=True)
    impact_assessment = Column(Text, nullable=True)
    document = relationship("Document", back_populates="external")

class ControlledCopy(Base):
    __tablename__ = "controlled_copies"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    revision_id = Column(Integer, ForeignKey("document_revisions.id", ondelete="CASCADE"), nullable=False)
    copy_number = Column(String(50), nullable=False)
    recipient = Column(String(200), nullable=False)
    location = Column(String(300), nullable=True)
    issued_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    returned_at = Column(DateTime, nullable=True)
    disposition = Column(String(100), nullable=True)
    status = Column(String(20), default="open", nullable=False)
    revision = relationship("DocumentRevision")

class AuditLog(Base):
    __tablename__ = "audit_logs"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    action = Column(String(120), nullable=False)
    entity_type = Column(String(80), nullable=True)
    entity_id = Column(Integer, nullable=True)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    user = relationship("User")


class OrganizationModule(Base):
    __tablename__ = "organization_modules"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    module_key = Column(String(80), nullable=False)
    enabled = Column(Boolean, default=False, nullable=False)
    commercial_note = Column(String(200), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("org_id", "module_key", name="uq_org_module"),)

class UserModuleAccess(Base):
    __tablename__ = "user_module_access"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    module_key = Column(String(80), nullable=False)
    access_level = Column(String(20), default="none", nullable=False)  # none, view, manage
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("user_id", "module_key", name="uq_user_module"),)


class PlatformAdmin(Base):
    """Conta global da DankeN, fora do escopo de qualquer cliente.

    A senha é armazenada somente como hash. O sistema nunca consegue exibir
    a senha atual; o administrador global pode redefini-la.
    """
    __tablename__ = "platform_admins"
    id = Column(Integer, primary_key=True)
    name = Column(String(200), nullable=False)
    email = Column(String(255), nullable=False, unique=True)
    password_hash = Column(String(500), nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    password_changed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_login_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PlatformAuditLog(Base):
    __tablename__ = "platform_audit_logs"
    id = Column(Integer, primary_key=True)
    platform_admin_id = Column(Integer, ForeignKey("platform_admins.id"), nullable=True, index=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=True, index=True)
    target_user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    action = Column(String(160), nullable=False)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    platform_admin = relationship("PlatformAdmin")
    organization = relationship("Organization")
    target_user = relationship("User")




class DocumentFileLink(Base):
    """Vínculo do cadastro documental com o arquivo oficial em um provedor externo.

    No piloto v0.7 o provedor é Google Drive, mas a estrutura foi deixada genérica
    para permitir OneDrive/SharePoint no futuro. O vínculo pode apontar para uma
    revisão específica (documentos internos) ou diretamente para o documento
    (documentos externos sem revisão interna no legado).
    """
    __tablename__ = "document_file_links"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    revision_id = Column(Integer, ForeignKey("document_revisions.id", ondelete="CASCADE"), nullable=True, index=True)
    provider = Column(String(40), default="google_drive", nullable=False)
    provider_file_id = Column(String(255), nullable=False, index=True)
    file_name = Column(String(500), nullable=False)
    mime_type = Column(String(200), nullable=True)
    parent_id = Column(String(255), nullable=True)
    web_view_link = Column(String(1200), nullable=True)
    md5_checksum = Column(String(128), nullable=True)
    size_bytes = Column(Integer, nullable=True)
    source = Column(String(30), default="existing", nullable=False)  # existing, upload
    linked_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    linked_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    note = Column(Text, nullable=True)
    document = relationship("Document")
    revision = relationship("DocumentRevision")
    linked_by = relationship("User")

class DocumentImportBatch(Base):
    __tablename__ = "document_import_batches"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    uploaded_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    source_name = Column(String(300), nullable=False)
    stored_path = Column(String(800), nullable=False)
    status = Column(String(30), default="preview", nullable=False)  # preview, partial, applied, cancelled
    warnings = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    applied_at = Column(DateTime, nullable=True)
    uploaded_by = relationship("User")
    items = relationship("DocumentImportItem", back_populates="batch", cascade="all, delete-orphan")


class DocumentImportItem(Base):
    __tablename__ = "document_import_items"
    id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, ForeignKey("document_import_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    source_sheet = Column(String(160), nullable=False)
    source_row = Column(Integer, nullable=False)
    kind = Column(String(20), nullable=False)  # internal, external
    code = Column(String(100), nullable=False)
    title = Column(String(500), nullable=False)
    doc_type = Column(String(80), nullable=False)
    revision = Column(String(80), nullable=True)
    review_date = Column(Date, nullable=True)
    status = Column(String(30), default="active", nullable=False)
    notes = Column(Text, nullable=True)
    area = Column(String(160), nullable=True)
    copy_count = Column(Integer, default=0, nullable=False)
    indexation = Column(String(500), nullable=True)
    format = Column(String(120), nullable=True)
    storage_sector = Column(String(300), nullable=True)
    storage_location = Column(Text, nullable=True)
    retention = Column(String(300), nullable=True)
    disposition = Column(String(500), nullable=True)
    issuing_body = Column(String(300), nullable=True)
    source_url = Column(String(1200), nullable=True)
    edition = Column(String(200), nullable=True)
    last_verified = Column(Date, nullable=True)
    legacy_access = Column(Text, nullable=True)
    suggested_groups = Column(Text, nullable=True)
    issues = Column(Text, nullable=True)
    import_action = Column(String(30), default="create", nullable=False)  # create, skip_duplicate, applied
    duplicate_document_id = Column(Integer, ForeignKey("documents.id"), nullable=True)
    created_document_id = Column(Integer, ForeignKey("documents.id"), nullable=True)
    batch = relationship("DocumentImportBatch", back_populates="items")

class StagedDriveReview(Base):
    """Decisao humana sobre um arquivo da area de entrada; unica por empresa/arquivo."""
    __tablename__ = 'staged_drive_reviews'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False, index=True)
    source_file_id = Column(String(255), nullable=False)
    source_file_name = Column(String(500), nullable=False)
    decision = Column(String(30), nullable=False)  # linked / deferred
    document_id = Column(Integer, ForeignKey('documents.id'), nullable=True)
    destination_file_id = Column(String(255), nullable=True)
    reviewed_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    reviewed_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    note = Column(Text, nullable=True)
    __table_args__ = (UniqueConstraint('org_id', 'source_file_id', name='uq_stage_org_file'),)


# F2.1: núcleo de registros, com isolamento por organização e histórico imutável.
class EvidenceRecord(Base):
    __tablename__ = "evidence_records"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    code = Column(String(100), nullable=False)
    title = Column(String(300), nullable=False)
    category = Column(String(40), nullable=False)
    event_date = Column(Date, nullable=False)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    origin_document_id = Column(Integer, ForeignKey("documents.id"), nullable=True)
    origin_revision_id = Column(Integer, ForeignKey("document_revisions.id"), nullable=True)
    retention_until = Column(Date, nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (UniqueConstraint("org_id", "code", name="uq_evidence_record_org_code"),)

class EvidenceAttachment(Base):
    __tablename__ = "evidence_attachments"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey("evidence_records.id"), nullable=False, index=True)
    original_name = Column(String(255), nullable=False)
    relative_path = Column(String(500), nullable=False)
    mime_type = Column(String(120), nullable=False)
    size_bytes = Column(Integer, nullable=False)
    sha256 = Column(String(64), nullable=False)
    uploaded_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

# Substituicao controlada F2.6: relacionamento permanente entre versoes de anexo.
# Nao remove ou edita EvidenceAttachment antigo; as duas versoes possuem hash proprio.
class EvidenceAttachmentReplacement(Base):
    __tablename__ = 'evidence_attachment_replacements'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, index=True)
    previous_attachment_id = Column(Integer, ForeignKey('evidence_attachments.id'), nullable=False, unique=True)
    replacement_attachment_id = Column(Integer, ForeignKey('evidence_attachments.id'), nullable=False, unique=True)
    changed_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    justification = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class EvidenceEvent(Base):
    __tablename__ = "evidence_events"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey("evidence_records.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(60), nullable=False)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# F2.2: ACL por registro e destinatario, com escopo por organizacao.
# Revogacoes nao apagam atribuicoes; EvidenceEvent guarda o historico.
class EvidencePermission(Base):
    __tablename__ = "evidence_permissions"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey("evidence_records.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    group_id = Column(Integer, ForeignKey("groups.id"), nullable=True)
    granted = Column(Boolean, default=True, nullable=False)
    updated_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (
        CheckConstraint('(user_id IS NOT NULL AND group_id IS NULL) OR '
                        '(user_id IS NULL AND group_id IS NOT NULL)', name='ck_evidence_permission_recipient'),
        UniqueConstraint('record_id', 'user_id', name='uq_evidence_perm_user'),
        UniqueConstraint('record_id', 'group_id', name='uq_evidence_perm_group'),
    )


# F2.3: politicas de retencao configuradas por laboratorio/categoria.
class EvidenceRetentionPolicy(Base):
    __tablename__ = 'evidence_retention_policies'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    category = Column(String(40), nullable=False)
    months = Column(Integer, nullable=False)
    legal_basis = Column(Text, nullable=False)
    updated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (UniqueConstraint('org_id','category',name='uq_evidence_retention_policy'),
                      CheckConstraint('months >= 1 AND months <= 600', name='ck_evidence_retention_months'))

class EvidenceRetentionPolicyEvent(Base):
    __tablename__ = 'evidence_retention_policy_events'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    policy_id = Column(Integer, ForeignKey('evidence_retention_policies.id'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    old_months = Column(Integer, nullable=True)
    new_months = Column(Integer, nullable=False)
    old_basis = Column(Text, nullable=True)
    new_basis = Column(Text, nullable=False)
    justification = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

class EvidenceDispositionReview(Base):
    __tablename__ = 'evidence_disposition_reviews'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, index=True)
    requested_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    requested_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    justification = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, default='pending')  # pending, approved, rejected
    decided_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    decision_reason = Column(Text, nullable=True)
    __table_args__ = (CheckConstraint("status IN ('pending','approved','rejected')", name='ck_evidence_disposition_status'),)


# F2.5: copia verificada no Drive da organizacao; arquivo local retido como contingencia.
# A vinculacao por attachment_id garante que um registro nunca aponte para o Drive de outra empresa.
class EvidenceDriveCopy(Base):
    __tablename__ = 'evidence_drive_copies'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    attachment_id = Column(Integer, ForeignKey('evidence_attachments.id'), nullable=False, unique=True, index=True)
    drive_id = Column(String(255), nullable=False)
    parent_id = Column(String(255), nullable=False)
    file_id = Column(String(255), nullable=False, unique=True)
    md5 = Column(String(32), nullable=False)
    verified_sha256 = Column(String(64), nullable=False)
    synced_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    synced_at = Column(DateTime, default=datetime.utcnow, nullable=False)
