"""Fluxo de 7.10 e 8.7. Nenhuma decisão desta área libera automaticamente equipamento/ensaio."""
from copy import deepcopy
from datetime import date, timedelta
from collections import Counter
from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
import json
from .database import get_db
from .models import User, EvidenceRecord
from .equipment_models import LaboratoryEquipment
from .corrective_models import CorrectiveCase as Case, CorrectiveHistory as History
from .services import user_has_module
from .ai_guided import parse_draft

STAGES={'triage':'Contenção e avaliação de impacto','decision':'Decisão sobre ação corretiva','cause':'Análise de causas','plan':'Plano de ações','effectiveness':'Verificação de eficácia','closure':'Decisão de encerramento','closed':'Encerrada'}
KINDS={'work':'Trabalho não conforme','system':'Não conformidade do SGQ'}
ORIGINS={'equipment':'Equipamentos','audit':'Auditoria','document':'Documentos','customer':'Cliente / reclamação','validity':'Validade dos resultados','personnel':'Pessoal','internal':'Processo interno','other':'Outros'}

def history_latest(db,case):
    return db.query(History).filter_by(org_id=case.org_id,case_id=case.id,revision=case.revision).one()

def get_cases(db,oid):
    return db.query(Case).filter_by(org_id=oid).filter(~Case.status.in_(['deleted','cancelled'])).order_by(Case.id.desc()).all()

def deadlines(s, status):
    if status=='closed':return []
    d=[a['due'] for a in s.get('actions',[]) if not a.get('completion')]
    if status=='effectiveness' and s.get('eff_due'):d.append(s['eff_due'])
    if status in ('triage','decision','cause','plan','closure') and s.get('case_due'):d.append(s['case_due'])
    return [date.fromisoformat(x) for x in d]

def case_rows(db,oid):
    result=[]
    for c in get_cases(db,oid):
        s=history_latest(db,c).snapshot
        due=deadlines(s,c.status)
        result.append(dict(case=c,s=s,due=min(due) if due else None,overdue=any(d<date.today() for d in due)))
    return result

def dashboard_tasks(db,user,task,my,team):
    if user.role not in ('master','manager') or not user_has_module(db,user,'corrective',manage=True):return
    rows=case_rows(db,user.org_id)
    for r in rows:
        c,s=r['case'],r['s']
        if c.status=='closed':continue
        if s['owner_id']==user.id:
            task(my,'Tratar ocorrência NC-%05d'%c.number,c.title,f'/corrective/{c.id}','Não conformidades',urgent=r['overdue'])
        elif r['overdue']:
            task(team,'Ocorrência em atraso NC-%05d'%c.number,c.title,f'/corrective/{c.id}','Não conformidades',urgent=True)
        for a in s.get('actions',[]):
            if not a.get('completion') and a['owner_id']==user.id and s['owner_id']!=user.id:
                task(my,'Executar ação NC-%05d'%c.number,a['title'],f'/corrective/{c.id}','Não conformidades',urgent=date.fromisoformat(a['due'])<date.today())

