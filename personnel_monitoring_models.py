"""Acompanhamento aditivo. Não altera avaliações nem autorizações técnicas."""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, Date, DateTime, ForeignKey, UniqueConstraint
from .database import Base

class CompetencyFollowup(Base):
    __tablename__ = 'lab_competency_followups'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=False, index=True)
    kind = Column(String(30), nullable=False)
    event_date = Column(Date, nullable=False)
    responsible_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    recorded_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    method = Column(Text, nullable=False)
    findings = Column(Text, nullable=False, default='')
    outcome = Column(String(30), nullable=False)
    evidence_reference = Column(Text, nullable=False, default='')
    qualification_id = Column(Integer, ForeignKey('lab_personnel_qualifications.id'), nullable=True)
    requirements_snapshot = Column(Text, nullable=False)
    requirement_key = Column(String(30), nullable=True)
    plan_id = Column(Integer, ForeignKey('lab_competency_followups.id'), nullable=True, unique=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

class TrainingEffectivenessReview(Base):
    __tablename__ = 'sgq_training_effectiveness_reviews'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    event_id = Column(Integer, ForeignKey('sgq_training_events.id'), nullable=False, index=True)
    reviewed_on = Column(Date, nullable=False)
    outcome = Column(String(30), nullable=False)
    method = Column(Text, nullable=False)
    findings = Column(Text, nullable=False)
    evidence_reference = Column(Text, nullable=False)
    recorded_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
