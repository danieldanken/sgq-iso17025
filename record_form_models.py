"""Tabelas aditivas para vincular registros preenchidos a formulários controlados.

Não modifica a estrutura de evidence_records, documents, usuarios ou tabelas de Drive.
"""
from datetime import datetime
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, UniqueConstraint
from .database import Base

class FormRecordSequence(Base):
    __tablename__ = 'sgqia_form_record_sequences'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    document_id = Column(Integer, ForeignKey('documents.id'), nullable=False)
    last_number = Column(Integer, nullable=False, default=0)
    __table_args__ = (UniqueConstraint('org_id', 'document_id', name='uq_form_sequence_org_document'),)

class FormRecordLink(Base):
    __tablename__ = 'sgqia_form_record_links'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, unique=True)
    document_id = Column(Integer, ForeignKey('documents.id'), nullable=False, index=True)
    revision_id = Column(Integer, ForeignKey('document_revisions.id'), nullable=False)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=True, index=True)
    person_type = Column(String(15), nullable=False)  # interno/externo
    person_name = Column(String(200), nullable=False)  # identidade fotografada no ato
    number = Column(Integer, nullable=False)
    document_code_at_creation = Column(String(80), nullable=False)
    revision_at_creation = Column(String(30), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    __table_args__ = (
        UniqueConstraint('org_id','document_id','number',name='uq_form_link_sequence'),
    )


class FormRecordAccountLink(Base):
    """Vínculo com conta interna ainda sem ficha de Pessoal e Competências.

    Não concede permissão de leitura. Esse vínculo não substitui a ACL do registro.
    """
    __tablename__ = 'sgqia_form_record_account_links'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    record_id = Column(Integer, ForeignKey('evidence_records.id'), nullable=False, unique=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
