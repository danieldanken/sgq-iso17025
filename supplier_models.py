"""Fornecedor por escopo de fornecimento; histórico independente de decisão."""
from datetime import datetime
from sqlalchemy import Column, Integer, String, Text, Date, DateTime, JSON, ForeignKey, UniqueConstraint
from .database import Base

class Supplier(Base):
    __tablename__='sgq_supplier_scopes'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    name=Column(String(220),nullable=False)
    category=Column(String(60),nullable=False)
    scope=Column(Text,nullable=False)
    email=Column(String(254),nullable=False,default='')
    criteria=Column(Text,nullable=False)
    months=Column(Integer,nullable=False,default=12)
    status=Column(String(20),nullable=False,default='pending')
    due=Column(Date,nullable=True)
    version=Column(Integer,nullable=False,default=1)
    __mapper_args__={'version_id_col':version}

class SupplyPurchase(Base):
    __tablename__='sgq_supply_purchases'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    number=Column(Integer,nullable=False)
    state=Column(String(20),nullable=False,default='draft')
    data=Column(JSON,nullable=False)
    version=Column(Integer,nullable=False,default=1)
    __mapper_args__={'version_id_col':version}
    __table_args__=(UniqueConstraint('org_id','number',name='uq_supply_purchase_number'),)

class SupplyEvent(Base):
    __tablename__='sgq_supply_events'
    id=Column(Integer,primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id'),nullable=False,index=True)
    entity=Column(String(20),nullable=False)
    entity_id=Column(Integer,nullable=False,index=True)
    action=Column(String(40),nullable=False)
    snapshot=Column(JSON,nullable=False)
    actor_id=Column(Integer,ForeignKey('users.id'),nullable=False)
    actor_name=Column(String(200),nullable=False)
    created_at=Column(DateTime,nullable=False,default=datetime.utcnow)