def register_corrective_routes(app,require_user,ctx,render,user_has_module,log):
    def permission(db,u,manage=False):
        if u.role not in (('master','manager') if manage else ('master','manager','auditor')) or not user_has_module(db,u,'corrective',manage=manage):raise HTTPException(403,'Acesso não autorizado a Não conformidades')
    def get_case(db,u,cid):
        c=db.query(Case).filter_by(org_id=u.org_id,id=cid).first()
        if not c or (c.status in ('deleted','cancelled') and u.role!='master'):raise HTTPException(404,'Ocorrência não encontrada')
        return c
    def owners(db,u):
        return [x for x in db.query(User).filter_by(org_id=u.org_id,active=True,deleted_at=None).filter(User.role.in_(['master','manager'])).order_by(User.name).all() if user_has_module(db,x,'corrective',manage=True)]
    def owner(db,u,v):
        try:i=int(v)
        except (ValueError,TypeError):raise HTTPException(400,'Responsável inválido')
        x=next((x for x in owners(db,u) if x.id==i),None)
        if not x:raise HTTPException(400,'Responsável sem permissão neste laboratório')
        return x
    def text(f,key,n=4000,required=True):
        v=str(f.get(key,'')).strip()
        if (required and not v) or len(v)>n:raise HTTPException(400,'Campo inválido ou obrigatório: '+key)
        return v
    def choice(f,key,opts):
        v=text(f,key,40)
        if v not in opts:raise HTTPException(400,'Opção inválida: '+key)
        return v
    def day(f,key,not_future=False):
        try:d=date.fromisoformat(text(f,key,10))
        except ValueError:raise HTTPException(400,'Data inválida: '+key)
        if not_future and d>date.today():raise HTTPException(400,'Data não pode ser futura')
        return d.isoformat()
    def evidence(db,u,f):
        v=text(f,'record_id',20,False)
        if not v:return None
        if not user_has_module(db,u,'records'):raise HTTPException(403,'Sem acesso à Gestão de registros')
        if not v.isdigit():raise HTTPException(400,'Registro inválido')
        r=db.query(EvidenceRecord).filter_by(org_id=u.org_id,id=int(v)).first()
        if not r:raise HTTPException(404,'Registro não encontrado')
        return dict(id=r.id,code=r.code)
    def refs(db,u):
        return db.query(EvidenceRecord).filter_by(org_id=u.org_id).order_by(EvidenceRecord.id.desc()).limit(300).all() if user_has_module(db,u,'records') else []
    def view(req,db,u,**kw):
        return render('corrective_09916.html',ctx(req,db,can_manage=u.role in ('master','manager') and user_has_module(db,u,'corrective',manage=True),stages=STAGES,kinds=KINDS,origins=ORIGINS,**kw))
    @app.get('/corrective',response_class=HTMLResponse)
    def home(request:Request,view_mode:str='list',q:str='',status:str='',origin:str='',db:Session=Depends(get_db),u:User=Depends(require_user)):
        permission(db,u)
        from .risk_module import linked_nc_ids
        linked_risks=linked_nc_ids(db,u.org_id) if u.role=='master' else set()
        rows=case_rows(db,u.org_id); counts=Counter(r['case'].status for r in rows); sources=Counter(r['case'].origin for r in rows)
        visible=[r for r in rows if (not status or (status=='open' and r['case'].status!='closed') or (status=='late' and r['overdue']) or r['case'].status==status) and (not origin or r['case'].origin==origin) and (not q or q.casefold() in (r['case'].title+' NC-%05d'%r['case'].number+' '+r['s']['owner_name']).casefold())]
        if status=='archived':
            if u.role!='master' or view_mode!='list':raise HTTPException(403)
            visible=[dict(case=c,s=history_latest(db,c).snapshot,due=None,overdue=False) for c in db.query(Case).filter_by(org_id=u.org_id).filter(Case.status.in_(['deleted','cancelled'])).order_by(Case.id.desc()).all()]
        if view_mode=='dashboard':
            visible.sort(key=lambda r:(r['case'].status=='closed',not r['overdue'],r['due'] or date.max,-r['case'].id))
        if view_mode=='new':permission(db,u,True)
        if view_mode not in ('list','dashboard','new'):raise HTTPException(400)
        actions=Counter('done' if a.get('completion') else 'late' if date.fromisoformat(a['due'])<date.today() else 'pending' for r in rows for a in r['s']['actions'])
        efficacy=Counter(e['result'] for r in rows for e in r['s'].get('eff_history',[]))
        return view(request,db,u,page=view_mode,linked_risks=linked_risks,rows=visible,counts=counts,sources=sources,actions=actions,efficacy=efficacy,total=len(rows),late=sum(r['overdue'] for r in rows),q=q,status=status,origin=origin,owners=owners(db,u) if view_mode=='new' else [],records=refs(db,u) if view_mode=='new' else [],equipment=db.query(LaboratoryEquipment).filter_by(org_id=u.org_id,deleted_at=None).order_by(LaboratoryEquipment.code).all() if view_mode=='new' and user_has_module(db,u,'equipment') else [])
    @app.post('/corrective')
    async def create(request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        permission(db,u,True);f=await request.form();o=owner(db,u,f.get('owner_id'));kind=choice(f,'kind',KINDS);origin=choice(f,'origin',ORIGINS)
        c=Case(org_id=u.org_id,title=text(f,'title',220),kind=kind,origin=origin,occurred_on=date.fromisoformat(day(f,'occurred_on',True)),created_by_id=u.id)
        eqref=text(f,'equipment_id',20,False);eq=None
        if eqref:
            if not user_has_module(db,u,'equipment'):raise HTTPException(403)
            if not eqref.isdigit():raise HTTPException(400)
            e=db.query(LaboratoryEquipment).filter_by(org_id=u.org_id,id=int(eqref),deleted_at=None).first()
            if not e:raise HTTPException(404)
            if db.query(LaboratoryEquipment).filter_by(id=e.id,org_id=u.org_id,deleted_at=None).update({'id':e.id},synchronize_session=False)!=1:
                db.rollback();raise HTTPException(409,'Equipamento excluído durante o cadastro')
            db.refresh(e)
            eq=dict(id=e.id,code=e.code,name=e.name)
        s=dict(description=text(f,'description'),owner_id=o.id,owner_name=o.name,case_due=day(f,'case_due'),evidence=evidence(db,u,f),equipment=eq,actions=[],cycle=1)
        if f.get('ai_draft'):
            if request.session.get('impersonating'):raise HTTPException(403)
            s['ai_draft']=parse_draft(db,u,str(f.get('ai_draft')))
        used={n for (n,) in db.query(Case.number).filter(Case.org_id==u.org_id,Case.number.isnot(None)).all()}
        released=set()
        for old_case in db.query(Case).filter_by(org_id=u.org_id,status='deleted').all():
            n=history_latest(db,old_case).snapshot.get('maintenance',{}).get('before',{}).get('number')
            if isinstance(n,int) and n>0:released.add(n)
        c.number=min(released-used,default=max(used,default=0)+1)
        try:
            db.add(c);db.flush();s['identity']=identity(c)
            db.add(History(org_id=u.org_id,case_id=c.id,revision=1,event='Registro',snapshot=s,actor_id=u.id,actor_name=u.name));log(db,u.org_id,u.id,'corrective_create','corrective_case',c.id,f'NC-{c.number:05d}');db.commit()
        except IntegrityError:
            db.rollback();raise HTTPException(409,'Numeração utilizada simultaneamente. Reabra o formulário e tente novamente.')
        return RedirectResponse(f'/corrective/{c.id}',303)
    def identity(c):
        return dict(number=c.number,title=c.title,kind=c.kind,origin=c.origin,occurred_on=c.occurred_on.isoformat(),status=c.status)
    @app.post('/corrective/{cid}/maintain')
    async def maintain(cid:int,request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        permission(db,u,True)
        if u.role!='master':raise HTTPException(403,'Restrito ao Master')
        c=get_case(db,u,cid);f=await request.form();old=c.revision
        if c.status in ('deleted','cancelled') or str(old)!=str(f.get('revision')):raise HTTPException(409,'Ficha indisponível ou alterada')
        op=choice(f,'operation',('edit','delete_test','cancel','addendum'));reason=text(f,'reason',2000)
        before=identity(c);s=deepcopy(history_latest(db,c).snapshot);previous=deepcopy(s)
        fields={'revision':old+1};initial=c.status=='triage' and not s.get('triage') and not s.get('actions')
        if op=='edit':
            if not initial:raise HTTPException(409,'Tratamento iniciado: utilize adendo ou cancelamento justificado.')
            fields.update(title=text(f,'title',220),kind=choice(f,'kind',KINDS),origin=choice(f,'origin',ORIGINS),occurred_on=date.fromisoformat(day(f,'occurred_on',True)))
            o=owner(db,u,f.get('owner_id'));s.update(description=text(f,'description'),owner_id=o.id,owner_name=o.name,case_due=day(f,'case_due'))
            if s.get('ai_draft'):s['ai_draft']['stale']=True
        elif op=='delete_test':
            if not initial or f.get('confirm')!='TESTE':raise HTTPException(409,'Somente lançamento inicial de teste, sem tratamento, pode liberar a numeração. Confirme TESTE.')
            from .risk_module import linked_nc_ids
            if cid in linked_nc_ids(db,u.org_id):raise HTTPException(409,'Ocorrência vinculada a risco ou oportunidade; preserve a numeração e utilize cancelamento justificado.')
            fields.update(status='deleted',number=None)
        elif op=='cancel':
            if f.get('confirm')!='CANCELAR':raise HTTPException(400,'Confirme CANCELAR')
            fields.update(status='cancelled')
        else:
            s.setdefault('addenda',[]).append(dict(text=text(f,'detail'),reason=reason,actor=u.name,on=date.today().isoformat()))
        after={**before,**{k:(v.isoformat() if isinstance(v,date) else v) for k,v in fields.items() if k!='revision'}}
        s['identity']=after;s['maintenance']={'reason':reason,'before':before,'after':after,'previous_description':previous.get('description'),'previous_owner':previous.get('owner_name'),'previous_due':previous.get('case_due')}
        n=db.query(Case).filter_by(org_id=u.org_id,id=cid,revision=old).update(fields,synchronize_session=False)
        if n!=1:db.rollback();raise HTTPException(409,'Ficha alterada por outro usuário')
        db.add(History(org_id=u.org_id,case_id=cid,revision=old+1,event=op,snapshot=s,actor_id=u.id,actor_name=u.name))
        log(db,u.org_id,u.id,'corrective_'+op,'corrective_case',cid,json.dumps(s['maintenance'],ensure_ascii=False));db.commit()
        return RedirectResponse('/corrective' if op in ('delete_test','cancel') else f'/corrective/{cid}',303)
    @app.get('/corrective/{cid}',response_class=HTMLResponse)
    def detail(cid:int,request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        permission(db,u);c=get_case(db,u,cid);s=history_latest(db,c).snapshot
        from .risk_module import linked_nc_ids
        linked_risks=linked_nc_ids(db,u.org_id) if u.role=='master' else set()
        maintenance_action=request.query_params.get('maintenance','')
        if maintenance_action:
            permission(db,u,True)
            if u.role!='master':raise HTTPException(403,'Restrito ao Master')
            if maintenance_action not in ('edit','delete_test','addendum','cancel'):raise HTTPException(400,'Ação inválida')
            if c.status in ('deleted','cancelled'):raise HTTPException(409,'Ocorrência retirada')
            if maintenance_action=='delete_test' and cid in linked_risks:raise HTTPException(409,'Ocorrência vinculada a risco ou oportunidade')
            if maintenance_action in ('edit','delete_test') and not (c.status=='triage' and not s.get('triage') and not s.get('actions')):raise HTTPException(409,'Tratamento iniciado: utilize retificação ou cancelamento')
        return view(request,db,u,page='detail',linked_risks=linked_risks,can_create_risk=u.role in ('master','manager') and user_has_module(db,u,'risks',manage=True),maintenance_action=maintenance_action,c=c,s=s,history=db.query(History).filter_by(org_id=u.org_id,case_id=c.id).order_by(History.revision.desc()).all(),owners=owners(db,u),records=refs(db,u),can_act=c.status not in ('deleted','cancelled') and u.role in ('master','manager') and user_has_module(db,u,'corrective',manage=True),record_access=user_has_module(db,u,'records'),eq_access=user_has_module(db,u,'equipment'))
    @app.post('/corrective/{cid}/advance')
    async def advance(cid:int,request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        permission(db,u,True);c=get_case(db,u,cid);f=await request.form();old=c.revision;stage=c.status
        if stage in ('deleted','cancelled'):raise HTTPException(409,'Ocorrência retirada')
        if str(old)!=str(f.get('revision')):raise HTTPException(409,'Ficha alterada. Reabra a consulta.')
        s=deepcopy(history_latest(db,c).snapshot);op=text(f,'operation',40);nxt=stage
        # A gestão registrada (ou Master) decide; responsáveis por ações podem registrar a própria execução.
        if u.role!='master' and u.id!=s['owner_id'] and op!='complete_action':raise HTTPException(403,'Ação restrita ao responsável pela ocorrência ou Master')
        draft=s.get('ai_draft') or {}
        if draft and not draft.get('stale') and draft.get('cycle')==s['cycle'] and op in ('triage','decision','cause','add_action','plan_effectiveness','effectiveness','close') and f.get('ai_review_confirm')!='true':raise HTTPException(400,'Confirme a revisão do rascunho e as evidências antes de registrar a etapa.')
        if op=='save_ai_draft' and stage!='closed':
            if request.session.get('impersonating'):raise HTTPException(403)
            draft=parse_draft(db,u,text(f,'ai_draft',100000),s.get('ai_draft'));draft['cycle']=s['cycle'];s['ai_draft']=draft
        elif op=='reassign' and stage!='closed' and u.role=='master':
            o=owner(db,u,f.get('owner_id'));s['owner_id']=o.id;s['owner_name']=o.name;s['reassignment_reason']=text(f,'reason')
        elif stage=='triage' and op=='triage':
            s['triage']={k:text(f,k) for k in ('containment','risk','impact','acceptability','customer','resume')};s['triage']['evidence']=evidence(db,u,f);nxt='decision'
        elif stage=='decision' and op=='decision':
            s['corrective_required']=choice(f,'required',('yes','no'));s['decision_reason']=text(f,'reason');
            if c.kind=='system' and s['corrective_required']=='no':raise HTTPException(400,'Não conformidade do SGQ requer avaliação de causas e tratamento conforme 8.7')
            nxt='cause' if s['corrective_required']=='yes' else 'closure'
        elif stage=='cause' and op=='cause':
            s['cause']={k:text(f,k) for k in ('analysis','root','similar','risk_update')};s['cause']['method']=choice(f,'method',('Livre','5 Porquês','Ishikawa','Outro'));nxt='plan'
        elif stage=='plan' and op=='add_action':
            o=owner(db,u,f.get('owner_id'));s['actions'].append(dict(id=len(s['actions'])+1,cycle=s['cycle'],title=text(f,'title',300),owner_id=o.id,owner_name=o.name,due=day(f,'due'),criteria=text(f,'criteria'),completion=None))
        elif stage=='plan' and op=='complete_action':
            a=next((a for a in s['actions'] if str(a['id'])==str(f.get('action_id')) and a['cycle']==s['cycle']),None)
            if not a or a['completion']:raise HTTPException(409,'Ação indisponível')
            if u.role!='master' and u.id not in (a['owner_id'],s['owner_id']):raise HTTPException(403)
            performed=day(f,'performed_on',True)
            if performed<c.occurred_on.isoformat():raise HTTPException(400,'Execução anterior à ocorrência')
            a['completion']=dict(detail=text(f,'detail'),on=performed,evidence=evidence(db,u,f),actor=u.name)
        elif stage=='plan' and op=='plan_effectiveness':
            actions=[a for a in s['actions'] if a['cycle']==s['cycle']]
            if not actions or any(not a['completion'] for a in actions):raise HTTPException(400,'Conclua as ações desta rodada antes de programar a eficácia')
            s['eff_due']=day(f,'eff_due');s['eff_method']=text(f,'eff_method');nxt='effectiveness'
        elif stage=='effectiveness' and op=='effectiveness':
            result=choice(f,'result',('effective','ineffective'));performed=day(f,'performed_on',True)
            if any(performed<a['completion']['on'] for a in s['actions'] if a['cycle']==s['cycle'] and a['completion']):raise HTTPException(400,'Eficácia anterior à execução das ações')
            s.setdefault('eff_history',[]).append(dict(cycle=s['cycle'],result=result,method=s['eff_method'],due=s['eff_due'],detail=text(f,'detail'),on=performed,evidence=evidence(db,u,f)))
            if result=='effective':nxt='closure'
            else:s['cycle']+=1;s['case_due']=day(f,'new_due');nxt='cause'
        elif stage=='closure' and op=='close':
            s['closure']=dict(detail=text(f,'detail'),changes=text(f,'changes'),evidence=evidence(db,u,f));nxt='closed'
        else:raise HTTPException(409,'Operação não permitida nesta etapa')
        updated=db.query(Case).filter_by(org_id=u.org_id,id=cid,revision=old).update({'revision':old+1,'status':nxt},synchronize_session=False)
        if updated!=1:db.rollback();raise HTTPException(409,'Ficha alterada por outro usuário')
        s['identity']={**identity(c),'status':nxt}
        db.add(History(org_id=u.org_id,case_id=cid,revision=old+1,event=op,snapshot=s,actor_id=u.id,actor_name=u.name));log(db,u.org_id,u.id,'corrective_'+op,'corrective_case',cid);db.commit();return RedirectResponse(f'/corrective/{cid}',303)
