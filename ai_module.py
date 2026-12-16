import json, math, os, re
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import requests
from fastapi import Depends, HTTPException, Request, Form
from fastapi.responses import RedirectResponse
from sqlalchemy import func, or_, case
from sqlalchemy.orm import Session
from .database import get_db
from .models import Organization, User, PlatformAdmin
from .ai_models import AISettings, AIClient, AIUsage
from . import ai_guided as guided
from . import ai_risk_guided as risk_guided
from . import ai_personnel_guided as personnel_guided
from . import ai_equipment_guided as equipment_guided
from . import ai_activity_batch as activity_batch
GUIDED={activity_batch.TOPIC:activity_batch,equipment_guided.TOPIC:equipment_guided,equipment_guided.DOCUMENT_TOPIC:equipment_guided,guided.TOPIC:guided,risk_guided.TOPIC:risk_guided,personnel_guided.TOPIC:personnel_guided,personnel_guided.DOCUMENT_TOPIC:personnel_guided}
from .ai_guidance import TOPICS, FIELDS, DEMOS, VERSION, FIELD_ONLY, fields_for, schema_for, instructions_for

# Standard undiscounted USD/1M; conservative reference rates, not provider invoice.
RATES={'gpt-6-luna':(.10,.50),'gpt-6.1-terra':(1.,5.),'gpt-6.2-sol':(2.,10.),'gpt-6.1-sol':(2.,10.),'gpt-5.6-terra':(2.,12.),'gpt-5.6-luna':(.20,1.20),'gpt-5.4-mini-2026-03-17':(.75,4.50),'gpt-5.4-2026-03-05':(2.50,15.)}
FREE_GROUP={'gpt-6-luna':'small','gpt-6.1-sol':'small','gpt-5.4-2026-03-05':'small','gpt-5.6-terra':'large','gpt-5.6-luna':'large','gpt-5.4-mini-2026-03-17':'large'}
MAX_OUTPUT=4000
MAX_TEXT=5000
ENDPOINT='https://api.openai.com/v1/responses'
TERM='09921-1'
ERRORS={'invalid_api_key':'Chave inválida ou revogada.','insufficient_quota':'Saldo ou cota da API insuficiente.','credit_balance_exhausted':'Saldo de créditos insuficiente.','model_not_found':'Modelo não encontrado ou não autorizado.','rate_limit_exceeded':'Limite de taxa da API atingido.','invalid_request_error':'Parâmetros da requisição rejeitados.','permission_denied':'Permissão insuficiente na chave/projeto.','unsupported_parameter':'Parâmetro não suportado pelo modelo.','invalid_value':'Valor de parâmetro inválido.','invalid_json_schema':'Formato de resposta rejeitado.','timeout':'Tempo de resposta excedido; consumo ainda não confirmado.','network':'Falha de comunicação; consumo ainda não confirmado.','incomplete':'Resposta incompleta; verifique o limite de saída.','invalid_response':'Resposta fora do formato esperado.','provider_http':'Erro HTTP do provedor; confira o código.','unknown':'Falha não identificada; consumo ainda não confirmado.','manual_no_usage':'Sem consumo, conciliado pelo Super Master.'}
class ProviderError(Exception):
    def __init__(self,code='unknown',status=None,request_id=None):
        self.code=code if code in ERRORS else 'provider_http';self.status=status;self.request_id=safe_id(request_id)
        super().__init__(self.code)
def safe_id(value):return value[:160] if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_\-]{1,160}',value) else None
def month():return datetime.now(timezone.utc).strftime('%Y-%m')
def utcnow():return datetime.now(timezone.utc).replace(tzinfo=None)
def key(mode='private'):return os.environ.get('SGQIA_OPENAI_FREE_API_KEY' if mode=='free' else 'SGQIA_OPENAI_API_KEY','').strip()
def keys_ok(mode):return bool(key(mode) and (not key('private') or not key('free') or key('private')!=key('free')))
def dollars(n):return f'{n/1000000:.4f}'
def money(raw):
    try:
        v=Decimal(raw)
        if not v.is_finite() or not 0<=v<=10000 or v!=v.quantize(Decimal('0.01')):raise ValueError
        return int(v*1000000)
    except (InvalidOperation,ValueError,OverflowError):raise HTTPException(400,'Orçamento inválido (USD, até duas casas decimais).')
