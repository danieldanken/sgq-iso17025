"""Registro unificado de análise de adequação e atualidade documental."""
from datetime import date
from fastapi import HTTPException
from .models import DocumentReview
from .services import add_months, log


def register_analysis(db, doc, user, outcome, next_date=None, notes=''):
    if doc.status != 'active':
        raise HTTPException(409, 'Documento não está ativo.')
    if outcome not in ('maintained', 'revision_required'):
        raise HTTPException(400, 'Resultado de análise inválido.')
    if doc.external:
        if not (doc.external.edition or '').strip():
            raise HTTPException(422, 'Identifique a edição adotada antes de analisar sua atualidade.')
    elif not doc.current_revision_id:
        raise HTTPException(409, 'Publique a revisão antes de registrar sua adequação.')
    today = date.today()
    if next_date and next_date < today:
        raise HTTPException(422, 'A próxima análise não pode ser anterior à data de hoje.')
    if len(notes or '') > 5000:
        raise HTTPException(422, 'Observações acima de 5.000 caracteres.')
    if next_date is None:
        if outcome == 'maintained':
            next_date = add_months(today, doc.review_interval_months or 12)
        else:
            # Uma nova revisão necessária não deve ser tratada como concluída.
            next_date = min(doc.analysis_due or today, today)
    db.add(DocumentReview(document_id=doc.id, user_id=user.id,
        outcome=outcome, next_review_date=next_date, notes=(notes or '').strip()))
    doc.next_review_date = next_date
    if doc.external:
        doc.external.last_verified = today
        doc.external.next_verification = next_date
        if notes and notes.strip():
            doc.external.impact_assessment = notes.strip()
        # Colunas históricas mantidas sincronizadas por compatibilidade.
    log(db,doc.org_id,user.id,'Análise crítica registrada','document',doc.id,
        f'{doc.code}: {outcome}; próxima={next_date}; edição={doc.external.edition if doc.external else ""}')
    return next_date
