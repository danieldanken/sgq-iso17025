"""Proposta integrada de tratamento. Não é evidência nem decisão técnica."""
import json
from fastapi import HTTPException
from .ai_models import AIUsage

TOPIC='nc_guided'
QUESTIONS={
 'event':'O que aconteceu? Qual requisito ou critério não foi atendido?',
 'evidence':'Como foi identificado? Quais fatos e evidências estão disponíveis?',
 'scope':'Quais atividades, resultados ou relatórios podem ter sido afetados?',
 'containment':'O que já foi feito? Houve interrupção, retenção ou comunicação?',
 'investigation':'O que já foi investigado? Existe causa demonstrada ou histórico de repetição?',
 'criteria':'Quais critérios internos, controles e condições de avaliação devem ser considerados?'
}
GROUPS=[('Identificação',{'title':'Título da ocorrência','description':'Descrição objetiva da NC','kind':'Tipo sugerido','origin':'Origem sugerida','classification':'Classificação sugerida e fundamento','requirements':'Requisitos potencialmente relacionados'}),('Contenção e impacto',{'containment':'Contenção e ações imediatas','risk':'Risco e abrangência','impact':'Impacto em resultados anteriores','acceptability':'Critérios para decidir aceitabilidade (não é decisão)','customer':'Comunicação / recolhimento','resume':'Condições de retomada'}),('Decisão sobre ação corretiva',{'decision':'Recomendação fundamentada de ação corretiva'}),('Análise de causas',{'analysis':'Investigação proposta','root':'Hipóteses a confirmar (não são causas confirmadas)','similar':'Busca de ocorrências similares','risk_update':'Riscos e mudanças no SGQ'}),('Plano de ações',{'action1':'Ação proposta 1','criteria1':'Resultado esperado 1','action2':'Ação proposta 2','criteria2':'Resultado esperado 2','action3':'Ação proposta 3','criteria3':'Resultado esperado 3'}),('Eficácia e encerramento',{'eff_method':'Método e critério de eficácia','eff_detail':'Evidências necessárias para avaliar eficácia','closure':'Condições necessárias para encerrar','changes':'Mudanças no SGQ a considerar'}),('Risco ou oportunidade relacionado',{'ro_kind':'Tipo sugerido (risk, opportunity ou none)','ro_area':'Área sugerida','ro_title':'Título','ro_process':'Processo','ro_description':'Descrição e consequências / benefício','ro_controls':'Controles existentes ou condições informadas','ro_basis':'Fundamentação preliminar de avaliação','ro_action':'Tratamento ou aproveitamento proposto','ro_criteria':'Critério para verificar resultado'}),('Informações pendentes',{'questions':'Perguntas essenciais antes de concluir'})]
FIELDS={k:v for _,fields in GROUPS for k,v in fields.items()}
INSTRUCTION='''Elabore uma proposta integrada, única e prática para preencher uma ficha de não conformidade. Use português brasileiro, frases diretas e específicas ao caso. Use somente fatos informados na descrição. Nos demais campos, diferencie ações realizadas informadas de recomendações ainda não executadas. Não declare causas confirmadas, aceitabilidade, eficácia, retomada ou encerramento sem evidências; nos campos root, acceptability, eff_detail e closure forneça APENAS hipóteses, critérios ou condições a verificar. Nunca preencha responsáveis, datas, resultados, pontuação, decisão final ou evidência não informados. Classifique de forma fundamentada. kind: work (trabalho não conforme), system (NC do SGQ) ou unknown (informação insuficiente); origin: equipment, audit, document, customer, validity, personnel, internal ou other; 7.10 e 8.7 não são equivalentes. Para trabalho não conforme, considere risco, impacto retroativo, aceitabilidade, comunicação/recolhimento e autoridade de retomada; ação corretiva quando houver possibilidade de repetição ou dúvida sobre conformidade do SGQ. Para NC de SGQ avalie causas e ações proporcionais. Proponha até três ações específicas: investigação quando causa não comprovada, ações corretivas condicionadas à causa, critérios verificáveis. Não confunda ação imediata com ação corretiva. Para risco/oportunidade, sugira no máximo um registro prioritário: ro_kind deve ser risk, opportunity ou none; ro_area deve ser impartiality, technical, equipment, personnel, documents, supplier, customer, management ou other; se nenhum registro, ro_area deve ser other; se none, os outros campos ro_ devem ser vazios. Controles existentes só se informados; não atribua notas sem critérios/histórico. Identifique ameaça à imparcialidade se pertinente. Não repita orientações. Campos opcionais vazios se não aplicáveis; título até 220 caracteres, ações até 300, cada outro campo até 900 caracteres. Não use Markdown.'''

def schema():
 return {'type':'object','properties':{k:({'type':'string','enum':['risk','opportunity','none'],'description':label} if k=='ro_kind' else {'type':'string','enum':['work','system','unknown'],'description':label} if k=='kind' else {'type':'string','enum':['equipment','audit','document','customer','validity','personnel','internal','other'],'description':label} if k=='origin' else {'type':'string','enum':['impartiality','technical','equipment','personnel','documents','supplier','customer','management','other'],'description':label} if k=='ro_area' else {'type':'string','description':label}) for k,label in FIELDS.items()},'required':list(FIELDS),'additionalProperties':False}

def validate(fields):
 if not isinstance(fields,dict) or set(fields)!=set(FIELDS):raise ValueError('Campos inválidos')
 result={}
 for k,v in fields.items():
  cap=220 if k in ('title','ro_title','ro_process') else 300 if k in ('action1','action2','action3','ro_action') else 4000
  if not isinstance(v,str) or len(v)>cap:raise ValueError('Campo inválido: '+k)
  result[k]=v.strip()
 if not result['title'] or not result['description'] or result['ro_kind'] not in ('risk','opportunity','none'):raise ValueError('Identificação ou tipo inválido')
 if result['kind'] not in ('work','system','unknown') or result['origin'] not in ('equipment','audit','document','customer','validity','personnel','internal','other') or result['ro_area'] not in ('impartiality','technical','equipment','personnel','documents','supplier','customer','management','other'):raise ValueError('Classificação inválida')
 if result['ro_kind']!='none' and not all(result[k] for k in ('ro_title','ro_process','ro_description')):raise ValueError('Risco sugerido incompleto')
 if result['ro_kind']=='none':
  for k in result:
   if k.startswith('ro_') and k not in ('ro_kind','ro_area'):result[k]=''
  result['ro_area']='other'
 return result

def parse_draft(db,u,raw,existing=None):
 if not raw:return None
 if len(raw)>100000:raise HTTPException(400,'Rascunho muito grande')
 try:
  item=json.loads(raw); rid=item['usage_id']; fields=validate(item['fields'])
  if type(rid) is not int or rid<=0:raise ValueError
 except (ValueError,TypeError,KeyError):raise HTTPException(400,'Rascunho de IA inválido')
 q=db.query(AIUsage).filter_by(id=rid,org_id=u.org_id,topic=TOPIC,state='completed')
 if not existing or existing.get('usage_id')!=rid:q=q.filter_by(user_id=u.id)
 usage=q.first()
 if not usage:raise HTTPException(403,'Consulta de IA não pertence ao usuário ou não foi concluída')
 return {'usage_id':rid,'fields':fields,'model':usage.model,'mode':usage.mode,'generated_by':usage.user_id,'edited_by':u.id,'cycle':1}