def totals(db,oid=None,mode='private'):
    q=db.query(func.count(AIUsage.id),func.coalesce(func.sum(AIUsage.charged),0),func.coalesce(func.sum(AIUsage.input_tokens),0),func.coalesce(func.sum(AIUsage.output_tokens),0)).filter(AIUsage.period==month(),AIUsage.mode==mode,AIUsage.state!='rejected')
    if oid is not None:q=q.filter_by(org_id=oid)
    return tuple(map(int,q.one()))
def split_totals(db,mode):
    q=db.query(AIUsage).filter_by(period=month(),mode=mode)
    return (int(q.filter(AIUsage.state.in_(['completed','invalid_response'])).with_entities(func.coalesce(func.sum(AIUsage.charged),0)).scalar()),int(q.filter(AIUsage.state.in_(['reserved','uncertain'])).with_entities(func.coalesce(func.sum(AIUsage.charged),0)).scalar()))
def daily(db,group):
    # Pending reservations from previous days also count until reconciled.
    start=utcnow().replace(hour=0,minute=0,second=0,microsecond=0)
    models=[m for m,g in FREE_GROUP.items() if g==group]
    q=db.query(func.coalesce(func.sum(case((AIUsage.state.in_(['reserved','uncertain']),AIUsage.token_reserve),else_=func.coalesce(AIUsage.input_tokens,0)+func.coalesce(AIUsage.output_tokens,0))),0)).filter(AIUsage.mode=='free',AIUsage.model.in_(models),AIUsage.state!='rejected',or_(AIUsage.created_at>=start,AIUsage.finished_at>=start,AIUsage.state.in_(['reserved','uncertain'])))
    return int(q.scalar())
def lock(db):
    if db.query(AISettings).filter_by(id=1).update({AISettings.id:1},synchronize_session=False)!=1:
        db.rollback();raise HTTPException(409,'Configure a IA no Super Master primeiro.')
    db.expire_all();return db.get(AISettings,1)
def payload(topic,text,model):
    return {'model':model,'instructions':instructions_for(topic), 'input':json.dumps({'contexto_informado':text},ensure_ascii=False),'store':False,'max_output_tokens':16000 if topic==activity_batch.TOPIC else 6000 if topic in GUIDED else MAX_OUTPUT,'reasoning':{'effort':'low'},'service_tier':'default','text':{'format':{'type':'json_schema','name':'sgqia_advice','strict':True,'schema':GUIDED[topic].schema() if topic in GUIDED else schema_for(topic)}}}
def cost(model,inp,out):
    a,b=RATES[model];return math.ceil(inp*a+out*b)
def input_bound(p):return len(json.dumps(p,ensure_ascii=False).encode('utf-8'))+2048
def estimate(p):return cost(p['model'],input_bound(p),p['max_output_tokens'])
def reason(db,g,c):
    if not g:return 'Configuração global ausente.'
    if not c or not c.enabled or not c.real_allowed:return 'Consulta externa não habilitada para o laboratório.'
    mode=c.mode
    if mode not in ('private','free'):return 'Modalidade inválida.'
    if mode=='free':
        if not g.free_enabled or not c.free_allowed:return 'Modalidade gratuita não habilitada pelo Super Master.'
        if not c.free_consent:return 'Aceite de compartilhamento do Master pendente.'
        if g.free_model not in FREE_GROUP:return 'Modelo gratuito inválido.'
    else:
        if not g.enabled:return 'Chamadas privadas desabilitadas pelo Super Master.'
        if not c.consent:return 'Autorização do Master pendente.'
        if g.model not in RATES:return 'Modelo privado inválido.'
    if not keys_ok(mode):return 'Chave ausente ou chaves não independentes.'
    n,used,*_=totals(db,c.org_id,mode);_,global_used,*_=totals(db,mode=mode)
    if mode=='private' and (n>=c.quota or used>=c.budget or global_used>=g.budget):return 'Franquia ou orçamento privado atingido.'
    if mode=='free':
        group=FREE_GROUP[g.free_model];cap=g.free_small_limit if group=='small' else g.free_large_limit
        if daily(db,group)>=cap or global_used>=g.free_budget:return 'Limite global de segurança da modalidade gratuita atingido.'
    return None
