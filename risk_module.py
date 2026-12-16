from collections import Counter
from copy import deepcopy
from datetime import date,timedelta
from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError, OperationalError
from .database import get_db
from .models import User,EvidenceRecord
from .corrective_models import CorrectiveCase
from .risk_models import RiskItem as Item,RiskHistory as History
from .services import user_has_module
from . import ai_risk_guided as guided

KINDS={'risk':'Risco','opportunity':'Oportunidade'}
AREAS={'impartiality':'Imparcialidade','technical':'Atividades técnicas','equipment':'Equipamentos','personnel':'Pessoal','documents':'Documentos e registros','supplier':'Fornecedores','customer':'Clientes','management':'Gestão','other':'Outros'}
STATES={'identified':'A avaliar','treatment':'Em tratamento','monitoring':'Em monitoramento','closed':'Encerrado','cancelled':'Cancelado','deleted':'Teste excluído'}
RESULTS={'pending':'Ainda não avaliada','effective':'Eficaz','partial':'Parcialmente eficaz','ineffective':'Não eficaz','na':'Não aplicável — justificar'}
DECISIONS={'accept':'Aceitar / manter controles','mitigate':'Reduzir / tratar','avoid':'Evitar','share':'Compartilhar / transferir','pursue':'Aproveitar oportunidade','defer':'Adiar / não prosseguir'}
def latest(db,i):return db.query(History).filter_by(org_id=i.org_id,item_id=i.id,revision=i.revision).one().snapshot
def score(s):
    if s.get('status')=='identified':return None
    r=s.get('reviews',[])
    return r[-1]['a']*r[-1]['b'] if r else None

def rows(db,oid,archived=False):
    q=db.query(Item).filter_by(org_id=oid)
    q=q.filter(Item.status.in_(['deleted','cancelled'])) if archived else q.filter(~Item.status.in_(['deleted','cancelled']))
    out=[]
    for i in q.order_by(Item.id.desc()):
        s=latest(db,i);due=[]
        if i.status not in ('closed','cancelled','deleted'):
            if s.get('review_due'):due.append(s['review_due'])
            due += [a['due'] for a in s['actions'] if not a.get('done') and not a.get('cancelled')]
        out.append(dict(i=i,s=s,score=score(s),due=min(due) if due else '',late=bool(due and min(due)<date.today().isoformat())))
    return out

def linked_nc_ids(db,oid):
    # A reference is to the internal ID, never to a reusable display code.
    return {r['s']['nc']['id'] for r in rows(db,oid) if r['s'].get('nc')}

def dashboard_tasks(db,u,task,my,team):
    if u.role not in ('master','manager') or not user_has_module(db,u,'risks',manage=True):return
    for r in rows(db,u.org_id):
        i,s=r['i'],r['s']
        if i.status=='closed':continue
        if s['owner_id']==u.id or r['late'] or i.status=='identified':
            task(my if s['owner_id']==u.id else team,'Acompanhar RO-%05d'%i.number,s['title'],f'/risks/{i.id}','Riscos e oportunidades',urgent=r['late'])
        for a in s['actions']:
            if not a.get('done') and not a.get('cancelled') and a['owner_id']==u.id and s['owner_id']!=u.id:
                task(my,'Executar ação RO-%05d'%i.number,a['title'],f'/risks/{i.id}','Riscos e oportunidades',urgent=a['due']<date.today().isoformat())

