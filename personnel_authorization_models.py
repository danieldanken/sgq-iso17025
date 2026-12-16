"""F3.3: delegacoes formais por atividade e historico de autorizacoes.

Nao misturar competencia avaliada com permissao de executar atividade.
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, Date, DateTime, Boolean, ForeignKey, UniqueConstraint
from .database import Base

class PersonnelAuthorizationAuthority(Base):
    __tablename__ = 'lab_personnel_authorities'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=False)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    designated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    designated_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__=(UniqueConstraint('org_id','activity_id','user_id',name='uq_lab_personnel_authority'),)

class PersonnelTechnicalAuthorization(Base):
    __tablename__ = 'lab_personnel_authorizations'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=False)
    basis_evaluation_id = Column(Integer, ForeignKey('lab_personnel_evaluations.id'), nullable=False)
    issued_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    issued_on = Column(Date, nullable=False)
    expires_on = Column(Date, nullable=True)
    limits = Column(Text, nullable=True)
    requirements_snapshot = Column(Text, nullable=False)
    decision_reason = Column(Text, nullable=False)
    evidence_record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, unique=True)
    status = Column(String(20), default='active', nullable=False)
    withdrawn_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    withdrawn_at = Column(DateTime, nullable=True)
    withdrawal_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PersonnelFunctionAuthority(Base):
    """Explicit activity authority assigned to a function, resolved live at every decision."""
    __tablename__ = 'lab_personnel_function_authorities'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=False)
    template_id = Column(Integer, ForeignKey('lab_personnel_function_templates.id'), nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    designated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    designated_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (UniqueConstraint('org_id','activity_id','template_id',name='uq_personnel_function_authority'),)