def reserve(db,u,topic,text,expected_mode=None):
    g=lock(db);c=db.get(AIClient,u.org_id);why=reason(db,g,c)
    if why:db.rollback();raise HTTPException(429 if 'atingido' in why else 403,why)
    mode=c.mode
    if topic in ('knowledge_question',personnel_guided.DOCUMENT_TOPIC,equipment_guided.DOCUMENT_TOPIC,activity_batch.TOPIC) and (mode!='private' or expected_mode!='private'):db.rollback();raise HTTPException(403,'Consulta documental exclusiva da modalidade privada.')
    if expected_mode is not None and expected_mode!=mode:db.rollback();raise HTTPException(409,'A modalidade mudou. Reabra a página e confirme novamente o envio.')
    model=g.free_model if mode=='free' else g.model
    p=payload(topic,text,model);amount=estimate(p);n,used,*_=totals(db,u.org_id,mode);_,global_used,*_=totals(db,mode=mode)
    tr=input_bound(p)+p['max_output_tokens']
    if mode=='free':
        group=FREE_GROUP[model];cap=g.free_small_limit if group=='small' else g.free_large_limit
        denied=daily(db,group)+tr>cap or global_used+amount>g.free_budget
    else:denied=n>=c.quota or used+amount>c.budget or global_used+amount>g.budget
    if denied:db.rollback();raise HTTPException(429,'Franquia ou orçamento insuficiente; o restante do SGQIA continua disponível.')
    r=AIUsage(org_id=u.org_id,user_id=u.id,period=month(),topic=topic,model=model,prompt_version='activity-batch-1' if topic==activity_batch.TOPIC else 'equipment-document-1' if topic==equipment_guided.DOCUMENT_TOPIC else equipment_guided.VERSION if topic==equipment_guided.TOPIC else 'personnel-document-1' if topic==personnel_guided.DOCUMENT_TOPIC else personnel_guided.VERSION if topic==personnel_guided.TOPIC else 'risk-guided-1' if topic==risk_guided.TOPIC else 'guided-1' if topic==guided.TOPIC else VERSION,state='reserved',reserved=amount,charged=amount,mode=mode,token_reserve=tr)
    db.add(r);db.flush();rid=r.id;db.commit();return rid,p

def provider_error(r):
    try:
        e=r.json().get('error',{});code=e.get('code') or e.get('type') or 'provider_http'
    except Exception:code='provider_http'
    return ProviderError(code,r.status_code,r.headers.get('x-request-id'))
def request_provider(p,mode='private'):
    # Fixed HTTPS origin. No retries, redirects, tools or fallback across modes.
    if not keys_ok(mode):raise ProviderError('invalid_api_key')
    try:
        with requests.Session() as s:
            s.trust_env=False
            r=s.post(ENDPOINT,headers={'Authorization':'Bearer '+key(mode),'Content-Type':'application/json'},json=p,timeout=(8,120),allow_redirects=False)
            if not 200<=r.status_code<300:raise provider_error(r)
            data=r.json()
            if isinstance(data,dict):data['_sgq_request_id']=safe_id(r.headers.get('x-request-id'))
            return data
    except requests.Timeout:raise ProviderError('timeout') from None
    except requests.RequestException:raise ProviderError('network') from None

