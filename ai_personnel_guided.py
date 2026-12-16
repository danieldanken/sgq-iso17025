"""Assistência a requisitos de uma atividade; não comprova competência."""
from .personnel_requirements import FIELDS as REQUIREMENTS
TOPIC='personnel_guided'
DOCUMENT_TOPIC='personnel_document_preview'
VERSION='personnel-guided-1'
QUESTIONS={
 'event':'Qual atividade deseja cadastrar? Descreva o que a pessoa deverá executar.',
 'methods':'Quais métodos, equipamentos e documentos de referência são aplicáveis? (somente informação não confidencial)',
 'responsibilities':'Quais responsabilidades, decisões e limites de atuação existem?',
 'prerequisites':'Quais requisitos de formação, experiência e treinamentos já foram definidos?',
 'evaluation':'Como pretende demonstrar a competência? Quais critérios de aceitação já existem?',
 'monitoring':'Como acompanhar a competência e em quais situações reavaliar?'
}
FIELDS={'title':'Nome da atividade',**dict(REQUIREMENTS)}
INSTRUCTION="""Prepare requisitos propostos para UMA atividade, a serem definidos formalmente pelo laboratório, considerando 6.2.2, 6.2.3, 6.2.5 e 6.2.6 da ISO/IEC 17025:2017. Redija textos curtos e diretamente aplicáveis em cada campo. Agrupe tarefas relacionadas numa atividade integrada; diferencie atividades somente quando houver competências, responsabilidades ou autorizações distintas. Os requisitos gerais são definidos por função; deixe education, qualification, training, knowledge, skills e experience vazios, salvo requisito específico explícito e indispensável. não imponha curso, registro profissional, horas ou número de ensaios arbitrários. Se os critérios não foram informados, indique o que o laboratório deve definir, sem inventar exigências de norma ou método. Em evaluation proponha demonstração teórica/prática, evidências observáveis, critérios de avaliação e situações de reprovação, sem afirmar realização. Em monitoring sugira acompanhamento e gatilhos de reavaliação, sem inventar periodicidade obrigatória. Em other indique lacunas e limites de autorização, supervisão e pontos a confirmar. Não declare competência, autorização, avaliação, treinamento ou supervisão realizados. Não inclua pessoas, responsáveis ou datas inventadas. Português brasileiro, sem Markdown. Nome até 220 caracteres; cada requisito até 900 caracteres. Não preencha campos opcionais com texto genérico. Em monitoring deixe vazio se a regra geral do laboratório for suficiente; em other só inclua requisitos adicionais específicos."""
def schema():
 return {'type':'object','properties':{k:{'type':'string','description':v} for k,v in FIELDS.items()},'required':list(FIELDS),'additionalProperties':False}
def validate(fields):
 if not isinstance(fields,dict) or set(fields)!=set(FIELDS):raise ValueError('Campos inválidos')
 out={}
 for k,v in fields.items():
  if not isinstance(v,str) or len(v)>(220 if k=='title' else 900):raise ValueError('Campo inválido: '+k)
  out[k]=v.strip()
 if not out['title'] or not out['evaluation'] :raise ValueError('Proposta incompleta')
 return out
