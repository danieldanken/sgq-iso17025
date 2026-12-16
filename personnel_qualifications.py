"""Consulta e registro de qualificações; escopo por organização, sem alterações técnicas automáticas."""
from datetime import date, datetime, timedelta
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import or_
from sqlalchemy.orm import Session
from .database import get_db
from .models import User, EvidenceRecord, EvidencePermission, Group, user_groups
from .personnel_models import LaboratoryPerson, PersonnelQualification

CATEGORIES = {'education':'Formação', 'qualification':'Qualificação profissional', 'experience':'Experiência', 'certificate':'Certificado', 'registration':'Registro profissional', 'other':'Outra evidência'}

def status(row, today):
    if row.withdrawn_at:return ('Retirada','retired')
    if not row.expires_on:return ('Sem validade cadastrada','neutral')
    if row.expires_on<today:return ('Vencida','expired')
    if row.expires_on<=today+timedelta(days=30):return ('A vencer em 30 dias','soon')
    return ('Dentro da validade','valid')

def readable_records(db,user,user_has_module):
    q=db.query(EvidenceRecord).filter_by(org_id=user.org_id)
    if not user_has_module(db,user,'records'):return q.filter(False)
    if user.role in ('master','manager','auditor'):return q
    groups=db.query(user_groups.c.group_id).join(Group,Group.id==user_groups.c.group_id).filter(user_groups.c.user_id==user.id,Group.org_id==user.org_id)
    allowed=db.query(EvidencePermission.record_id).filter(EvidencePermission.org_id==user.org_id,EvidencePermission.granted.is_(True),or_(EvidencePermission.user_id==user.id,EvidencePermission.group_id.in_(groups)))
    return q.filter(EvidenceRecord.id.in_(allowed))

def register_qualification_routes(app,require_user,ctx,render,user_has_module,log):
    def access(db,user,pid,write=False):
        if not user_has_module(db,user,'personnel',manage=write):raise HTTPException(403,'Módulo não autorizado')
        p=db.query(LaboratoryPerson).filter_by(id=pid,org_id=user.org_id).first()
        if not p:raise HTTPException(404,'Colaborador não localizado')
        management=user.role in ('master','manager')
        if not management and not (user.role=='user' and p.linked_user_id==user.id and p.active):raise HTTPException(403,'Qualificações restritas à gestão e ao próprio colaborador')
        if write and (not management or not p.active):raise HTTPException(403,'Alteração não autorizada')
        if not p.active and not user_has_module(db,user,'personnel',manage=True):raise HTTPException(404,'Colaborador arquivado')
        return p
    def clean(s,label,maxlen,required=False):
        s=(s or '').strip()
        if (required and not s) or len(s)>maxlen:raise HTTPException(400,f'{label}: preenchimento inválido')
        return s or None
    def dt(s):
        if not s:return None
        try:return date.fromisoformat(s)
        except ValueError:raise HTTPException(400,'Data inválida')
    @app.get('/personnel/{person_id}/qualifications',response_class=HTMLResponse)
    def qualifications(person_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=access(db,user,person_id);manage=p.active and user.role in ('master','manager') and user_has_module(db,user,'personnel',manage=True)
        rows=db.query(PersonnelQualification).filter_by(org_id=user.org_id,person_id=p.id).order_by(PersonnelQualification.created_at.desc(),PersonnelQualification.id.desc()).all()
        # Only disclose record code/title if the user can independently access the record.
        ids={q.evidence_record_id for q in rows if q.evidence_record_id}
        records={r.id:r for r in readable_records(db,user,user_has_module).filter(EvidenceRecord.id.in_(ids)).all()} if ids else {}
        today=date.today(); statuses={q.id:status(q,today) for q in rows}
        counts={k:sum(1 for _,s in statuses.values() if s==k) for k in ('expired','soon','valid','neutral','retired')}
        return render('personnel_qualifications.html',ctx(request,db,p=p,rows=rows,can_manage=manage,categories=CATEGORIES,statuses=statuses,counts=counts,records=records,mode=request.query_params.get('action','list'),people_names={u.id:u.name for u in db.query(User).filter_by(org_id=user.org_id).all()}))
    @app.post('/personnel/{person_id}/qualifications')
    def create(person_id:int,request:Request,category:str=Form(...),title:str=Form(...),issuer:str=Form(''),issued_on:str=Form(''),expires_on:str=Form(''),reference:str=Form(''),record_code:str=Form(''),db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=access(db,user,person_id,True)
        if category not in CATEGORIES:raise HTTPException(400,'Categoria inválida')
        title=clean(title,'Título',220,True);issuer=clean(issuer,'Instituição',220);reference=clean(reference,'Referência',2000);code=clean(record_code,'Código de registro',100)
        issued,expires=dt(issued_on),dt(expires_on)
        if issued and issued>date.today():raise HTTPException(400,'Data de emissão futura')
        if issued and expires and expires<issued:raise HTTPException(400,'Validade anterior à emissão')
        rec=None
        if code:
            rec=readable_records(db,user,user_has_module).filter(EvidenceRecord.code==code).first()
            if not rec:raise HTTPException(400,'Registro não localizado ou indisponível')
        if not reference and not rec:raise HTTPException(400,'Informe a referência da evidência ou o código de um registro existente')
        q=PersonnelQualification(org_id=user.org_id,person_id=p.id,category=category,title=title,issuer=issuer,issued_on=issued,expires_on=expires,reference=reference,evidence_record_id=rec.id if rec else None,created_by_id=user.id)
        db.add(q);db.flush();log(db,user.org_id,user.id,'Qualificação registrada','personnel_qualification',q.id,f'Colaborador {p.id}; categoria {category}');db.commit()
        return RedirectResponse(f'/personnel/{p.id}/qualifications',303)
    @app.post('/personnel/{person_id}/qualifications/{qualification_id}/withdraw')
    def withdraw(person_id:int,qualification_id:int,request:Request,reason:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
        p=access(db,user,person_id,True);reason=clean(reason,'Motivo',1000,True)
        if len(reason)<8:raise HTTPException(400,'Informe motivo com ao menos 8 caracteres')
        q=db.query(PersonnelQualification).filter_by(id=qualification_id,org_id=user.org_id,person_id=p.id).first()
        if not q:raise HTTPException(404,'Qualificação não localizada')
        if q.withdrawn_at:raise HTTPException(409,'Qualificação já retirada')
        # Guard against concurrent withdrawals overwriting the original decision.
        n=db.query(PersonnelQualification).filter_by(id=q.id,org_id=user.org_id,person_id=p.id,withdrawn_at=None).update({'withdrawn_at':datetime.utcnow(),'withdrawn_by_id':user.id,'withdrawal_reason':reason},synchronize_session=False)
        if n!=1:db.rollback();raise HTTPException(409,'Qualificação já retirada')
        log(db,user.org_id,user.id,'Qualificação retirada','personnel_qualification',q.id,reason);db.commit()
        return RedirectResponse(f'/personnel/{p.id}/qualifications',303)