def reconcile(db,rid,data):
    r=db.get(AIUsage,rid);answer=None;r.finished_at=utcnow()
    if isinstance(data,ProviderError):
        r.error_code=data.code;r.http_status=data.status;r.request_id=data.request_id
        # Only explicit admission rejection, not generic 429/400 or network errors.
        if data.status in (400,401,403,404,429) and data.code in {'invalid_api_key','insufficient_quota','credit_balance_exhausted','model_not_found','permission_denied','rate_limit_exceeded','invalid_request_error','unsupported_parameter','invalid_value','invalid_json_schema'}:
            r.state='rejected';r.charged=0
        else:r.state='uncertain'
        db.commit();return None
    if not isinstance(data,dict):r.state='uncertain';r.error_code='unknown';db.commit();return None
    usage=data.get('usage')
    if not isinstance(usage,dict):usage={}
    a,b=usage.get('input_tokens'),usage.get('output_tokens')
    if type(a) is int and type(b) is int and 0<=a<=1000000 and 0<=b<=1000000:
        r.input_tokens=a;r.output_tokens=b;r.charged=cost(r.model,a,b);r.state='invalid_response'
    else:r.state='uncertain'
    r.provider_id=safe_id(data.get('id'));r.request_id=safe_id(data.get('_sgq_request_id'))
    try:
        if data.get('status')!='completed' or r.state=='uncertain':raise ValueError
        texts=[c['text'] for m in data['output'] if m['type']=='message' for c in m['content'] if c['type']=='output_text']
        if len(texts)!=1:raise ValueError
        answer=json.loads(texts[0])
        if r.topic in GUIDED:answer=GUIDED[r.topic].validate(answer)
        elif not isinstance(answer,dict) or set(answer)!=set(fields_for(r.topic)) or any(not isinstance(v,str) or len(v)>4000 for v in answer.values()) or not answer[next(iter(fields_for(r.topic)))].strip():raise ValueError
        r.state='completed'
    except (ValueError,KeyError,TypeError,AttributeError):answer=None;r.error_code='incomplete' if data.get('status')=='incomplete' else 'invalid_response'
    db.commit();return answer

def client_enabled(db,u):
    c=db.get(AIClient,u.org_id);return bool(c and c.enabled)
