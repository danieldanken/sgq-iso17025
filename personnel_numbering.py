"""Operational codes are distinct from permanent database identifiers."""
import re
from .models import EvidenceRecord
from .personnel_models import CompetencyActivity, PersonnelExcludedEntry
from .training_center_models import TrainingEvent

def activity_code(db,org_id,document_codes=()):
    # Stable primary reference, retaining the document number. Explicit manual code takes precedence.
    refs=sorted({str(x).strip().upper() for x in document_codes if str(x).strip()})
    prefix=re.sub(r'[^A-Z0-9]+','-',refs[0]).strip('-')[:48] if refs else ''
    stem=(prefix+'-A') if prefix else 'ATV-'
    occupied={c.upper() for c, in db.query(CompetencyActivity.code).filter_by(org_id=org_id).all()}
    n=1
    digits=2 if prefix else 3
    used={int(c[len(stem):]) for c in occupied if c.startswith(stem) and c[len(stem):].isdigit()}
    while n in used:n+=1
    return f'{stem}{n:0{digits}d}'

def training_code(db,org_id):
    codes={c.upper() for c, in db.query(EvidenceRecord.code).filter_by(org_id=org_id).all()}
    # Prefer numbers explicitly released, otherwise continue the existing series.
    released=sorted({x.original_code.upper() for x in db.query(PersonnelExcludedEntry).filter_by(org_id=org_id,kind='training').all() if re.fullmatch(r'PES-TRE-\d+',x.original_code.upper())},key=lambda x:int(x.rsplit('-',1)[1]))
    for code in released:
        if code not in codes:return code
    n=max([int(x.rsplit('-',1)[1]) for x in codes if re.fullmatch(r'PES-TRE-\d+',x)]+[0])+1
    return f'PES-TRE-{n:07d}'

def excluded_training_ids(db,org_id):
    return db.query(PersonnelExcludedEntry.entity_id).filter_by(org_id=org_id,kind='training')
