"""Fluxo opcional de compras técnicas; sem envio automático ou aprovação por preço."""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from xml.sax.saxutils import escape
import re
from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy import func
from .database import get_db
from .services import add_months
from .supplier_models import Supplier, SupplyPurchase, SupplyEvent

CATEGORIES={'calibration':'Calibração','testing':'Ensaios subcontratados','reference':'Padrões e materiais de referência','equipment':'Equipamentos e manutenção','pt':'Ensaios de proficiência','consumable':'Insumos','other':'Outros serviços/produtos'}
STATES={'draft':'A aprovar requisitos','approved':'Em cotação','ordered':'Aguardando recebimento','accepted':'Recebimento conforme','rejected':'Recebimento não conforme','cancelled':'Cancelado'}
SUPPLIER_STATES={'pending':'A qualificar','approved':'Aprovado','rejected':'Não aprovado','suspended':'Suspenso','expired':'Reavaliação vencida'}

def supplier_state(s,today=None):
    if s.status=='approved' and (not s.due or s.due < (today or date.today())):return 'expired'
    return s.status

def metrics(db,oid,today=None):
    ss=db.query(Supplier).filter_by(org_id=oid).all(); pp=db.query(SupplyPurchase).filter_by(org_id=oid).all()
    return dict(approved=sum(supplier_state(s,today)=='approved' for s in ss),pending=sum(supplier_state(s,today)=='pending' for s in ss),expired=sum(supplier_state(s,today)=='expired' for s in ss),blocked=sum(supplier_state(s,today) in ('rejected','suspended') for s in ss),open=sum(p.state in ('draft','approved','ordered') for p in pp),receiving=sum(p.state=='ordered' for p in pp),rejected=sum(p.state=='rejected' for p in pp))

def dashboard_tasks(db,u,task,team,notices,user_has_module):
    if u.role not in ('master','manager') or not user_has_module(db,u,'suppliers',manage=True):return
    today=date.today();m=metrics(db,u.org_id,today)
    for k,title,detail,href,urgent in [('pending','Qualificar fornecedores','Escopos aguardando avaliação','/suppliers',False),('expired','Reavaliar fornecedores','Escopos com reavaliação vencida','/suppliers',True),('receiving','Conferir recebimentos','Ordens aguardando conferência','/suppliers?tab=purchases',False)]:
        if m[k]:task(team,title,detail,href,'Fornecedores e compras',count=m[k],urgent=urgent)
    soon=db.query(Supplier).filter(Supplier.org_id==u.org_id,Supplier.status=='approved',Supplier.due>=today,Supplier.due<=today+timedelta(days=30)).count()
    if soon:task(notices,'Reavaliações próximas','Escopos com prazo nos próximos 30 dias','/suppliers','Fornecedores e compras',count=soon)

def pdf_document(title,fields):
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    styles=getSampleStyleSheet(); styles['Title'].textColor=colors.HexColor('#24654e'); styles['BodyText'].spaceAfter=7
    b=BytesIO(); story=[Paragraph(escape(title),styles['Title']),Spacer(1,10)]
    for label,value in fields:
        story.append(Paragraph('<b>'+escape(str(label))+'</b>',styles['BodyText']))
        story.append(Paragraph(escape(str(value or '—')).replace('\n','<br/>'),styles['BodyText']))
    SimpleDocTemplate(b,pagesize=A4,title=title,leftMargin=45,rightMargin=45,topMargin=40,bottomMargin=40).build(story)
    return b.getvalue()