def register_ai_routes(app,require_user,require_platform_admin,ctx,platform_ctx,render,user_has_module,log,platform_log):
    def guard(db,u,topic,req):
        if req.session.get('impersonating') or topic not in TOPICS or topic in ('knowledge_question',personnel_guided.DOCUMENT_TOPIC,equipment_guided.TOPIC,equipment_guided.DOCUMENT_TOPIC,activity_batch.TOPIC) or u.role not in ('master','manager') or not user_has_module(db,u,TOPICS[topic][0],manage=True) or not client_enabled(db,u):raise HTTPException(403,'Assistente indisponível para este perfil ou laboratório.')
    def pilot(req,db,u,topic,**kw):
        c=db.get(AIClient,u.org_id);g=db.get(AISettings,1);why=reason(db,g,c);n,used,*_=totals(db,u.org_id,c.mode)
        choices={k:v for k,v in TOPICS.items() if user_has_module(db,u,v[0],manage=True) and (k not in FIELD_ONLY or k==topic)}
        help_text={'nc_description':'Informe o que aconteceu e as evidências observadas.','nc_impact':'Informe a extensão do desvio, os resultados afetados e as ações já tomadas.','nc_cause':'Informe os fatos conhecidos e o que já foi investigado.','nc_action':'Informe as causas demonstradas e as ações já propostas, se houver.','risk_identify':'Descreva o processo e seus controles.','risk_review':'Informe o risco, os controles atuais, o histórico e os critérios da escala.','opportunity':'Informe a oportunidade, os recursos disponíveis e o benefício pretendido.'}.get(topic,'Informe os fatos e critérios pertinentes a este campo.')
        response=render('ai_pilot_09920.html',ctx(req,db,active_module=TOPICS[topic][0],topic=topic,topics=choices,help_text=help_text,fields=fields_for(topic),accepted=bool(c.free_consent if c.mode=='free' else c.consent),real=not why,why=why,remaining=max(0,c.quota-n),used=dollars(used),client=c,free_available=bool(g and g.free_enabled and c.free_allowed),term=TERM,**kw));response.headers['Cache-Control']='no-store';return response
    def admin_view(request,db,diagnostic=None):
        g=db.get(AISettings,1);rows=[]
        for o in db.query(Organization).order_by(Organization.name).all():
            c=db.get(AIClient,o.id);n,used,inp,out=totals(db,o.id);fn,fu,fi,fo=totals(db,o.id,'free');rows.append(dict(o=o,c=c,n=n,used=dollars(used),fn=fn,fu=dollars(fu),ft=fi+fo,percent=min(100,round(n*100/c.quota)) if c and c.quota else 0))
        n,used,inp,out=totals(db);fn,fu,fi,fo=totals(db,mode='free');recent=db.query(AIUsage).order_by(AIUsage.id.desc()).limit(50).all()
        labels={o.id:o.name for o in db.query(Organization).all()};pc,pr=split_totals(db,'private');fc,fr=split_totals(db,'free')
        return render('ai_admin_09920.html',platform_ctx(request,db,g=g,rows=rows,configured=keys_ok('private'),free_configured=keys_ok('free'),rates=RATES,free_rates={m:RATES[m] for m in FREE_GROUP},total=n,used=dollars(used),inp=inp,out=out,recent=recent,labels=labels,topics=TOPICS,dollars=dollars,period=month(),global_percent=min(100,round(used*100/g.budget)) if g and g.budget else 0,private_cost=dollars(pc),private_reserve=dollars(pr),free_cost=dollars(fc),free_reserve=dollars(fr),free_total=fn,daily_small=daily(db,'small'),daily_large=daily(db,'large'),diagnostic=diagnostic,errors=ERRORS,now=utcnow()))
    @app.get('/platform/ai')
    def admin_home(request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
        return admin_view(request,db)
    @app.post('/platform/ai/settings')
    def admin_settings(request:Request,enabled:bool=Form(False),model:str=Form(...),budget:str=Form(...),db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
        if model not in RATES:raise HTTPException(400,'Modelo inválido')
        amount=money(budget);g=db.get(AISettings,1)
        if g:g=lock(db)
        else:g=AISettings(id=1);db.add(g)
        g.enabled=enabled;g.model=model;g.budget=amount;platform_log(db,admin,'ai_global_settings',details=f'enabled={enabled}; model={model}; budget_usd={dollars(amount)}');db.commit();return RedirectResponse('/platform/ai',303)
    @app.post('/platform/ai/free-settings')
    def free_settings(request:Request,enabled:bool=Form(False),attest:bool=Form(False),model:str=Form(...),small:int=Form(...),large:int=Form(...),budget:str=Form(...),db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
        if model not in FREE_GROUP or not 0<=small<=250000 or not 0<=large<=2500000:raise HTTPException(400,'Modelo ou limite diário inválido.')
        if enabled and (not attest or not keys_ok('free') or not key('private')):raise HTTPException(400,'Confirme a adesão do projeto FREE e a independência das duas chaves.')
        amount=money(budget);g=lock(db);g.free_enabled=enabled;g.free_model=model;g.free_small_limit=small;g.free_large_limit=large;g.free_budget=amount
        platform_log(db,admin,'ai_free_settings',details=f'enabled={enabled}; model={model}; daily={small}/{large}; exposure_usd={dollars(amount)}; provider_sharing_attested={attest}; term={TERM}');db.commit();return RedirectResponse('/platform/ai',303)
    @app.post('/platform/ai/client/{oid}')
    def admin_client(oid:int,request:Request,enabled:bool=Form(False),real_allowed:bool=Form(False),free_allowed:bool=Form(False),quota:int=Form(...),budget:str=Form(...),db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
        if not 0<=quota<=10000:raise HTTPException(400,'Franquia inválida')
        amount=money(budget);lock(db)
        if not db.get(Organization,oid):raise HTTPException(404)
        c=db.get(AIClient,oid)
        if not c:c=AIClient(org_id=oid,consent=False,free_consent=False,mode='private');db.add(c)
        if not enabled or not real_allowed:c.consent=False;c.free_consent=False
        if not free_allowed:c.free_consent=False
        c.enabled=enabled;c.real_allowed=real_allowed;c.free_allowed=free_allowed;c.quota=quota;c.budget=amount;platform_log(db,admin,'ai_client_settings',org_id=oid,details=f'enabled={enabled}; external={real_allowed}; free={free_allowed}; quota={quota}; budget_usd={dollars(amount)}');db.commit();return RedirectResponse('/platform/ai',303)
    @app.post('/platform/ai/diagnose')
    def diagnose(request:Request,mode:str=Form(...),db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
        g=db.get(AISettings,1)
        if mode not in ('private','free') or not g:raise HTTPException(400,'Configure o modelo primeiro.')
        model=g.free_model if mode=='free' else g.model
        if model not in RATES or not keys_ok(mode):raise HTTPException(400,'Modelo ou chave inválida.')
        result='';status=None
        try:
            with requests.Session() as s:
                s.trust_env=False;r=s.get('https://api.openai.com/v1/models/'+model,headers={'Authorization':'Bearer '+key(mode)},timeout=(5,15),allow_redirects=False);status=r.status_code
                if status==200:result='Chave aceita para consulta do modelo. Este teste não gera texto nem confirma saldo ou autorização de geração.'
                else:
                    err=provider_error(r);result=ERRORS[err.code]+f' HTTP {status}. Uma chave restrita pode não permitir leitura de modelos.'
        except requests.RequestException:result='Falha de comunicação com o provedor.'
        platform_log(db,admin,'ai_diagnose',details=f'mode={mode}; model={model}; http={status}');db.commit();return admin_view(request,db,diagnostic=f'{mode}: {result}')
    @app.post('/platform/ai/reconcile/{rid}')
    def manual_reconcile(rid:int,request:Request,proof:str=Form(...),confirm:bool=Form(False),db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
        lock(db);r=db.get(AIUsage,rid)
        if not r or r.state not in ('uncertain','reserved') or not confirm or not 15<=len(proof.strip())<=300:raise HTTPException(400,'Somente falhas incertas comprovadamente sem consumo podem ser conciliadas.')
        if r.created_at>utcnow()-timedelta(minutes=60 if r.state=='reserved' else 10):raise HTTPException(409,'Aguarde a consolidação do faturamento antes de conciliar.')
        platform_log(db,admin,'ai_reconcile_no_usage',org_id=r.org_id,details=f'usage_id={r.id}; previous={r.state}; reserved={r.reserved}; reason={proof.strip()}');r.state='rejected';r.error_code='manual_no_usage';r.charged=0;r.finished_at=utcnow();db.commit();return RedirectResponse('/platform/ai',303)
    @app.get('/ai/assist')
    def home(request:Request,topic:str='nc_description',apply:bool=False,db:Session=Depends(get_db),u:User=Depends(require_user)):
        if topic in GUIDED:raise HTTPException(400,'Use a entrevista no formulário do módulo.')
        guard(db,u,topic,request);return pilot(request,db,u,topic,apply=apply)
    @app.post('/ai/consent')
    def consent(request:Request,topic:str=Form(...),accept:bool=Form(False),mode:str=Form('private'),apply:bool=Form(False),settings:bool=Form(False),db:Session=Depends(get_db),u:User=Depends(require_user)):
        if settings:
            if u.role!='master' or request.session.get('impersonating') or not client_enabled(db,u):raise HTTPException(403)
        else:guard(db,u,topic,request)
        if u.role!='master':raise HTTPException(403)
        g=lock(db);c=db.get(AIClient,u.org_id)
        if mode not in ('private','free') or (accept and (not c.real_allowed or (mode=='free' and (not g.free_enabled or not c.free_allowed)))):raise HTTPException(403)
        # Revoke other mode on switch; never inherit private consent as shared consent.
        c.mode=mode;c.consent=bool(accept and mode=='private');c.free_consent=bool(accept and mode=='free')
        log(db,u.org_id,u.id,'ai_consent','organization',u.org_id,f'{mode}; '+('autorizado' if accept else 'revogado')+f'; termo={TERM}');db.commit();return RedirectResponse('/ai/settings' if settings else '/ai/assist?topic='+topic+('&apply=true' if apply else ''),303)
    @app.post('/ai/assist')
    def assist(request:Request,topic:str=Form(...),mode:str=Form(...),context:str=Form(''),confirm:bool=Form(False),expected_mode:str=Form('private'),apply:bool=Form(False),db:Session=Depends(get_db),u:User=Depends(require_user)):
        if topic in GUIDED:raise HTTPException(400,'Use a entrevista no formulário do módulo.')
        guard(db,u,topic,request)
        if mode=='demo':return pilot(request,db,u,topic,answer=DEMOS[topic],demo=True,apply=apply)
        if mode!='real' or not confirm or not 20<=len(context.strip())<=MAX_TEXT:raise HTTPException(400,'Confirme o envio e informe contexto anonimizado (20 a 5000 caracteres).')
        try:rid,p=reserve(db,u,topic,context.strip(),expected_mode)
        except HTTPException as exc:
            response=pilot(request,db,u,topic,error=str(exc.detail),context_text=context,apply=apply)
            response.status_code=exc.status_code;return response
        actual=db.get(AIUsage,rid).mode;db.rollback()
        try:data=request_provider(p,actual)
        except ProviderError as exc:data=exc
        except Exception:data=None
        answer=reconcile(db,rid,data);r=db.get(AIUsage,rid)
        error=None if answer else 'Não foi possível obter uma sugestão válida. '+ERRORS.get(r.error_code,'Consumo a conciliar.')+(' Solicitação restituída.' if r.state=='rejected' else ' Consumo estimado ou reservado até conciliação.')
        return pilot(request,db,u,topic,answer=answer,demo=False,error=error,rid=rid,context_text=context,request_mode=actual,apply=apply)

    @app.get('/ai/settings')
    def client_settings(request:Request,db:Session=Depends(get_db),u:User=Depends(require_user)):
        if u.role!='master' or request.session.get('impersonating'):raise HTTPException(403)
        c=db.get(AIClient,u.org_id);g=db.get(AISettings,1)
        n,used,*_=totals(db,u.org_id);fn,fu,fi,fo=totals(db,u.org_id,'free')
        response=render('ai_client_09923.html',ctx(request,db,client=c,g=g,private_n=n,private_used=dollars(used),free_n=fn,free_tokens=fi+fo,free_theory=dollars(fu),remaining=max(0,c.quota-n) if c else 0,why=reason(db,g,c),free_available=bool(g and c and g.free_enabled and c.free_allowed),term=TERM));response.headers['Cache-Control']='no-store';return response
    @app.post('/ai/guided')
    def guided_call(request:Request,context:str=Form(...),confirm:bool=Form(False),expected_mode:str=Form(...),topic:str=Form(guided.TOPIC),db:Session=Depends(get_db),u:User=Depends(require_user)):
        if topic not in GUIDED:raise HTTPException(400,'Entrevista inválida')
        guard(db,u,topic,request)
        flow=GUIDED[topic]
        if not confirm or len(context)>MAX_TEXT:raise HTTPException(400,'Confirme o envio de contexto anonimizado (até 5000 caracteres).')
        try:
            answers=json.loads(context)
            if not isinstance(answers,dict) or set(answers)!=set(flow.QUESTIONS) or any(not isinstance(v,str) or len(v)>1500 for v in answers.values()) or len(answers['event'].strip())<20:raise ValueError
        except (ValueError,TypeError):raise HTTPException(400,'Responda à entrevista; descreva o evento com pelo menos 20 caracteres.')
        # Send only explicitly entered, reviewed answers; never fetch a case or records.
        prompt=json.dumps({flow.QUESTIONS[k]:v.strip() for k,v in answers.items()},ensure_ascii=False)
        rid,p=reserve(db,u,topic,prompt,expected_mode)
        actual=db.get(AIUsage,rid).mode;db.rollback()
        try:data=request_provider(p,actual)
        except ProviderError as exc:data=exc
        except Exception:data=None
        answer=reconcile(db,rid,data);r=db.get(AIUsage,rid)
        from fastapi.responses import JSONResponse
        if not answer:return JSONResponse({'error':ERRORS.get(r.error_code,'Consumo a conciliar.'),'state':r.state},status_code=422,headers={'Cache-Control':'no-store'})
        return JSONResponse({'usage_id':rid,'fields':answer,'mode':actual},headers={'Cache-Control':'no-store'})
