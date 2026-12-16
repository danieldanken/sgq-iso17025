"""Propostas metrológicas, sem aprovação nem lançamento de registros."""
TOPIC='equipment_guided'
DOCUMENT_TOPIC='equipment_document_preview'
VERSION='equipment-guided-1'
QUESTIONS={
 'event':'Qual equipamento ou grandeza e qual decisão técnica precisa preparar? (sem identificação confidencial)',
 'usage':'Uso previsto, faixa, resolução, métodos e condições de uso; quais resultados dependem do equipamento?',
 'controls':'Controles existentes, periodicidades, histórico de deriva, frequência de uso, transporte e condições ambientais.',
 'criteria':'Critérios de aceitação, tolerâncias, contribuição à incerteza e regra de decisão já definida; informe unidades.',
 'certificate':'Dados numéricos anonimizados do certificado ou checagem: pontos, erros, correções, incertezas, fator k, rastreabilidade e limites.',
 'impact':'Desvios, última evidência satisfatória, intervenções, período e resultados possivelmente afetados.'
}
FIELDS={
 'scope':'Uso previsto e adequação ao método',
 'calibration':'Calibração, rastreabilidade e periodicidade proposta',
 'checks':'Checagens intermediárias, manutenção e gatilhos de revisão',
 'criteria':'Critérios de aceitação e regra de decisão',
 'certificate':'Análise preliminar dos dados de calibração/checagem',
 'release':'Elementos para avaliação técnica da liberação',
 'impact':'Desvios e avaliação de impacto em resultados anteriores',
 'questions':'Lacunas e verificações antes da decisão'
}
INSTRUCTION="""Prepare uma proposta de gestão metrológica para um equipamento, considerando 6.4, 6.5, 7.6, 7.7, 7.10 e 8.5 da ISO/IEC 17025:2017 apenas quando pertinentes. Diferencie calibração, verificação intermediária e manutenção. Justifique intervalos com criticidade, uso, estabilidade, histórico e requisitos do método; não invente periodicidade normativa, erro máximo admissível, faixa, resultados nem exigência de RBC. Se faltam dados para definir limites ou intervalos, indique como obtê-los. Não confunda erro com incerteza nem correção com erro; se os dados permitirem, apresente comparação preliminar com unidades e regra de decisão informada, explicitando hipóteses, sem declarar conformidade, aprovação, adequação definitiva ou liberação. Considere rastreabilidade, pontos/faixa, incerteza, correções e condições do certificado. Se houver desvio, proponha retirada de uso quando pertinente, identificação do intervalo potencialmente afetado, avaliação de resultados emitidos e pendentes e encaminhamento ao trabalho não conforme; não declare impacto inexistente sem evidências. Cada campo até 1200 caracteres, em português brasileiro, propostas condicionais e verificáveis; não invente registros, resultados, responsáveis ou datas. Não execute decisões."""
def schema():
 return {'type':'object','properties':{k:{'type':'string','description':v+' (até 1200 caracteres)'} for k,v in FIELDS.items()},'required':list(FIELDS),'additionalProperties':False}
def validate(fields):
 if not isinstance(fields,dict) or set(fields)!=set(FIELDS):raise ValueError('Campos inválidos')
 if any(not isinstance(v,str) or len(v)>1200 for v in fields.values()):raise ValueError('Campo inválido')
 out={k:v.strip() for k,v in fields.items()}
 if not all(out[k] for k in ('scope','calibration','checks','criteria','release','questions')):raise ValueError('Proposta incompleta')
 return out
