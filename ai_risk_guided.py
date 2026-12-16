"""Proposta de risco/oportunidade independente. Somente rascunhos, nunca decisões."""
import json
from fastapi import HTTPException
from .ai_models import AIUsage
TOPIC='risk_guided'
QUESTIONS={'event':'Qual processo e qual risco ou oportunidade deseja avaliar?','context':'Quais são as causas, consequências ou benefícios esperados?','controls':'Quais controles já existem ou quais recursos estão disponíveis?','history':'Qual o histórico, frequência, exposição ou evidências disponíveis?','criteria':'Quais critérios de probabilidade/impacto ou viabilidade/benefício (1–5) o laboratório utiliza?','constraints':'Quais limitações, requisitos e condições de monitoramento devem ser considerados?'}
GROUPS=[('Identificação',{'title':'Título','kind':'Tipo de registro','area':'Área','process':'Processo','description':'Descrição do evento e consequências ou benefícios','controls':'Controles existentes / condições informadas'}),('Avaliação preliminar',{'basis_a':'Probabilidade ou viabilidade: fundamentação e nota apenas se sustentada','basis_b':'Impacto ou benefício: fundamentação e nota apenas se sustentada','decision':'Tratamento ou aproveitamento recomendado (não é decisão)','impartiality':'Medidas propostas para eliminar/minimizar ameaça à imparcialidade'}),('Plano de ações',{'action1':'Ação proposta 1','criteria1':'Resultado esperado 1','action2':'Ação proposta 2','criteria2':'Resultado esperado 2','action3':'Ação proposta 3','criteria3':'Resultado esperado 3'}),('Monitoramento e revisão',{'effectiveness':'Método e critérios para verificar eficácia','review':'Condições e intervalo sugerido para reavaliar','questions':'Informações a confirmar antes da avaliação'})]
FIELDS={k:v for _,group in GROUPS for k,v in group.items()}
AREAS=['impartiality','technical','equipment','personnel','documents','supplier','customer','management','other']
ENUMS={'kind':['risk','opportunity'],'area':AREAS}
INSTRUCTION='''Prepare uma única proposta de cadastro e tratamento para UM risco ou oportunidade prioritário, sem misturar eventos diferentes. Se houver outros eventos relevantes, cite-os brevemente em questions para avaliação separada. kind risk ou opportunity. area conforme enum; impartiality somente para risco. Identifique evento futuro, causa e consequência, ou oportunidade e benefício. Use apenas controles e fatos informados; se não houver controles informados escreva Não informado — confirmar. Para risco fundamente probabilidade e impacto separadamente; para oportunidade fundamente viabilidade e benefício. Só sugira notas 1–5 explicitamente preliminares se os critérios e evidências sustentarem cada nota; caso contrário peça dados específicos. Não atribua aceitabilidade automaticamente. Ameaça à imparcialidade exige medidas de eliminação/minimização e identificação contínua. Proponha até três ações distintas, proporcionais, e critérios verificáveis. Proponha monitoramento, evidências e revisão; não declare eficácia, resultado realizado, responsáveis, datas ou encerramento. Sugestões para execução futura no infinitivo. Português brasileiro direto, sem Markdown. Título/processo até 220 caracteres, ações até 300, outros campos até 900. Deixe campos opcionais vazios quando não pertinentes; actionN e criteriaN devem estar juntos.'''
def schema():
 return {'type':'object','properties':{k:dict(type='string',description=v,**({'enum':ENUMS[k]} if k in ENUMS else {})) for k,v in FIELDS.items()},'required':list(FIELDS),'additionalProperties':False}
def validate(fields):
 if not isinstance(fields,dict) or set(fields)!=set(FIELDS):raise ValueError('Campos inválidos')
 out={}
 for k,v in fields.items():
  cap=220 if k in ('title','process') else 300 if k.startswith('action') else 4000
  if not isinstance(v,str) or len(v)>cap:raise ValueError('Campo inválido: '+k)
  out[k]=v.strip()
 if any(out[k] not in vals for k,vals in ENUMS.items()) or out['kind']=='opportunity' and out['area']=='impartiality':raise ValueError('Tipo/área inválidos')
 if not all(out[k] for k in ('title','process','description','controls')):raise ValueError('Identificação incompleta')
 for n in (1,2,3):
  if bool(out['action'+str(n)])!=bool(out['criteria'+str(n)]):raise ValueError('Ação/critério incompletos')
 return out

def parse_draft(db,u,raw,existing=None):
 if not raw:return None
 if len(raw)>100000:raise HTTPException(400,'Rascunho muito grande')
 try:
  item=json.loads(raw);rid=item['usage_id'];fields=validate(item['fields'])
  if type(rid) is not int or rid<=0:raise ValueError
 except (ValueError,TypeError,KeyError):raise HTTPException(400,'Rascunho de IA inválido')
 q=db.query(AIUsage).filter_by(id=rid,org_id=u.org_id,topic=TOPIC,state='completed')
 if not existing or existing.get('usage_id')!=rid:q=q.filter_by(user_id=u.id)
 usage=q.first()
 if not usage:raise HTTPException(403,'Consulta de IA não pertence ao usuário ou não foi concluída')
 return {'usage_id':rid,'fields':fields,'model':usage.model,'mode':usage.mode,'generated_by':usage.user_id,'edited_by':u.id}
