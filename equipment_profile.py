"""Ficha técnica versionada. Somente dados declarados; não infere conformidade."""
import json
from datetime import date
from fastapi import HTTPException
from .equipment_models import EquipmentProfileRevision

TYPES={'instrument':'Instrumento de medição','auxiliary':'Equipamento auxiliar','standard':'Padrão de medição','reference':'Material de referência','software':'Software','system':'Sistema de medição','other':'Outro'}
OWNERSHIP={'own':'Próprio','rented':'Locado','borrowed':'Emprestado / cedido','third':'De terceiros'}
AVAILABILITY={'available':'Disponível no local declarado','external':'Enviado / indisponível','quarantine':'Em quarentena'}
# (key, label, applicable profiles; empty set = all). Explicit N/A with reason allowed.
FIELDS=[
 ('intended_use','Uso previsto e aplicações',()),
 ('specifications','Especificações e capacidade',()),
 ('work_range','Grandezas, faixa de trabalho e unidades',('instrument','standard','system')),
 ('resolution','Resolução / divisão de escala',('instrument','standard','system')),
 ('acceptance','Critérios de aceitação e regra de decisão',()),
 ('uncertainty','Incerteza máxima requerida / contribuição admissível',('instrument','standard','reference','system')),
 ('calibration_points','Pontos, faixas e requisitos para contratar calibração',('instrument','standard','system')),
 ('calibration_rationale','Justificativa da necessidade ou dispensa de calibração',()),
 ('traceability','Forma de demonstração da rastreabilidade / referências',('instrument','standard','reference','system')),
 ('initial_verification','Referência da evidência de adequação inicial ou retorno ao uso',()),
 ('software_version','Identificação e versão de software / firmware',('instrument','software','system')),
 ('software_validation','Referência da validação e configuração aprovada',('software','system')),
 ('handling','Manuseio, transporte, armazenamento e condições de uso',()),
 ('protection','Proteção contra ajustes não intencionais',()),
 ('maintenance','Instruções de manutenção / referência do plano',()),
 ('event_checks','Verificações associadas ao uso, transporte ou eventos (instruções)',()),
 ('reference_lot','Lote / identificação individual do material de referência',('reference',)),
 ('reference_certificate','Certificado e documentação do material de referência',('reference','standard')),
 ('reference_values','Valores atribuídos, unidades e incertezas',('reference','standard')),
 ('reference_conditions','Condições de conservação, estabilidade e utilização',('reference','standard')),
 ('correction_reference','Referência dos fatores de correção vigentes e de sua implementação',('instrument','standard','system')),
 ('components','Identificação dos componentes e configurações (referência)',('system',)),
 ('external_owner','Proprietário / responsável externo (quando aplicável)',()),
 ('external_verification','Verificação da adequação de equipamento fora do controle permanente',()),
]

def profile_latest(db,eq):
    return db.query(EquipmentProfileRevision).filter_by(org_id=eq.org_id,equipment_id=eq.id).order_by(EquipmentProfileRevision.id.desc()).first()

def data_of(row):
    return json.loads(row.snapshot) if row else {}

def applicable(kind):
    return [k for k,_,types in FIELDS if not types or kind in types]

def profile_missing(data):
    if not data:return ['Tipo e ficha técnica ainda não complementados']
    keys=applicable(data['type'])
    if data['ownership']=='own':keys=[k for k in keys if k not in ('external_owner','external_verification')]
    labels={k:l for k,l,_ in FIELDS}
    missing=[labels[k] for k in keys if not data.get(k)]
    if data['type']=='reference' and not (data.get('reference_expiry') or data.get('expiry_reason')):missing.append('Validade ou justificativa de não aplicabilidade')
    return missing

def profile_blockers(data,today=None):
    today=today or date.today();out=[]
    if data.get('availability') in ('external','quarantine'):out.append('Equipamento indisponível: '+AVAILABILITY[data['availability']])
    if data.get('type')=='reference' and data.get('reference_expiry') and date.fromisoformat(data['reference_expiry'])<today:
        out.append('Material de referência com validade vencida')
    return out

def parse_profile(form, previous):
    kind=str(form.get('type',''));ownership=str(form.get('ownership',''));availability=str(form.get('availability',''))
    if kind not in TYPES or ownership not in OWNERSHIP or availability not in AVAILABILITY:raise HTTPException(400,'Selecione tipo, propriedade e disponibilidade')
    data={'type':kind,'ownership':ownership,'availability':availability}
    for k,_,_ in FIELDS:
        value=str(form.get(k,'')).strip()
        if len(value)>2000:raise HTTPException(400,'Campo técnico excede 2000 caracteres: '+k)
        data[k]=value
    expiry=str(form.get('reference_expiry','')).strip();why=str(form.get('expiry_reason','')).strip()
    if len(why)>600:raise HTTPException(400,'Justificativa de validade extensa')
    if expiry:
        try:expiry=date.fromisoformat(expiry).isoformat()
        except ValueError:raise HTTPException(400,'Validade inválida')
    data['reference_expiry']=expiry if kind=='reference' else ''
    data['expiry_reason']=why if kind=='reference' else ''
    # Keep previous entries for hidden type-specific fields unless explicitly submitted.
    for k,_,types in FIELDS:
        if k not in form and types and kind not in types:data[k]=previous.get(k,'')
    return data
