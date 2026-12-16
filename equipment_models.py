"""Inventario e historico metrologico por laboratorio. Versao 0.9.8.49.

Os registros historicos sao append-only; as decisoes de liberacao nao substituem
calibracao, verificacao ou avaliacao tecnica da adequacao ao uso.
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, Date, Boolean, ForeignKey, Text, UniqueConstraint
from .database import Base


class LaboratoryEquipment(Base):
    __tablename__ = 'lab_equipment'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    code = Column(String(80), nullable=False)
    name = Column(String(220), nullable=False)
    category = Column(String(100), nullable=True)
    manufacturer = Column(String(140), nullable=True)
    model = Column(String(140), nullable=True)
    serial = Column(String(140), nullable=True)
    location = Column(String(150), nullable=True)
    calibration_required = Column(Boolean, nullable=False, default=False)
    verification_required = Column(Boolean, nullable=False, default=False)
    technical_note = Column(Text, nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    deleted_at = Column(DateTime, nullable=True)
    deleted_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    deleted_code = Column(String(80), nullable=True)
    deletion_reason = Column(Text, nullable=True)

    @property
    def display_code(self):
        return self.deleted_code if self.deleted_at is not None else self.code

    __table_args__ = (UniqueConstraint('org_id', 'code', name='uq_equipment_org_code'),)


class EquipmentEvent(Base):
    """Evento historico sem exclusao nem atualizacao de conteudo."""
    __tablename__ = 'lab_equipment_events'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    kind = Column(String(24), nullable=False)  # calibration, check, maintenance, occurrence
    performed_on = Column(Date, nullable=False)
    outcome = Column(String(15), nullable=False)  # pass, fail, info
    reference = Column(String(180), nullable=True)
    provider = Column(String(180), nullable=True)
    next_due = Column(Date, nullable=True)
    note = Column(Text, nullable=True)
    stored_file = Column(String(500), nullable=True)
    original_filename = Column(String(180), nullable=True)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EquipmentDecision(Base):
    """Decisao de situacao de uso; historico integral preservado."""
    __tablename__ = 'lab_equipment_decisions'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    decision = Column(String(12), nullable=False)  # release / block
    reason = Column(Text, nullable=False)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EquipmentEventAmendment(Base):
    """Retificacao/anulacao sem apagar o evento original (auditoria integral)."""
    __tablename__ = 'lab_equipment_amendments'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    event_id = Column(Integer, ForeignKey('lab_equipment_events.id'), nullable=False, index=True)
    action = Column(String(12), nullable=False)  # correct / void
    performed_on = Column(Date, nullable=False)
    outcome = Column(String(15), nullable=False)
    reference = Column(String(180), nullable=True)
    provider = Column(String(180), nullable=True)
    next_due = Column(Date, nullable=True)
    note = Column(Text, nullable=True)
    justification = Column(Text, nullable=False)
    changed_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EquipmentEvidenceLink(Base):
    """Ligacao 1:1 do evento a um registro oficial da Gestao de Registros."""
    __tablename__ = 'lab_equipment_evidence_links'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    event_id = Column(Integer, ForeignKey('lab_equipment_events.id'), nullable=False, unique=True)
    record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EquipmentControl(Base):
    """Plano individual: critérios e periodicidade imutáveis; retirada rastreada."""
    __tablename__ = 'lab_equipment_controls'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    title = Column(String(180), nullable=False)
    kind = Column(String(24), nullable=False)
    interval_value = Column(Integer, nullable=False)
    interval_unit = Column(String(10), nullable=False)
    first_due = Column(Date, nullable=False)
    criteria = Column(Text, nullable=False)
    method = Column(Text, nullable=False)
    mandatory = Column(Boolean, nullable=False, default=True)
    replaces_legacy = Column(Boolean, nullable=False, default=False)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    retired_at = Column(DateTime, nullable=True)
    retired_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    retirement_reason = Column(Text, nullable=True)


class EquipmentControlEvent(Base):
    """Um evento histórico existente pertence a no máximo um plano."""
    __tablename__ = 'lab_equipment_control_events'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    control_id = Column(Integer, ForeignKey('lab_equipment_controls.id'), nullable=False, index=True)
    event_id = Column(Integer, ForeignKey('lab_equipment_events.id'), nullable=False, unique=True)


class EquipmentProfileRevision(Base):
    """Snapshot append-only de dados técnicos, localização e vínculos documentais."""
    __tablename__ = 'lab_equipment_profile_revisions'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    snapshot = Column(Text, nullable=False)
    reason = Column(Text, nullable=False)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EquipmentControlReview(Base):
    """Registro de revisão de intervalo, sem apagar ou inventar execuções."""
    __tablename__ = 'lab_equipment_control_reviews'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    equipment_id = Column(Integer, ForeignKey('lab_equipment.id'), nullable=False, index=True)
    control_id = Column(Integer, ForeignKey('lab_equipment_controls.id'), nullable=False, index=True)
    decision = Column(String(16), nullable=False)
    reason = Column(Text, nullable=False)
    new_control_id = Column(Integer, ForeignKey('lab_equipment_controls.id'), nullable=True)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
