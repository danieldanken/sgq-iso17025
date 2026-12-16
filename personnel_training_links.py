"""SGQIA 0.9.8.40: referencia formal e auditavel de evidencia ja existente.

Nao duplica comprovantes, nao altera TrainingRequirement.status e nao atribui
competencia ou autorizacao tecnica. O vinculo pode ser retirado, nunca apagado.
"""
from datetime import datetime
from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text, text
from fastapi import HTTPException
from .database import Base
from .models import Document, DocumentRevision, EvidenceRecord, TrainingRequirement, User
from .personnel_models import LaboratoryPerson
from .personnel_workflow_models import PersonnelTraining
from .services import user_can_access_document


class DocumentTrainingEvidenceLink(Base):
    __tablename__ = 'lab_document_training_evidence_links'
    id = Column(Integer, primary_key=True)
    org_id = Column(Integer, ForeignKey('organizations.id'), nullable=False, index=True)
    person_id = Column(Integer, ForeignKey('lab_people.id'), nullable=False, index=True)
    requirement_id = Column(Integer, ForeignKey('training_requirements.id'), nullable=False, index=True)
    personnel_training_id = Column(Integer, ForeignKey('lab_personnel_trainings.id'), nullable=False)
    reason = Column(String(700), nullable=False)
    linked_by_id = Column(Integer, ForeignKey('users.id'), nullable=False)
    linked_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    withdrawn_at = Column(DateTime, nullable=True)
    withdrawn_by_id = Column(Integer, ForeignKey('users.id'), nullable=True)
    withdrawal_reason = Column(Text, nullable=True)
    __table_args__ = (
        Index('uq_lab_document_training_link_active_requirement',
              'requirement_id', unique=True, sqlite_where=text('withdrawn_at IS NULL')),
    )


def may_link(db, user, has_module):
    return (user.role in ('master', 'manager')
            and has_module(db,user,'personnel',manage=True)
            and has_module(db,user,'documents',manage=True))


def normalized_reason(raw, label, min_size=12, max_size=700):
    value=(raw or '').strip()
    if not min_size <= len(value) <= max_size:
        raise HTTPException(400, f'{label}: informe entre {min_size} e {max_size} caracteres')
    return value


def get_eligible_requirement(db,user,person,requirement_id):
    result = (db.query(TrainingRequirement, DocumentRevision, Document)
        .join(DocumentRevision, DocumentRevision.id == TrainingRequirement.revision_id)
        .join(Document, Document.id == DocumentRevision.document_id)
        .filter(TrainingRequirement.id == requirement_id,
                TrainingRequirement.user_id == person.linked_user_id,
                TrainingRequirement.status == 'done',
                Document.org_id == user.org_id,
                Document.status == 'active',
                Document.current_revision_id == DocumentRevision.id,
                DocumentRevision.status == 'published',
                DocumentRevision.requires_training.is_(True)).first())
    if not result or not user_can_access_document(db,user,result[2]):
        raise HTTPException(404, 'Exigencia concluida e vigente nao localizada para esta pessoa')
    return result


def create_formal_link(db,user,person,requirement_id,training_id,reason,has_module):
    if not may_link(db,user,has_module):
        raise HTTPException(403,'Necessaria gestao autorizada em Documentos e Pessoal')
    if person.org_id != user.org_id or not person.active or not person.linked_user_id:
        raise HTTPException(403,'Pessoa inativa, sem conta vinculada ou de outro laboratorio')
    if not db.query(User).filter_by(id=person.linked_user_id,org_id=user.org_id).first():
        raise HTTPException(409,'Conta vinculada nao encontrada neste laboratorio')
    get_eligible_requirement(db,user,person,requirement_id)
    training=(db.query(PersonnelTraining).filter_by(id=training_id,org_id=user.org_id,
                                                     person_id=person.id).first())
    if not training:
        raise HTTPException(404,'Capacitacao nao pertence a esta pessoa e laboratorio')
    rec=db.query(EvidenceRecord).filter_by(id=training.evidence_record_id,org_id=user.org_id).first()
    if not rec or rec.category != 'treinamento':
        raise HTTPException(409,'Registro de treinamento sem evidencia rastreavel no laboratorio')
    if db.query(DocumentTrainingEvidenceLink).filter_by(
          org_id=user.org_id,requirement_id=requirement_id,withdrawn_at=None).first():
        raise HTTPException(409,'Esta exigencia ja possui evidencia vinculada. Retire o vinculo anterior antes de substituir.')
    item=DocumentTrainingEvidenceLink(org_id=user.org_id,person_id=person.id,
         requirement_id=requirement_id,personnel_training_id=training.id,
         reason=normalized_reason(reason,'Justificativa de vinculacao'), linked_by_id=user.id)
    db.add(item)
    db.flush()
    return item


def withdraw_formal_link(db,user,person,link_id,reason,has_module):
    if not may_link(db,user,has_module):
        raise HTTPException(403,'Necessaria gestao autorizada em Documentos e Pessoal')
    if person.org_id != user.org_id:
        raise HTTPException(404,'Pessoa nao encontrada no laboratorio')
    link=db.query(DocumentTrainingEvidenceLink).filter_by(
         id=link_id,org_id=user.org_id,person_id=person.id,withdrawn_at=None).first()
    if not link:
        raise HTTPException(404,'Vinculo ativo nao encontrado')
    link.withdrawal_reason=normalized_reason(reason,'Motivo da retirada')
    link.withdrawn_by_id=user.id
    link.withdrawn_at=datetime.utcnow()
    db.flush()
    return link


def training_links_for_requirements(db, org_id, person_id, ids):
    if not ids:return {},{}
    rows=(db.query(DocumentTrainingEvidenceLink,PersonnelTraining,EvidenceRecord)
        .join(PersonnelTraining, PersonnelTraining.id == DocumentTrainingEvidenceLink.personnel_training_id)
        .join(EvidenceRecord,EvidenceRecord.id == PersonnelTraining.evidence_record_id)
        .filter(DocumentTrainingEvidenceLink.org_id==org_id,
                DocumentTrainingEvidenceLink.person_id==person_id,
                DocumentTrainingEvidenceLink.requirement_id.in_(ids),
                PersonnelTraining.org_id==org_id,
                PersonnelTraining.person_id==person_id,
                EvidenceRecord.org_id==org_id)
        .order_by(DocumentTrainingEvidenceLink.id.desc()).all())
    active={};historical={}
    for link,t,rec in rows:
        data={'id':link.id,'requirement_id':link.requirement_id,'training_id':t.id,
              'title':t.title,'completed_on':t.completed_on,'record_id':rec.id,
              'record_code':rec.code,'reason':link.reason,'linked_at':link.linked_at,
              'linked_by_id':link.linked_by_id,'withdrawn_at':link.withdrawn_at,
              'withdrawal_reason':link.withdrawal_reason}
        if link.withdrawn_at is None:
            active.setdefault(link.requirement_id,data)
        else:
            historical.setdefault(link.requirement_id,[]).append(data)
    return active,historical
