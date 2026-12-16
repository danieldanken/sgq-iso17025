"""SGQIA 0.9.8.45. Eventos coletivos e participacoes independentes.
Legados permanecem nas suas tabelas. Um evento tem uma evidencia comum,
mas a participacao e a conclusao documental sao individuais e auditaveis.
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, Date, DateTime, ForeignKey, UniqueConstraint, Index
from .database import Base

class TrainingEvent(Base):
    __tablename__='sgq_training_events'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    title=Column(String(220),nullable=False)
    event_date=Column(Date,nullable=False)
    instructor=Column(String(200),nullable=False)
    details=Column(Text,nullable=False)
    activity_id=Column(Integer,ForeignKey('lab_competency_activities.id'),nullable=True)
    document_revision_id=Column(Integer,ForeignKey('document_revisions.id'),nullable=True)
    evidence_record_id=Column(Integer,ForeignKey('evidence_records.id'),nullable=False,unique=True)
    created_by_id=Column(Integer,ForeignKey('users.id'),nullable=False)
    created_at=Column(DateTime,nullable=False,default=datetime.utcnow)

class TrainingAttendance(Base):
    __tablename__='sgq_training_attendances'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    event_id=Column(Integer,ForeignKey('sgq_training_events.id'),nullable=False,index=True)
    person_id=Column(Integer,ForeignKey('lab_people.id'),nullable=True,index=True)
    user_id=Column(Integer,ForeignKey('users.id'),nullable=True,index=True)
    requirement_id=Column(Integer,ForeignKey('training_requirements.id'),nullable=True,unique=True)
    recorded_at=Column(DateTime,nullable=False,default=datetime.utcnow)
    __table_args__=(UniqueConstraint('event_id','person_id','user_id',name='uq_sgq_training_event_attendee'),)


class TrainingPlan(Base):
    """Programacao futura; nao representa execucao nem conclusao documental."""
    __tablename__ = 'sgq_training_plans'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    title = Column(String(220), nullable=False)
    planned_on = Column(Date, nullable=False)
    instructor = Column(String(200), nullable=False, default='')
    notes = Column(Text, nullable=False, default='')
    activity_id = Column(Integer, ForeignKey('lab_competency_activities.id'), nullable=True)
    revision_id = Column(Integer, ForeignKey('document_revisions.id'), nullable=True)
    selected_participants = Column(Text, nullable=False, default='[]')
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    completed_event_id = Column(Integer, ForeignKey('sgq_training_events.id'), nullable=True)
    completed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)
    cancel_reason = Column(Text, nullable=True)

class TrainingNote(Base):
    """Adendo de correção contextual: preserva o registro técnico original."""
    __tablename__ = 'sgq_training_notes'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    event_id = Column(Integer, ForeignKey('sgq_training_events.id'), nullable=False, index=True)
    note = Column(Text, nullable=False)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

class TrainingEventScope(Base):
    """Complemento aditivo: as colunas legadas continuam intactas."""
    __tablename__ = 'sgq_training_event_scope'
    event_id = Column(Integer, ForeignKey('sgq_training_events.id'), primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    activity_ids = Column(Text, nullable=False, default='[]')
    revision_ids = Column(Text, nullable=False, default='[]')
    duration_minutes = Column(Integer, nullable=True)
    modality = Column(String(30), nullable=False, default='')
    effectiveness = Column(String(30), nullable=False, default='not_defined')
    effectiveness_note = Column(Text, nullable=False, default='')
    effectiveness_due = Column(Date, nullable=True)

class TrainingPlanScope(Base):
    __tablename__ = 'sgq_training_plan_scope'
    plan_id = Column(Integer, ForeignKey('sgq_training_plans.id'), primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    activity_ids = Column(Text, nullable=False, default='[]')
    revision_ids = Column(Text, nullable=False, default='[]')
    duration_minutes = Column(Integer, nullable=True)
    modality = Column(String(30), nullable=False, default='')

class TrainingRequirementCompletion(Base):
    """Cada baixa aponta para uma participação, não apenas para o evento."""
    __tablename__ = 'sgq_training_requirement_completions'
    requirement_id = Column(Integer, ForeignKey('training_requirements.id'), primary_key=True)
    attendance_id = Column(Integer, ForeignKey('sgq_training_attendances.id'), nullable=False, index=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