def register_risk_routes(app,require_user,ctx,render,user_has_module,log):
    def guard(db,u,manage=False):
        if u.role not in (('master','manager') if manage else ('master','manager','auditor')) or not user_has_module(db,u,'risks',manage=manage):raise HTTPException(403,'Acesso não autorizado')
    def get(db,u,iid):
        i=db.query(Item).filter_by(org_id=u.org_id,id=iid).first()
        if not i or (i.status in ('deleted','cancelled') and u.role!='master'):raise HTTPException(404,'Registro não encontrado')
        return i
    def owners(db,u):
        return [x for x in db.query(User).filter_by(org_id=u.org_id,active=True,deleted_at=None).filter(User.role.in_(['master','manager'])).order_by(User.name).all() if user_has_module(db,x,'risks',manage=True)]
    def txt(f,k,n=4000,required=True):
        v=str(f.get(k,'')).strip()
        if (required and not v) or len(v)>n:raise HTTPException(400,'Campo inválido: '+k)
        return v
    def pick(f,k,opts):
        v=txt(f,k,40)
        if v not in opts:raise HTTPException(400,'Opção inválida: '+k)
        return v
    def day(f,k,optional=False):
        v=txt(f,k,10,not optional)
        if not v:return ''
        try:return date.fromisoformat(v).isoformat()
        except ValueError:raise HTTPException(400,'Data inválida: '+k)
    def number(f,k):
        try:return int(txt(f,k,16))
        except ValueError:raise HTTPException(400,'Número inválido: '+k)
    def owner(db,u,f):
        v=number(f,'owner_id');x=next((x for x in owners(db,u) if x.id==v),None)
        if not x:raise HTTPException(400,'Responsável sem permissão neste laboratório')
        return x
    def link(db,u,f,k,model,module):
        v=txt(f,k,20,False)
        if not v:return None
        if not user_has_module(db,u,module):raise HTTPException(403,'Sem acesso ao módulo relacionado')
        if not v.isdigit():raise HTTPException(400,'Vínculo inválido')
        obj=db.query(model).filter_by(org_id=u.org_id,id=int(v)).first()
        if not obj or (module=='corrective' and obj.status in ('deleted','cancelled')):raise HTTPException(404,'Vínculo não encontrado')
        return {'id':obj.id,'code':obj.code if module=='records' else 'NC-%05d'%obj.number}
    def common(req,db,u,**kw):
        return render('risks_09919.html',ctx(req,db,kinds=KINDS,areas=AREAS,states=STATES,results=RESULTS,decisions=DECISIONS,manage=u.role in ('master','manager') and user_has_module(db,u,'risks',manage=True),today=date.today().isoformat(),risk_ai_questions=guided.QUESTIONS,risk_ai_groups=[(label,list(fields.items())) for label,fields in guided.GROUPS],record_access=user_has_module(db,u,'records'),nc_access=user_has_module(db,u,'corrective'),**kw))
    def choices(db,u):
        return dict(owners=owners(db,u),records=db.query(EvidenceRecord).filter_by(org_id=u.org_id).order_by(EvidenceRecord.id.desc()).limit(300).all() if user_has_module(db,u,'records') else [],cases=db.query(CorrectiveCase).filter(CorrectiveCase.org_id==u.org_id,~CorrectiveCase.status.in_(['deleted','cancelled'])).order_by(CorrectiveCase.id.desc()).limit(300).all() if user_has_module(db,u,'corrective') else [])
    def identity(db,u,f,previous=None):
        o=owner(db,u,f); kind=pick(f,'kind',KINDS); area=pick(f,'area',AREAS)
        if kind=='opportunity' and area=='impartiality':raise HTTPException(400,'Imparcialidade deve ser registrada como risco nesta versão')
        def retain(k,field,model,module):
            existing=(previous or {}).get(k)
            if existing and (not user_has_module(db,u,module) or str(f.get(field,''))==str(existing['id'])):return existing
            return link(db,u,f,field,model,module)
        return dict(title=txt(f,'title',220),kind=kind,area=area,process=txt(f,'process',220),description=txt(f,'description'),controls=txt(f,'controls'),owner_id=o.id,owner_name=o.name,review_due=day(f,'review_due'),nc=retain('nc','case_id',CorrectiveCase,'corrective'),record=retain('record','record_id',EvidenceRecord,'records'))
    def write(db,u,i,s,event,newstatus,reason,revision):
        # Compare-and-swap: no silent overwrite or two histories at same revision.
        num=None if newstatus=='deleted' else i.number
        if db.query(Item).filter_by(org_id=u.org_id,id=i.id,revision=revision).update({Item.revision:revision+1,Item.status:newstatus,Item.number:num},synchronize_session=False)!=1:raise HTTPException(409,'Registro alterado por outra pessoa; atualize a página')
        s['reason']=reason;s['status']=newstatus
        if event=='delete':s['public_number']=i.number; s['released_number']=i.number
        db.add(History(org_id=u.org_id,item_id=i.id,revision=revision+1,event=event,snapshot=s,actor_id=u.id,actor_name=u.name))
        log(db,u.org_id,u.id,'risk_'+event,'risk_item',i.id,reason)
        try:db.commit()
        except (IntegrityError,OperationalError):db.rollback();raise HTTPException(409,'Conflito de gravação; atualize e tente novamente')
    def nc_proposal(db,u,cid):
        from .corrective_module import history_latest
        if not user_has_module(db,u,'corrective'):raise HTTPException(403)
        nc=db.query(CorrectiveCase).filter_by(org_id=u.org_id,id=cid).first()
        if not nc or nc.status in ('deleted','cancelled'):raise HTTPException(404)
        snap=history_latest(db,nc).snapshot;draft=snap.get('ai_draft') or {};fields=draft.get('fields') or {}
        if draft.get('stale') or draft.get('cycle')!=snap.get('cycle') or fields.get('ro_kind') not in ('risk','opportunity'):raise HTTPException(409,'Proposta de risco indisponível ou desatualizada')
        return fields
    @app.get('/risks')
    def home(request:Request,view_mode:str='list',q:str='',kind:str='',area:str='',status:str='',a:int=0,b:int=0,case_id:int=0,ai_draft:bool=False,db:Session=Depends(get_db),u:User=Depends(require_user)):
        guard(db,u); archived=status=='archived'
        if archived and u.role!='master':raise HTTPException(403)
        if view_mode=='new':
            guard(db,u,True);s={}
            if case_id:
                s['nc']=link(db,u,{'case_id':str(case_id)},'case_id',CorrectiveCase,'corrective')
                if ai_draft:
                    proposal=nc_proposal(db,u,case_id)
                    s.update(title=proposal['ro_title'],kind=proposal['ro_kind'],area=proposal['ro_area'],process=proposal['ro_process'],description=proposal['ro_description'],controls=proposal['ro_controls'],ai_source=case_id)
            return common(request,db,u,mode='new',s=s,**choices(db,u))
        if view_mode not in ('list','dashboard'):raise HTTPException(400,'Consulta inválida')
        if view_mode=='dashboard' and archived:raise HTTPException(400,'Arquivo somente na consulta')
        allrows=rows(db,u.org_id,archived)
        visible=[r for r in allrows if (not kind or r['s']['kind']==kind) and (not area or r['s']['area']==area) and (not status or archived or status=='late' and r['late'] or status=='open' and r['i'].status!='closed' or r['i'].status==status) and (not q or q.casefold() in (r['s']['title']+' '+r['s']['process']+' '+r['s']['owner_name']+' RO-%05d'%(r['i'].number or r['s'].get('public_number') or 0)).casefold()) and (not a or r['score'] is not None and r['i'].status!='closed' and r['s']['reviews'][-1]['a']==a) and (not b or r['score'] is not None and r['i'].status!='closed' and r['s']['reviews'][-1]['b']==b)]
        active=[r for r in allrows if r['i'].status not in ('closed','deleted','cancelled')]; counts=Counter(r['i'].status for r in allrows)
        matrix=Counter((r['s']['reviews'][-1]['a'],r['s']['reviews'][-1]['b']) for r in active if r['s']['kind']=='risk' and r['score'] is not None)
        return common(request,db,u,mode=view_mode,rows=visible,active=active,counts=counts,matrix=matrix,late=sum(r['late'] for r in active),impartial=sum(r['s']['area']=='impartiality' for r in active),risk_count=sum(r['s']['kind']=='risk' for r in active),opp_count=sum(r['s']['kind']=='opportunity' for r in active),area_counts=Counter(r['s']['area'] for r in active),opp_bands=Counter('unrated' if r['score'] is None else 'high' if r['score']>=15 else 'mid' if r['score']>=6 else 'low' for r in active if r['s']['kind']=='opportunity'),q=q,kind=kind,area=area,status=status)
    @app.post('/risks')
    async def create(request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        guard(db,u,True);f=await request.form();s=identity(db,u,f);s.update(reviews=[],actions=[],status='identified',reason='Registro inicial')
        if f.get('risk_ai_draft'):
            if request.session.get('impersonating'):raise HTTPException(403)
            draft=guided.parse_draft(db,u,f.get('risk_ai_draft'))
            if any(s[k]!=draft['fields'][k] for k in ('title','kind','area','process','description','controls')):raise HTTPException(400,'Identificação alterada: revise a proposta ou descarte o rascunho.')
            s['risk_ai_draft']=draft
        if f.get('ai_source'):
            try:cid=int(f.get('ai_source'))
            except (ValueError,TypeError):raise HTTPException(400,'Origem da proposta inválida')
            if not s.get('nc') or s['nc']['id']!=cid:raise HTTPException(400,'Vínculo com a NC original necessário')
            proposal=nc_proposal(db,u,cid)
            if s['kind']==proposal['ro_kind']:s['ai_proposal']={k:v for k,v in proposal.items() if k.startswith('ro_')}
            if s.get('ai_proposal'):s['ai_source']=cid
        used={n for (n,) in db.query(Item.number).filter(Item.org_id==u.org_id,Item.number.isnot(None)).all()}
        released=set()
        for old in db.query(Item).filter_by(org_id=u.org_id,status='deleted').all():
            n=latest(db,old).get('public_number')
            if type(n) is int and n>0:released.add(n)
        n=min(released-used,default=max(used,default=0)+1)
        i=Item(org_id=u.org_id,number=n,revision=1,status='identified');db.add(i)
        try:
            db.flush();s['public_number']=n;db.add(History(org_id=u.org_id,item_id=i.id,revision=1,event='create',snapshot=s,actor_id=u.id,actor_name=u.name));log(db,u.org_id,u.id,'risk_create','risk_item',i.id,s['title']);db.commit()
        except (IntegrityError,OperationalError):db.rollback();raise HTTPException(409,'Conflito na numeração; tente novamente')
        return RedirectResponse(f'/risks/{i.id}',303)
    def eligible(i,s,u,op):
        if i.status in ('deleted','cancelled'):return False
        if i.status=='closed':return op=='cancel' and u.role=='master'
        if op=='delete':return u.role=='master' and i.status=='identified' and not s['reviews'] and not s['actions']
        if op=='cancel':return u.role=='master'
        if op=='edit':return u.role=='master' or s['owner_id']==u.id
        if op=='complete':return i.status!='identified'
        if op in ('action_edit','action_cancel'):return u.role=='master' or s['owner_id']==u.id
        return u.role=='master' or s['owner_id']==u.id
    @app.get('/risks/{iid}')
    def detail(iid:int,request:Request,op:str='',action_id:int=0,db:Session=Depends(get_db),u:User=Depends(require_user)):
        guard(db,u);i=get(db,u,iid);s=latest(db,i)
        if op:
            guard(db,u,True)
            if op not in ('edit','delete','cancel','review','action','complete','action_edit','action_cancel','close'):raise HTTPException(400)
            if not eligible(i,s,u,op):raise HTTPException(409,'Operação indisponível')
            if op in ('complete','action_edit','action_cancel') and not any(a['id']==action_id and not a.get('done') and not a.get('cancelled') and (u.role=='master' or u.id in (a['owner_id'],s['owner_id'])) for a in s['actions']):raise HTTPException(403)
        return common(request,db,u,mode='detail',i=i,s=s,op=op,action_id=action_id,history=db.query(History).filter_by(org_id=u.org_id,item_id=i.id).order_by(History.revision.desc()).all(),**choices(db,u))
    @app.post('/risks/{iid}')
    async def update(iid:int,request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        guard(db,u,True);i=get(db,u,iid);f=await request.form();rev=number(f,'revision')
        if rev!=i.revision:raise HTTPException(409,'Versão desatualizada')
        s=deepcopy(latest(db,i));op=pick(f,'op',('edit','delete','cancel','review','action','complete','action_edit','action_cancel','close','save_ai_draft'));reason=txt(f,'reason');state=i.status
        if not eligible(i,s,u,op):raise HTTPException(409,'Operação indisponível')
        if op=='save_ai_draft':
            if request.session.get('impersonating'):raise HTTPException(403)
            draft=guided.parse_draft(db,u,f.get('risk_ai_draft'),s.get('risk_ai_draft'))
            if not draft or draft['fields']['kind']!=s['kind'] or draft['fields']['area']!=s['area']:raise HTTPException(400,'Proposta incompatível com tipo ou área do registro. Revise a identificação ou crie outro registro.')
            s['risk_ai_draft']=draft
        elif op=='edit':
            new=identity(db,u,f,s)
            for key,module in (('nc','corrective'),('record','records')):
                if s.get(key) and not user_has_module(db,u,module):new[key]=s[key]
            if s['reviews'] and (new['kind']!=s['kind'] or new['area']!=s['area']):raise HTTPException(409,'Tipo e área avaliados não podem ser trocados; cancelar e registrar novamente')
            if s['reviews'] and any(s[k]!=new[k] for k in ('process','description','controls')):state='identified'
            if s.get('ai_proposal') and any(s[k]!=new[k] for k in ('kind','area','process','description','controls','nc')):s.pop('ai_proposal',None)
            if s.get('risk_ai_draft') and any(s[k]!=new[k] for k in ('title','kind','area','process','description','controls','nc')):s.pop('risk_ai_draft',None)
            s.update(new)
        elif op in ('delete','cancel'):
            if txt(f,'confirm',20)!=('TESTE' if op=='delete' else 'CANCELAR'):raise HTTPException(400,'Confirmação incorreta')
            state='deleted' if op=='delete' else 'cancelled'
        elif op=='review':
            a=number(f,'a');b=number(f,'b')
            if not 1<=a<=5 or not 1<=b<=5:raise HTTPException(400,'Escala de 1 a 5')
            decision=pick(f,'decision',('accept','mitigate','avoid','share') if s['kind']=='risk' else ('pursue','defer'))
            if s['area']=='impartiality':
                # Acceptance must specify how the threat is eliminated/minimized, not just score.
                txt(f,'impartiality',4000)
            result=pick(f,'result',RESULTS); pending=any(not a.get('done') and not a.get('cancelled') for a in s['actions'])
            if result=='effective' and (pending or not any(a.get('done') for a in s['actions'])):raise HTTPException(409,'Eficácia de ações exige ações concluídas')
            review_due=day(f,'review_due');review_on=day(f,'review_on')
            if review_on>date.today().isoformat() or review_due<review_on or (s['reviews'] and review_on<s['reviews'][-1]['on']) or (result=='effective' and any(a.get('done') and a['done']['on']>review_on for a in s['actions'])):raise HTTPException(400,'Datas inconsistentes')
            s['reviews'].append(dict(a=a,b=b,phase='initial' if not s['reviews'] else 'residual' if any(x.get('done') for x in s['actions']) else 'review',action_ids=[x['id'] for x in s['actions'] if x.get('done')],decision=decision,result=result,detail=txt(f,'detail'),impartiality=txt(f,'impartiality',4000,False),on=review_on,actor=u.name,record=link(db,u,f,'record_id',EvidenceRecord,'records')))
            s['review_due']=review_due
            state='treatment' if pending or result in ('partial','ineffective') or decision in ('mitigate','avoid','share','pursue') and result!='effective' else 'monitoring'
        elif op=='action':
            if not s['reviews'] or state=='identified':raise HTTPException(409,'Registre avaliação antes de programar ação')
            o=owner(db,u,f);s['actions'].append(dict(id=len(s['actions'])+1,title=txt(f,'title',300),owner_id=o.id,owner_name=o.name,due=day(f,'due'),criteria=txt(f,'criteria'),done=None));state='treatment'
        elif op in ('action_edit','action_cancel'):
            aid=number(f,'action_id');a=next((a for a in s['actions'] if a['id']==aid and not a.get('done') and not a.get('cancelled')),None)
            if not a:raise HTTPException(409,'Ação indisponível')
            if op=='action_cancel':
                if txt(f,'confirm',20)!='CANCELAR':raise HTTPException(400,'Confirmação incorreta')
                a['cancelled']=dict(reason=reason,actor=u.name,on=date.today().isoformat())
            else:
                o=owner(db,u,f);a.update(title=txt(f,'title',300),owner_id=o.id,owner_name=o.name,due=day(f,'due'),criteria=txt(f,'criteria'))
            state='identified' if state=='identified' else 'treatment'
        elif op=='complete':
            aid=number(f,'action_id');a=next((a for a in s['actions'] if a['id']==aid and not a.get('done') and not a.get('cancelled')),None)
            if not a or (u.role!='master' and u.id not in (a['owner_id'],s['owner_id'])):raise HTTPException(403)
            on=day(f,'performed_on')
            if on>date.today().isoformat():raise HTTPException(400,'Data futura')
            a['done']=dict(on=on,detail=txt(f,'detail'),actor=u.name,record=link(db,u,f,'record_id',EvidenceRecord,'records'));state='treatment'
        elif op=='close':
            if s['area']=='impartiality':raise HTTPException(409,'Riscos de imparcialidade permanecem em monitoramento; cancelamento justificado apenas se cadastro indevido')
            if state!='monitoring' or not s['reviews'] or any(not a.get('done') and not a.get('cancelled') for a in s['actions']):raise HTTPException(409,'Conclua a avaliação e ações antes de encerrar')
            state='closed'
        write(db,u,i,s,op,state,reason,rev);return RedirectResponse('/risks' if op in ('delete','cancel') else f'/risks/{iid}',303)
