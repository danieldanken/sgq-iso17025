"""Ocorrências e histórico de decisões; cada versão é um retrato imutável."""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Date, DateTime, ForeignKey, JSON, UniqueConstraint
from .database import Base

class CorrectiveCase(Base):
    __tablename__ = 'sgq_corrective_cases'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    number = Column(Integer, nullable=True)  # número público, liberado somente em exclusão de teste
    title = Column(String(220), nullable=False)
    kind = Column(String(20), nullable=False)
    origin = Column(String(30), nullable=False)
    occurred_on = Column(Date, nullable=False)
    created_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    revision = Column(Integer, nullable=False, default=1)
    status = Column(String(30), nullable=False, default='triage')
    __table_args__ = (UniqueConstraint('org_id','number',name='uq_corrective_number'),)

class CorrectiveHistory(Base):
    __tablename__ = 'sgq_corrective_history'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    case_id = Column(Integer, ForeignKey('sgq_corrective_cases.id'), nullable=False, index=True)
    revision = Column(Integer, nullable=False)
    event = Column(String(40), nullable=False)
    snapshot = Column(JSON, nullable=False)
    actor_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    actor_name = Column(String(200), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    __table_args__ = (UniqueConstraint('case_id','revision',name='uq_corrective_revision'),)