def register_supplier_routes(app,require_user,ctx,render,user_has_module,log):
    def guard(db,u,request,manage=False):
        if u.role not in (('master','manager') if manage else ('master','manager','auditor')) or not user_has_module(db,u,'suppliers',manage=manage) or (manage and request.session.get('impersonating')):raise HTTPException(403,'Acesso não autorizado')
    def fetch(db,u,model,id):
        x=db.query(model).filter_by(org_id=u.org_id,id=id).first()
        if not x:raise HTTPException(404,'Registro não encontrado')
        return x
    def text(f,k,maxlen=4000,required=True):
        v=str(f.get(k,'')).strip()
        if (required and not v) or len(v)>maxlen:raise HTTPException(400,'Campo inválido: '+k)
        return v
    def choice(f,k,values):
        v=text(f,k,60)
        if v not in values:raise HTTPException(400,'Opção inválida: '+k)
        return v
    def integer(f,k,low,high):
        try:v=int(text(f,k,12))
        except ValueError:raise HTTPException(400,'Número inválido: '+k)
        if not low<=v<=high:raise HTTPException(400,'Número fora do limite: '+k)
        return v
    def check_version(x,f):
        if integer(f,'version',1,2147483647)!=x.version:raise HTTPException(409,'Registro alterado; recarregue a página')
    def commit(db):
        try:db.commit()
        except (StaleDataError,IntegrityError,OperationalError):db.rollback();raise HTTPException(409,'Não foi possível gravar. Recarregue e tente novamente.')
    def event(db,u,entity,x,action,snapshot):
        db.add(SupplyEvent(org_id=u.org_id,entity=entity,entity_id=x.id,action=action,snapshot=deepcopy(snapshot),actor_id=u.id,actor_name=u.name))
        log(db,u.org_id,u.id,'Fornecedores: '+action,entity,x.id)
    def hist(db,u,entity,id):return db.query(SupplyEvent).filter_by(org_id=u.org_id,entity=entity,entity_id=id).order_by(SupplyEvent.id.desc()).all()
    def go(url):return RedirectResponse(url,303)
    def page(request,db,u,**kw):return render('suppliers_09944.html',ctx(request,db,manage=u.role in ('master','manager') and user_has_module(db,u,'suppliers',manage=True) and not request.session.get('impersonating'),categories=CATEGORIES,states=STATES,supplier_states=SUPPLIER_STATES,supplier_state=supplier_state,**kw))
    def suppliers(db,u):return db.query(Supplier).filter_by(org_id=u.org_id).order_by(Supplier.name,Supplier.id).all()
    @app.get('/suppliers')
    def home(request:Request,tab:str='suppliers',db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request);return page(request,db,u,tab=tab,items=suppliers(db,u),purchases=db.query(SupplyPurchase).filter_by(org_id=u.org_id).order_by(SupplyPurchase.number.desc()).all(),metrics=metrics(db,u.org_id))
    @app.post('/suppliers/new')
    async def create(request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request,True);f=await request.form();email=text(f,'email',254,False)
        if email and not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email):raise HTTPException(400,'E-mail inválido')
        s=Supplier(org_id=u.org_id,name=text(f,'name',220),category=choice(f,'category',CATEGORIES),scope=text(f,'scope'),email=email,criteria=text(f,'criteria'),months=integer(f,'months',1,60));db.add(s);db.flush();event(db,u,'supplier',s,'Cadastro',dict(name=s.name,scope=s.scope,category=s.category,email=email,criteria=s.criteria,months=s.months));commit(db);return go('/suppliers/'+str(s.id))
    @app.get('/suppliers/{sid:int}')
    def detail(sid:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request);s=fetch(db,u,Supplier,sid);purchases=[p for p in db.query(SupplyPurchase).filter_by(org_id=u.org_id).all() if p.data.get('order',{}).get('supplier_id')==sid];return page(request,db,u,tab='detail',s=s,history=hist(db,u,'supplier',sid),purchases=purchases,performance=dict(total=len(purchases),accepted=sum(p.state=='accepted' for p in purchases),nonconforming=sum(any(e.action=='Recebimento não conforme' for e in hist(db,u,'purchase',p.id)) for p in purchases)))
    @app.get('/suppliers/{sid:int}/qualification/{kind}')
    def qualification(sid:int,kind:str,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request);s=fetch(db,u,Supplier,sid)
        if kind not in ('pdf','text'):raise HTTPException(404)
        title='Solicitação de informações para qualificação'
        fields=[('Laboratório',u.organization.name),('Fornecedor',s.name),('Escopo',s.scope),('Critérios a demonstrar',s.criteria),('Retorno solicitado','Encaminhar documentos e evidências de atendimento aos critérios aplicáveis. Esta solicitação não representa aprovação ou contratação.')]
        if kind=='text':return Response(title+'\n\nPrezados,\n\n'+'\n\n'.join(k+': '+v for k,v in fields)+'\n\nAtenciosamente,\n'+u.organization.name,media_type='text/plain')
        return Response(pdf_document(title,fields),media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="FOR-{s.id}-qualificacao.pdf"'})
    @app.post('/suppliers/{sid:int}/review')
    async def review(sid:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request,True);s=fetch(db,u,Supplier,sid);f=await request.form();check_version(s,f);status=choice(f,'status',('approved','rejected','suspended'));evidence=text(f,'evidence');action=text(f,'action',4000,status!='approved');s.status=status;s.due=add_months(date.today(),s.months) if status=='approved' else None;event(db,u,'supplier',s,'Avaliação / reavaliação',dict(status=status,evidence=evidence,action=action,criteria=s.criteria,scope=s.scope,due=s.due.isoformat() if s.due else None));commit(db);return go('/suppliers/'+str(sid))
    @app.post('/suppliers/purchases/new')
    async def purchase(request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request,True);f=await request.form();criteria=[x.strip() for x in text(f,'criteria').splitlines() if x.strip()];
        if not 1<=len(criteria)<=30:raise HTTPException(400,'Informe de 1 a 30 critérios')
        data=dict(laboratory=u.organization.name,title=text(f,'title',220),category=choice(f,'category',CATEGORIES),requirements=text(f,'requirements'),criteria=criteria,competence=text(f,'competence',4000,False),site=text(f,'site',4000,False),quotes=[],requester=u.name,created=date.today().isoformat());number=(db.query(func.max(SupplyPurchase.number)).filter_by(org_id=u.org_id).scalar() or 0)+1;p=SupplyPurchase(org_id=u.org_id,number=number,data=data);db.add(p);db.flush();event(db,u,'purchase',p,'Solicitação',data);commit(db);return go('/suppliers/purchases/'+str(p.id))
    @app.get('/suppliers/purchases/{pid:int}')
    def purchase_detail(pid:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request);p=fetch(db,u,SupplyPurchase,pid);eligible=[s for s in suppliers(db,u) if s.category==p.data['category']];return page(request,db,u,tab='purchase',p=p,d=p.data,eligible=eligible,history=hist(db,u,'purchase',pid))
    @app.post('/suppliers/purchases/{pid:int}/action')
    async def purchase_action(pid:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request,True);p=fetch(db,u,SupplyPurchase,pid);f=await request.form();check_version(p,f);action=choice(f,'action',('approve','quote','order','receive','cancel'));d=deepcopy(p.data)
        if action=='approve' and p.state=='draft':
            d['approval']={'name':u.name,'date':date.today().isoformat(),'note':text(f,'note')};p.state='approved';label='Requisitos aprovados'
        elif action=='quote' and p.state=='approved':
            s=fetch(db,u,Supplier,integer(f,'supplier_id',1,2147483647));
            if s.category!=d['category']:raise HTTPException(400,'Categoria incompatível')
            try:
                price=Decimal(text(f,'price',30).replace(',','.'))
                if not price.is_finite() or price<0 or price>Decimal('999999999') or price!=price.quantize(Decimal('.01')):raise ValueError()
            except (ValueError,InvalidOperation):raise HTTPException(400,'Valor inválido; use até duas casas decimais')
            q=dict(id=len(d['quotes'])+1,supplier_id=s.id,supplier=s.name,scope=s.scope,price=format(price,'.2f'),delivery=text(f,'delivery',150),terms=text(f,'terms'),technical=choice(f,'technical',('yes','no')),reference=text(f,'reference',300));d['quotes'].append(q);label='Proposta registrada'
        elif action=='order' and p.state=='approved':
            qid=integer(f,'quote_id',1,2147483647);q=next((q for q in d['quotes'] if q['id']==qid),None)
            if not q or q['technical']!='yes':raise HTTPException(400,'Proposta sem atendimento técnico')
            s=fetch(db,u,Supplier,q['supplier_id']);
            if s.category!=d['category'] or supplier_state(s)!='approved':raise HTTPException(409,'Fornecedor sem aprovação vigente nesse escopo')
            d['order']={**q,'reason':text(f,'reason'),'date':date.today().isoformat(),'approver':u.name,'email':s.email};p.state='ordered';label='Ordem aprovada'
        elif action=='receive' and p.state in ('ordered','rejected'):
            checks=[choice(f,'check_'+str(i),('pass','fail')) for i in range(len(d['criteria']))];ok=all(v=='pass' for v in checks);d['receipt']=dict(checks=checks,evidence=text(f,'evidence'),action=text(f,'followup',4000,not ok),date=date.today().isoformat(),actor=u.name);p.state='accepted' if ok else 'rejected';label='Recebimento conforme' if ok else 'Recebimento não conforme'
        elif action=='cancel' and p.state in ('draft','approved'):
            d['cancel_reason']=text(f,'note');p.state='cancelled';label='Cancelamento'
        else:raise HTTPException(409,'Ação incompatível com a etapa atual')
        p.data=d;event(db,u,'purchase',p,label,dict(state=p.state,data=d));commit(db);return go('/suppliers/purchases/'+str(pid))
    @app.get('/suppliers/purchases/{pid:int}/output/{kind}')
    def output(pid:int,kind:str,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(db,u,request);p=fetch(db,u,SupplyPurchase,pid);d=p.data
        if kind not in ('rfq','order','rfq-text','order-text'):raise HTTPException(404)
        order=kind.startswith('order')
        if (order and 'order' not in d) or (not order and p.state not in ('approved','ordered','accepted','rejected')):raise HTTPException(409,'Documento ainda indisponível')
        title=('Ordem de compra/serviço' if order else 'Solicitação de orçamento')+' CS-%05d'%p.number
        fields=[('Laboratório',d.get('laboratory',u.organization.name)),('Objeto',d['title']),('Especificações',d['requirements']),('Critérios de aceitação','\n'.join(d['criteria'])),('Competência exigida',d['competence'] or 'Não especificada'),('Atividades nas instalações do fornecedor',d['site'] or 'Não especificadas')]
        if order:
            q=d['order'];fields += [('Fornecedor',q['supplier']),('Escopo aprovado',q['scope']),('Valor total (BRL)',q['price']),('Prazo',q['delivery']),('Condições comerciais',q['terms']),('Referência da proposta',q['reference']),('Aprovado por / data',q['approver']+' / '+q['date'])]
        else:fields += [('Solicitação','Favor informar valor total em BRL, prazo, condições comerciais e evidências de atendimento aos requisitos.')]
        if kind.endswith('-text'):
            body=title+'\n\nPrezados,\n\n'+'\n\n'.join(k+': '+str(v) for k,v in fields)+'\n\nAtenciosamente,\n'+u.organization.name
            return Response(body,media_type='text/plain; charset=utf-8')
        return Response(pdf_document(title,fields),media_type='application/pdf',headers={'Content-Disposition':f'attachment; filename="CS-{p.number:05d}-{kind}.pdf"'})
