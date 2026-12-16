"""Fase 3.1: pessoas e atividades do laboratorio; nenhuma autorizacao tecnica automatica.

Tabelas novas, independentes do controle de registros. Evidencias formais e
qualificacao/autorizacao serao incorporadas na F3.2 e F3.3.
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, Date, DateTime, Boolean, ForeignKey, UniqueConstraint
from .database import Base

class LaboratoryPerson(Base):
    __tablename__ = "lab_people"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    function = Column(String(160), nullable=False)
    area = Column(String(120), nullable=True)
    relation = Column(String(30), nullable=False, default="employee")  # employee / outsourced / other
    linked_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (UniqueConstraint("org_id", "linked_user_id", name="uq_lab_person_user"),)

class CompetencyActivity(Base):
    __tablename__ = "lab_competency_activities"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    code = Column(String(60), nullable=False)
    title = Column(String(220), nullable=False)
    requirements = Column(Text, nullable=False)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("org_id", "code", name="uq_lab_competency_activity_code"),)

class PersonnelStatusEvent(Base):
    """Historico indelevel de arquivamento e reativacao de pessoas."""
    __tablename__ = "lab_personnel_status_events"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey("lab_people.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(20), nullable=False)  # archived / restored
    reason = Column(Text, nullable=False)
    occurred_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class CompetencyActivityRevision(Base):
    """Requisitos anteriores preservados para auditoria e revisao de autorizacoes."""
    __tablename__ = "lab_competency_activity_revisions"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey("lab_competency_activities.id"), nullable=False, index=True)
    changed_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    changed_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    old_title = Column(String(220), nullable=False)
    new_title = Column(String(220), nullable=False)
    old_requirements = Column(Text, nullable=False)
    new_requirements = Column(Text, nullable=False)
    reason = Column(Text, nullable=False)
    technical_change = Column(Boolean, nullable=False, default=False)


class PersonnelActivityPlan(Base):
    __tablename__ = "lab_personnel_activity_plans"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey("lab_people.id"), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey("lab_competency_activities.id"), nullable=False, index=True)
    active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint("person_id", "activity_id", name="uq_lab_personnel_activity_plan"),)


class PersonnelFunctionTemplate(Base):
    """Modelo facultativo de atividades para uma função; nunca é competência nem autorização."""
    __tablename__ = "lab_personnel_function_templates"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    name = Column(String(160), nullable=False)
    name_key = Column(String(160), nullable=False)
    description = Column(Text, nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    created_by_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    __table_args__ = (UniqueConstraint("org_id", "name_key", name="uq_personnel_function_template_name"),)

class PersonnelFunctionActivity(Base):
    __tablename__ = "lab_personnel_function_activities"
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey("organizations.id"), nullable=False, index=True)
    template_id = Column(Integer, ForeignKey("lab_personnel_function_templates.id"), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey("lab_competency_activities.id"), nullable=False)
    __table_args__ = (UniqueConstraint("template_id", "activity_id", name="uq_personnel_function_activity"),)


class PersonnelQualification(Base):
    """Evidência cadastral individual; jamais concede competência ou autorização."""
    __tablename__ = 'lab_personnel_qualifications'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    category = Column(String(30), nullable=False)
    title = Column(String(220), nullable=False)
    issuer = Column(String(220), nullable=True)
    issued_on = Column(Date, nullable=True)
    expires_on = Column(Date, nullable=True)
    reference = Column(Text, nullable=True)
    evidence_record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=True)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    withdrawn_at = Column(DateTime, nullable=True)
    withdrawn_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    withdrawal_reason = Column(Text, nullable=True)

class PersonnelFunctionSpec(Base):
    """Append-only general competency requirements and responsibilities."""
    __tablename__ = 'lab_personnel_function_specs'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False, index=True)
    requirements = Column(Text, nullable=False, default='')
    responsibilities = Column(Text, nullable=False, default='')
    changed_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    changed_at = Column(DateTime, nullable=False, default=datetime.utcnow)

class PersonnelFunctionMembership(Base):
    __tablename__ = 'lab_personnel_function_memberships'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False, index=True)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    ended_at = Column(DateTime, nullable=True)
    ended_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    # Null permits multiple historical rows, active_key=1 uniquely identifies an active membership.
    active_key = Column(Integer, nullable=True, default=1)
    __table_args__ = (UniqueConstraint('person_id','template_id','active_key',name='uq_person_function_active'),)

class PersonnelActivityDocument(Base):
    __tablename__ = 'lab_personnel_activity_documents'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey('documents.id'), nullable=False)
    __table_args__ = (UniqueConstraint('activity_id','document_id',name='uq_personnel_activity_document'),)

class PersonnelMonitoringPolicy(Base):
    __tablename__ = 'lab_personnel_monitoring_policies'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    rule = Column(Text, nullable=False)
    changed_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    changed_at = Column(DateTime, nullable=False, default=datetime.utcnow)

class PersonnelFunctionEvaluator(Base):
    """Formal scoped evaluator; historical designations retained, no authorization grant."""
    __tablename__ = 'lab_personnel_function_evaluators'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    designated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    designated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    ended_at = Column(DateTime, nullable=True)
    ended_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    active_key = Column(Integer, nullable=True, default=1)
    __table_args__ = (UniqueConstraint('template_id','active_key',name='uq_function_evaluator_active'),)


class PersonnelFunctionResponsible(Base):
    __tablename__ = 'lab_personnel_function_responsibles'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False)
    responsible_template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False)
    designated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    designated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    ended_at = Column(DateTime, nullable=True)
    ended_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    active_key = Column(Integer, nullable=True, default=1)
    __table_args__ = (UniqueConstraint('template_id','active_key',name='uq_function_responsible_active'),)

class PersonnelExcludedEntry(Base):
    """Retain the original public code without reserving it in the operational catalogue."""
    __tablename__ = 'lab_personnel_excluded_entries'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    kind = Column(String(20), nullable=False)
    entity_id = Column(Integer, nullable=False)
    original_code = Column(String(100), nullable=False)
    reason = Column(Text, nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    occurred_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint('kind','entity_id',name='uq_personnel_excluded_entry'),)


class PersonnelFunctionResponsibleMulti(Base):
    """Additional functional evaluators; legacy single designations remain valid."""
    __tablename__ = 'lab_personnel_function_responsibles_multi'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False)
    responsible_template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False)
    designated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    designated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    ended_at = Column(DateTime, nullable=True)
    ended_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    active_key = Column(Integer, nullable=True, default=1)
    __table_args__ = (UniqueConstraint('template_id','responsible_template_id','active_key',name='uq_function_responsible_multi_active'),)
