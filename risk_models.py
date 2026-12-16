from datetime import datetime
from sqlalchemy import Column,Integer,String,DateTime,ForeignKey,JSON,UniqueConstraint
from .database import Base

class RiskItem(Base):
    __tablename__='sgq_risk_items'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    number=Column(Integer,nullable=True)
    revision=Column(Integer,nullable=False,default=1)
    status=Column(String(20),nullable=False,default='identified')
    __table_args__=(UniqueConstraint('org_id','number',name='uq_risk_number'),)

class RiskHistory(Base):
    __tablename__='sgq_risk_history'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    item_id=Column(Integer,ForeignKey('sgq_risk_items.id'),nullable=False,index=True)
    revision=Column(Integer,nullable=False)
    event=Column(String(30),nullable=False)
    snapshot=Column(JSON,nullable=False)
    actor_id=Column(Integer,ForeignKey('users.id'),nullable=False)
    actor_name=Column(String(200),nullable=False)
    created_at=Column(DateTime,default=datetime.utcnow,nullable=False)
    __table_args__=(UniqueConstraint('item_id','revision',name='uq_risk_revision'),)
