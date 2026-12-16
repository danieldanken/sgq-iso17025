"""F3.2: responsáveis designados, treinamentos e avaliações, sem autorização técnica automática."""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime, Boolean, Date, ForeignKey, UniqueConstraint
from .database import Base

class PersonnelSupervisor(Base):
    __tablename__ = 'lab_personnel_supervisors'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    can_assess = Column(Boolean, nullable=False, default=False)
    active = Column(Boolean, nullable=False, default=True)
    designated_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    designated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (UniqueConstraint('person_id','user_id',name='uq_person_supervisor'),)

class PersonnelTraining(Base):
    __tablename__ = 'lab_personnel_trainings'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=True)
    title = Column(String(220), nullable=False)
    instructor = Column(String(200), nullable=False)
    completed_on = Column(Date, nullable=False)
    details = Column(Text, nullable=False)
    recorded_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    evidence_record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

class PersonnelEvaluation(Base):
    __tablename__ = 'lab_personnel_evaluations'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=False)
    evaluated_on = Column(Date, nullable=False)
    method = Column(String(80), nullable=False)
    outcome = Column(String(40), nullable=False)  # demonstrated / development_required
    findings = Column(Text, nullable=False)
    evaluator_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    evidence_record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, unique=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
