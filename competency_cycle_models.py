"""Adições .40: política de prazos, decisões documentais e recibos de lote."""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, UniqueConstraint
from .database import Base

class CyclePolicy(Base):
    __tablename__='lab_competency_cycle_policies'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    supervision_months=Column(Integer,nullable=False)
    monitoring_months=Column(Integer,nullable=False)
    recorded_by_id=Column(Integer,ForeignKey('users.id'),nullable=False)
    recorded_at=Column(DateTime,nullable=False,default=datetime.utcnow)

class RevisionImpact(Base):
    __tablename__='lab_competency_revision_impacts'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    revision_id=Column(Integer,ForeignKey('document_revisions.id'),nullable=False)
    activity_id=Column(Integer,ForeignKey('lab_competency_activities.id'),nullable=False)
    state=Column(String(20),nullable=False,default='pending')
    reason=Column(Text,nullable=False,default='')
    decided_by_id=Column(Integer,ForeignKey('users.id'),nullable=True)
    decided_at=Column(DateTime,nullable=True)
    __table_args__=(UniqueConstraint('revision_id','activity_id',name='uq_comp_cycle_impact'),)

class CycleReceipt(Base):
    __tablename__='lab_competency_cycle_receipts'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    token=Column(String(36),nullable=False,unique=True)
    user_id=Column(Integer,ForeignKey('users.id'),nullable=False)
    kind=Column(String(25),nullable=False)
    detail=Column(Text,nullable=False,default='')
    created_at=Column(DateTime,nullable=False,default=datetime.utcnow)
