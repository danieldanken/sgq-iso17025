"""Requisitos por categoria, preservando o texto dos snapshots e revisões existentes."""
from fastapi import Form, HTTPException

FIELDS = (
    ('education','Formação'), ('qualification','Qualificação'), ('training','Treinamentos'),
    ('knowledge','Conhecimentos técnicos'), ('skills','Habilidades'), ('experience','Experiência'),
    ('evaluation','Métodos e critérios de avaliação'), ('monitoring','Monitoramento da competência'),
    ('other','Outros requisitos / texto anterior'),
)
MARKER = 'Requisitos estruturados SGQIA — 1'

def split_requirements(text):
    """Never infer categories from legacy text or discard unrecognized content."""
    text = text or ''
    result = {key:'' for key,_ in FIELDS}
    lines = text.split('\n')
    if lines[0] == MARKER:
        idx = 1
        try:
            for key,label in FIELDS:
                if lines[idx] != label+':': raise ValueError()
                idx += 1; parts=[]
                while idx<len(lines) and lines[idx].startswith('  '):
                    parts.append(lines[idx][2:]); idx+=1
                result[key]='\n'.join(parts)
            if idx==len(lines):return result
        except (IndexError,ValueError):pass
    return {**{key:'' for key,_ in FIELDS},'other':text}

def structured_form(requirements: str=Form(''), req_structured: str=Form(''),
                    req_education: str=Form(''), req_qualification: str=Form(''),
                    req_training: str=Form(''), req_knowledge: str=Form(''),
                    req_skills: str=Form(''), req_experience: str=Form(''),
                    req_evaluation: str=Form(''), req_monitoring: str=Form(''),
                    req_other: str=Form('')) -> str:
    if not req_structured:return requirements
    if req_structured!='1':raise HTTPException(400,'Formato de requisitos inválido')
    vals=(req_education,req_qualification,req_training,req_knowledge,req_skills,req_experience,req_evaluation,req_monitoring,req_other)
    vals=[v.replace('\r\n','\n').replace('\r','\n').strip() for v in vals]
    if not any(vals):raise HTTPException(400,'Informe ao menos um requisito de competência')
    if any(len(v)>4000 for v in vals):raise HTTPException(400,'Requisito excede 4000 caracteres')
    lines=[MARKER]
    for (_,label),v in zip(FIELDS,vals):
        lines.append(label+':');lines.extend('  '+line for line in v.split('\n')) if v else None
    # Empty final category must have a parseable, non-trailing-space representation.
    return '\n'.join(lines)
