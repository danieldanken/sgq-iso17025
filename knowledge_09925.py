"""Local retrieval and explicitly authorized private documentary consultation.
Index snapshots are valid only for the official, currently published source.
"""
from __future__ import annotations
from datetime import date, datetime
from pathlib import Path
import hashlib, io, json, re, unicodedata, zipfile
from xml.etree import ElementTree as ET
from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy import Column, Integer, String, DateTime, Text, ForeignKey, or_
from sqlalchemy.orm import Session, defer
from .database import Base, get_db
from .models import Document, DocumentRevision, AuditLog
from .personnel_models import CompetencyActivity
from . import ai_activity_batch as activity_flow
from . import ai_personnel_guided as personnel_flow
from . import ai_equipment_guided as equipment_flow
from .ai_models import AIClient, AISettings, AIUsage
from . import ai_module as ai
from fastapi.responses import JSONResponse
from .services import user_can_access_document, user_has_module, log
from .storage import ROOT
from .equipment_models import LaboratoryEquipment, EquipmentControl

MAX_BYTES=15*1024*1024
MAX_TEXT=150000
MAX_DOCS=1000
MAX_PAGES=150
class KnowledgeDocument(Base):
    __tablename__='sgq_knowledge_documents'
    document_id=Column(Integer,ForeignKey('documents.id',ondelete='CASCADE'),primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id',ondelete='CASCADE'),nullable=False,index=True)
    revision_id=Column(Integer,ForeignKey('document_revisions.id',ondelete='CASCADE'),nullable=False)
    fingerprint=Column(String(200),nullable=False)
    passages=Column(Text,nullable=False)
    search_text=Column(Text,nullable=False)
    indexed_at=Column(DateTime,nullable=False,default=datetime.utcnow)
    indexed_by=Column(Integer,ForeignKey('users.id'),nullable=False)

class KnowledgeAIGrant(Base):
    """Separate opt-in for external private processing, bound to exact indexed revision and bytes."""
    __tablename__='sgq_knowledge_ai_grants'
    document_id=Column(Integer,ForeignKey('documents.id',ondelete='CASCADE'),primary_key=True)
    org_id=Column(Integer,ForeignKey('organizations.id',ondelete='CASCADE'),nullable=False,index=True)
    revision_id=Column(Integer,ForeignKey('document_revisions.id',ondelete='CASCADE'),nullable=False)
    fingerprint=Column(String(200),nullable=False)
    granted_by=Column(Integer,ForeignKey('users.id'),nullable=False)
    granted_at=Column(DateTime,nullable=False,default=datetime.utcnow)

class Unavailable(ValueError):pass

DOC_TOPIC='knowledge_question'

def snapshot_digest(question, refs, u):
    return hashlib.sha256(json.dumps([u.org_id,u.id,question,refs],ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def normalize(s):
    return ''.join(c for c in unicodedata.normalize('NFKD',s.casefold()) if not unicodedata.combining(c))

# Local Portuguese vocabulary, not semantic inference or an authorization mechanism.
STOP_WORDS=set('qual quais como para com uma um uns umas dos das que por sobre devo preciso cadastrar registrar documento procedimento consultar hoje nao sao esta este esse essa laboratorio existe existem existencia tem teria pode poderia deve ser ao aos as os de da do em no na nos nas se e ou o a me meu minha seus suas seu sua gostaria saber informacao informacoes relativo referente'.split())
ALIASES=(
    ('balanca','balancas','balanca analitica','balanca semianalitica'),
    ('erro maximo tolerado','erro maximo admissivel','erro maximo permitido','emt','ema','limite de erro','limite de aceitacao','criterio de aceitacao','tolerancia','desvio maximo','limite admissivel'),
    ('verificacao','verificacoes','checagem','checagens','verificacao intermediaria','controle intermediario','conferencia'),
    ('calibracao','calibracoes','calibrar'),
    ('competencia','competencias','qualificacao','qualificacoes'),
    ('treinamento','treinamentos','capacitacao','capacitacoes'),
    ('nao conformidade','trabalho nao conforme','desvio','acao corretiva'),
)
def matches_document(q,d):
    # Ignore separators in codes; permit multiple words in any order.
    q=normalize(q.strip()); hay=normalize(d.code+' '+d.title)
    compact=lambda v:re.sub(r'[^a-z0-9]','',normalize(v))
    if not q:return True
    cq=compact(q)
    words=re.findall(r'[a-z0-9]+',q)
    return q in hay or bool(cq and cq in compact(d.code)) or bool(words and all(len(w)>=2 and w in hay for w in words))

def terms(s):
    return list(dict.fromkeys(t for t in re.findall(r'[a-z0-9]+',normalize(s)) if len(t)>=2 and t not in STOP_WORDS))[:20]

def query_groups(question):
    q=normalize(question); words=terms(q); groups=[]; covered=set()
    for family in ALIASES:
        matches=[v for v in family if re.search(r'(?<![a-z0-9])'+re.escape(v)+r'(?![a-z0-9])',q)]
        if matches:
            groups.append((tuple(dict.fromkeys(matches)),family))
            covered.update(w for v in matches for w in terms(v))
    groups.extend(((w,),(w,)) for w in words if w not in covered)
    return groups

def rank_passage(groups,title,text):
    def has(v,s):return bool(re.search(r'(?<![a-z0-9])'+re.escape(v)+r'(?![a-z0-9])',s))
    direct=0;score=0
    for exact,variants in groups:
        body=any(has(v,text) for v in exact); alt=any(has(v,text) for v in variants)
        heading=any(has(v,title) for v in variants)
        direct+=int(alt);score+=(6 if body else 4 if alt else 0)+(2 if heading else 0)
    return (score if direct else 0)

def extract(content,name):
    if not content or len(content)>MAX_BYTES:raise Unavailable('Arquivo vazio ou acima de 15 MB.')
    pages=[]; suffix=Path(name).suffix.lower()
    if suffix=='.pdf':
        from pypdf import PdfReader
        pdf=PdfReader(io.BytesIO(content),strict=False)
        if pdf.is_encrypted:raise Unavailable('PDF protegido por senha.')
        if len(pdf.pages)>MAX_PAGES:raise Unavailable('PDF acima do limite de 150 páginas.')
        total=0; missing=0
        for i,page in enumerate(pdf.pages,1):
            text=(page.extract_text() or '').strip();total+=len(text)
            if total>MAX_TEXT:raise Unavailable('Texto acima do limite de indexação.')
            if not text:missing+=1
            else:pages.append((f'Página {i}',text))
        if missing:raise Unavailable('PDF com páginas sem texto extraível; revisar ou converter com OCR antes de indexar.')
    elif suffix=='.docx':
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            info=z.getinfo('word/document.xml')
            if info.file_size>4*1024*1024:raise Unavailable('XML do documento acima do limite.')
            raw=z.read(info)
            if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():raise Unavailable('XML não permitido.')
            ns={'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
            root=ET.fromstring(raw)
            if root.findall('.//w:del',ns) or root.findall('.//w:ins',ns):raise Unavailable('Documento com alterações controladas; publique uma cópia consolidada.')
            text='\n'.join(''.join(t.text or '' for t in p.findall('.//w:t',ns)) for p in root.findall('.//w:p',ns))
            pages=[('Corpo do documento',text)]
    elif suffix=='.xlsx':
        # No formula evaluation, macros, external links or spreadsheet execution.
        import openpyxl
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            infos=z.infolist()
            if len(infos)>2000 or sum(x.file_size for x in infos)>40*1024*1024:raise Unavailable('Planilha acima do limite de extração.')
            if any(x.file_size>10*1024*1024 for x in infos):raise Unavailable('Componente da planilha acima do limite.')
        wb=openpyxl.load_workbook(io.BytesIO(content),read_only=True,data_only=True,keep_links=False)
        try:
            count=0; total=0
            for ws in wb:
                if ws.sheet_state!='visible':continue
                if (ws.max_row or 0)*(ws.max_column or 0)>100000:raise Unavailable('Planilha acima do limite de células.')
                lines=[]
                for i,row in enumerate(ws.iter_rows(values_only=True),1):
                    count+=len(row)
                    if count>100000:raise Unavailable('Planilha acima do limite de células.')
                    s=' | '.join(str(v) for v in row if v is not None)
                    if s:lines.append(f'Linha {i}: {s}');total+=len(s)+20
                    if total>MAX_TEXT:raise Unavailable('Texto acima do limite de indexação.')
                if lines:pages.append((f'Aba {ws.title}', '\n'.join(lines)))
        finally:wb.close()
    else:raise Unavailable('Formato não suportado: utilize PDF textual, DOCX ou XLSX.')
    if sum(len(t) for _,t in pages)>MAX_TEXT:raise Unavailable('Texto acima do limite de indexação.')
    result=[]
    for location,text in pages:
        text=re.sub(r'\s+',' ',text).strip()
        for start in range(0,len(text),850):
            chunk=text[max(0,start-100):start+850].strip()
            if chunk:result.append({'location':location,'text':chunk})
    if not result:raise Unavailable('Nenhum texto extraível.')
    return result

def visible(db,u,doc):
    return bool(doc and doc.org_id==u.org_id and doc.status=='active' and user_has_module(db,u,'documents') and user_can_access_document(db,u,doc))

def current(db,u,doc):
    if not visible(db,u,doc):raise Unavailable('Documento não disponível.')
    r=db.get(DocumentRevision,doc.current_revision_id) if doc.current_revision_id else None
    if not r or r.document_id!=doc.id or r.status!='published':raise Unavailable('Sem revisão vigente publicada. Confira a ficha documental.')
    if r.effective_date and r.effective_date>date.today():raise Unavailable('Revisão com vigência futura.')
    return r

def register_knowledge(app,require_user,ctx,render,official_source,google_service,google_meta,google_download,persist_creds,current_user):
    def no_cache(response):
        response.headers['Cache-Control']='no-store, private'
        response.headers['Pragma']='no-cache'
        response.headers['Referrer-Policy']='no-referrer'
        return response
    def guard(req,db,u,admin=False):
        if req.session.get('impersonating') or not user_has_module(db,u,'documents',manage=admin) or (admin and u.role!='master'):raise HTTPException(403)
    def source(db,u,doc,load=False):
        rev=current(db,u,doc)
        try:d,r,link,name,mime,is_pdf,is_model=official_source(db,u,doc.id)
        except HTTPException as exc:
            if exc.status_code==404:raise Unavailable('Arquivo oficial não disponível. Confira o vínculo ou anexo na ficha do documento.') from None
            raise

        if not r or r.id!=rev.id:raise Unavailable('Revisão divergente.')
        if link:
            if link.org_id!=u.org_id or link.document_id!=doc.id or link.revision_id!=rev.id or link.provider!='google_drive':raise Unavailable('Vínculo Drive não associado à revisão vigente. Confira o vínculo na ficha.')
            if not link.md5_checksum:raise Unavailable('Arquivo Drive sem checksum oficial. Formatos nativos Google devem ser publicados em PDF textual, DOCX ou XLSX.')
            if Path(name).suffix.lower() not in ('.pdf','.docx','.xlsx'):raise Unavailable('Formato Drive não suportado nesta versão.')
            try:
                creds,service=google_service(u.organization)
                meta=google_meta(service,link.provider_file_id)
            except Exception:raise Unavailable('Não foi possível acessar o Google Drive. Confira a conexão e o vínculo oficial.') from None
            md5=str(meta.get('md5Checksum','')).lower()
            if meta.get('trashed') or meta.get('id')!=link.provider_file_id or md5!=str(link.md5_checksum).lower() or not re.fullmatch(r'[0-9a-f]{32}',md5):raise Unavailable('Arquivo oficial alterado no Drive; conferir vínculo documental.')
            if int(meta.get('size',MAX_BYTES+1))>MAX_BYTES:raise Unavailable('Arquivo acima de 15 MB.')
            fp=f'drive:{link.id}:{md5}'
            data=None
            if load:
                try:data,_=google_download(service,link.provider_file_id,link.mime_type)
                except Exception:raise Unavailable('Google Drive: falha no download do arquivo oficial.') from None
                if len(data)>MAX_BYTES or hashlib.md5(data).hexdigest()!=md5:raise Unavailable('Arquivo Drive divergente do checksum oficial.')
            persist_creds(u.organization,creds)
            return rev,fp,name,data,is_pdf,is_model
        p=Path(rev.file_path or '').resolve(); base=(ROOT/str(u.org_id)/'documents'/str(doc.id)).resolve()
        if not p.is_relative_to(base) or not p.is_file():raise Unavailable('Arquivo fora da pasta oficial do documento.')
        if p.stat().st_size>MAX_BYTES:raise Unavailable('Arquivo acima de 15 MB.')
        data=p.read_bytes()
        if len(data)>MAX_BYTES:raise Unavailable('Arquivo acima de 15 MB.')
        return rev,'local:'+hashlib.sha256(data).hexdigest(),name,data if load else None,is_pdf,is_model
    def source_hint(db,u,d):
        # Cheap checks only: never download every document when rendering the list.
        try:
            rev=current(db,u,d)
            _,r,link,name,_,_,_=official_source(db,u,d.id)
            if not r or r.id!=rev.id:return 'Vínculo com revisão divergente.'
            if link:
                if link.org_id!=u.org_id or link.document_id!=d.id or link.revision_id!=rev.id or link.provider!='google_drive':return 'Vínculo Drive sem associação à revisão vigente.'
                if not link.md5_checksum:return 'Arquivo Drive sem checksum oficial; confira o vínculo/formato.'
                if link.size_bytes and link.size_bytes>MAX_BYTES:return 'Arquivo acima de 15 MB.'
            else:
                p=Path(rev.file_path or '').resolve();base=(ROOT/str(u.org_id)/'documents'/str(d.id)).resolve()
                if not p.is_relative_to(base) or not p.is_file():return 'Arquivo local ausente ou fora da pasta oficial.'
                if p.stat().st_size>MAX_BYTES:return 'Arquivo acima de 15 MB.'
            if Path(name).suffix.lower() not in ('.pdf','.docx','.xlsx'):return 'Formato não suportado: utilize PDF textual, DOCX ou XLSX.'
            return ''
        except Unavailable as exc:return str(exc)
        except HTTPException:return 'Arquivo oficial não disponível. Confira a ficha e o vínculo.'
        except Exception:return 'Não foi possível conferir o cadastro da fonte.'
    def index_state(db,u,d,k):
        if not k:return 'Não indexado'
        try:
            r=current(db,u,d)
            if k.revision_id!=r.id:return 'Revisão alterada — reindexar'
            return 'Indexado — fonte conferida na consulta'
        except Unavailable:return 'Indisponível'
    @app.get('/knowledge')
    def admin_page(request:Request,db:Session=Depends(get_db),u=Depends(require_user),q:str='',notice:str=''):
        return render_admin(request,db,u,q,notice)
    def render_admin(request,db,u,q='',notice='',outcomes=None):
        guard(request,db,u,True)
        idx={k.document_id:k for k in db.query(KnowledgeDocument).options(defer(KnowledgeDocument.passages),defer(KnowledgeDocument.search_text)).filter_by(org_id=u.org_id).all()}
        docs=db.query(Document).filter(Document.org_id==u.org_id,or_(Document.status=='active',Document.id.in_(list(idx)))).order_by(Document.code).all()
        rows=[(d,idx.get(d.id),index_state(db,u,d,idx.get(d.id))) for d in docs if matches_document(q,d)]
        hints={d.id:source_hint(db,u,d) for d,_,_ in rows}
        grants={g.document_id:g for g in db.query(KnowledgeAIGrant).filter_by(org_id=u.org_id)}
        allowed={d.id for d in docs if d.id in grants and d.id in idx and grants[d.id].revision_id==idx[d.id].revision_id==d.current_revision_id and grants[d.id].fingerprint==idx[d.id].fingerprint and d.status=='active'}
        direct_allowed={d.id for d in docs if d.id in grants and grants[d.id].revision_id==d.current_revision_id and d.status=='active'}
        return no_cache(render('knowledge_09925.html',ctx(request,db,rows=rows,count=len(idx),total=sum(d.status=='active' for d in docs),q=q[:120],notice=notice[:200],admin=True,allowed=allowed,direct_allowed=direct_allowed,hints=hints,outcomes=outcomes or [])))
    @app.post('/knowledge/{doc_id}/index')
    def index(doc_id:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user),confirm:bool=Form(False)):
        guard(request,db,u,True)
        if not confirm:raise HTTPException(400,'Confirme a autorização de indexação local.')
        d=db.query(Document).filter_by(id=doc_id,org_id=u.org_id).first()
        if not d:raise HTTPException(404)
        k=db.get(KnowledgeDocument,d.id)
        if k and k.org_id!=u.org_id:raise HTTPException(404)
        try:
            if not k and db.query(KnowledgeDocument).filter_by(org_id=u.org_id).count()>=MAX_DOCS:raise Unavailable('Limite local de 1.000 documentos indexados.')
            r,fp,name,data,_,_=source(db,u,d,True);rid=r.id
            chunks=extract(data,name)
            db.refresh(d);r2,fp2,*_=source(db,u,d)
            if r2.id!=rid or fp2!=fp:raise Unavailable('Fonte modificada durante a leitura.')
            if not k:k=KnowledgeDocument(document_id=d.id,org_id=u.org_id);db.add(k)
            k.revision_id=rid;k.fingerprint=fp;k.passages=json.dumps(chunks,ensure_ascii=False);k.search_text=normalize(d.code+' '+d.title+' '+' '.join(c['text'] for c in chunks));k.indexed_at=datetime.utcnow();k.indexed_by=u.id
            grant=db.query(KnowledgeAIGrant).filter_by(document_id=d.id,org_id=u.org_id).first()
            if grant:
                db.delete(grant)
                log(db,u.org_id,u.id,'Base de conhecimento: envio privado revogado','document',d.id,'Reindexação exige nova autorização')
            log(db,u.org_id,u.id,'Base de conhecimento: documento indexado','document',d.id,f'Revisão {r2.revision}; {len(chunks)} trechos locais')
            db.commit();notice='Documento indexado localmente.'
        except Unavailable as e:db.rollback();notice=str(e)
        except ImportError:db.rollback();notice='Biblioteca de leitura ausente no servidor. Verifique as dependências do SGQIA.'
        except Exception:db.rollback();notice='Falha na extração do texto ou verificação do arquivo. Confira se o arquivo abre e contém texto selecionável.'
        from urllib.parse import urlencode
        return RedirectResponse('/knowledge?'+urlencode({'notice':notice}),303)
    @app.post('/knowledge/index-selected')
    def batch_index(request:Request,doc_ids:list[int]=Form(default=[]),confirm:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u,True)
        ids=list(dict.fromkeys(doc_ids))
        if not confirm or not 1<=len(ids)<=20:raise HTTPException(400,'Selecione de 1 a 20 documentos e confirme a indexação local.')
        found={d.id for d in db.query(Document).filter(Document.org_id==u.org_id,Document.id.in_(ids)).all()}
        if found!=set(ids):raise HTTPException(404)
        ok=0
        from urllib.parse import urlencode,parse_qs,urlsplit
        for did in ids:
            res=index(did,request,db,u,True)
            notice=parse_qs(urlsplit(res.headers['location']).query).get('notice',[''])[0]
            ok+=notice=='Documento indexado localmente.'
        return RedirectResponse('/knowledge?'+urlencode({'notice':f'Indexação local: {ok} de {len(ids)} concluídos. Confira os demais individualmente. Reindexações revogam o envio privado anterior.'}),303)

    @app.post('/knowledge/prepare')
    def prepare(request:Request,doc_ids:list[int]=Form(default=[]),mode:str=Form('local'),confirm:bool=Form(False),q:str=Form(''),db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u,True)
        ids=list(dict.fromkeys(doc_ids))
        if not confirm or mode not in ('local','private') or not 1<=len(ids)<=20:raise HTTPException(400,'Selecione de 1 a 20 documentos, a finalidade e confirme a autorização.')
        docs={d.id:d for d in db.query(Document).filter(Document.org_id==u.org_id,Document.id.in_(ids)).all()}
        if set(docs)!=set(ids):raise HTTPException(404)
        from urllib.parse import parse_qs,urlsplit
        outcomes=[]
        for did in ids:
            d=docs[did];code=d.code;hint=source_hint(db,u,d)
            if hint:outcomes.append((code,False,hint));continue
            try:
                # Reuse an existing index only if its exact source is still verifiable.
                k=db.query(KnowledgeDocument).filter_by(document_id=did,org_id=u.org_id).first()
                rev,fp,*_=source(db,u,d)
                if not k or k.revision_id!=rev.id or k.fingerprint!=fp:
                    res=index(did,request,db,u,True)
                    msg=parse_qs(urlsplit(res.headers['location']).query).get('notice',['Falha na indexação.'])[0]
                    if msg!='Documento indexado localmente.':outcomes.append((code,False,msg));continue
                if mode=='private':
                    grant_private(did,request,True,True,db,u)
                outcomes.append((code,True,'Indexado e autorizado para IA privada.' if mode=='private' else 'Índice local disponível. Autorizações privadas existentes preservadas quando a fonte não mudou.'))
            except Unavailable as exc:db.rollback();outcomes.append((code,False,str(exc)))
            except HTTPException:db.rollback();outcomes.append((code,False,'Não foi possível concluir a autorização. Verifique a revisão, o índice e o arquivo oficial.'))
            except Exception:db.rollback();outcomes.append((code,False,'Não foi possível concluir a operação. Confira o vínculo e a leitura do arquivo.'))
        return render_admin(request,db,u,q[:120],f'{sum(x[1] for x in outcomes)} de {len(outcomes)} documentos preparados. Nenhuma consulta à IA realizada.',outcomes)

    @app.post('/knowledge/{doc_id}/remove')
    def remove(doc_id:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u,True)
        k=db.query(KnowledgeDocument).filter_by(document_id=doc_id,org_id=u.org_id).first()
        if not k:raise HTTPException(404)
        grant=db.query(KnowledgeAIGrant).filter_by(document_id=doc_id,org_id=u.org_id).first()
        if grant:db.delete(grant)
        db.delete(k);log(db,u.org_id,u.id,'Base de conhecimento: índice removido','document',doc_id,'Cópia textual local removida; documento oficial preservado');db.commit()
        return RedirectResponse('/knowledge',303)
    def can_read_file(db,u,name,pdf,model):
        return bool(pdf or (model and Path(name).suffix.lower() in ('.docx','.xlsx')) or (u.role in ('master','manager') and user_has_module(db,u,'documents',manage=True)))

    def retrieve(db,u,question,external=False,diagnostic=None):
        # Never load or disclose extracted text for a denied source.
        groups=query_groups(question);ranked=[];results=[]
        if not groups or not user_has_module(db,u,'documents'):return results
        words=list(dict.fromkeys(w for _,variants in groups for w in variants))
        candidates=db.query(KnowledgeDocument,Document).options(defer(KnowledgeDocument.passages),defer(KnowledgeDocument.search_text)).join(Document,Document.id==KnowledgeDocument.document_id).filter(KnowledgeDocument.org_id==u.org_id,Document.org_id==u.org_id,Document.status=='active',Document.current_revision_id==KnowledgeDocument.revision_id).filter(or_(*(KnowledgeDocument.search_text.contains(w,autoescape=True) for w in words))).order_by(Document.code).limit(MAX_DOCS).all()
        def count(key):
            if diagnostic is not None:diagnostic[key]=diagnostic.get(key,0)+1
        for k,d in candidates:
            if not visible(db,u,d):continue
            count('matched')
            if external:
                g=db.query(KnowledgeAIGrant).filter_by(document_id=d.id,org_id=u.org_id,revision_id=k.revision_id,fingerprint=k.fingerprint).first()
                if not g:count('not_granted');continue
            try:
                _,r,_,name,_,pdf,model=official_source(db,u,d.id)
                if not r or r.id!=k.revision_id or not can_read_file(db,u,name,pdf,model):count('unreadable');continue
                title=normalize(d.code+' '+d.title);best=None
                for chunk in json.loads(k.passages):
                    score=rank_passage(groups,title,normalize(chunk['text']))
                    if score and (best is None or score>best[0]):best=(score,chunk)
                if not best and normalize(question.strip()) in (normalize(d.code),normalize(d.title)):
                    chunks=json.loads(k.passages)
                    if chunks:best=(1,chunks[0])
                if best:ranked.append((best[0],d.id,k.revision_id,k.fingerprint,best[1]))
                else:count('no_excerpt')
            except Exception:count('unreadable');continue
        ranked.sort(key=lambda x:(-x[0],x[1]))
        for _,did,rid,expected,chunk in ranked[:30]:
            try:
                k=db.query(KnowledgeDocument).options(defer(KnowledgeDocument.passages),defer(KnowledgeDocument.search_text)).filter_by(document_id=did,org_id=u.org_id).first();d=db.get(Document,did)
                if not k or k.revision_id!=rid or k.fingerprint!=expected:count('unreadable');continue
                if external and not db.query(KnowledgeAIGrant).filter_by(document_id=did,org_id=u.org_id,revision_id=rid,fingerprint=expected).first():count('not_granted');continue
                r,fp,name,_,pdf,model=source(db,u,d)
                if r.id!=rid or fp!=expected or not can_read_file(db,u,name,pdf,model):count('unreadable');continue
                results.append(dict(id=did,revision_id=rid,fingerprint=fp,code=d.code,title=d.title,revision=r.revision,location=chunk['location'],text=chunk['text'],href=f'/documents/{did}/official-file'))
                if len(results)>=(4 if external else 8):break
            except Exception:db.rollback();count('unreadable')
        return results

    def explain_empty(db,u,diagnostic):
        # Only a directly authenticated Master receives diagnostics about the institution's index.
        if u.role!='master':return []
        total=db.query(KnowledgeDocument).filter_by(org_id=u.org_id).count()
        if not total:return ['A base ainda não possui documentos indexados. Indexe os procedimentos e formulários pertinentes.']
        notes=[]
        active=db.query(Document).filter_by(org_id=u.org_id,status='active').count()
        current_count=db.query(KnowledgeDocument).join(Document,Document.id==KnowledgeDocument.document_id).filter(KnowledgeDocument.org_id==u.org_id,Document.org_id==u.org_id,Document.status=='active',Document.current_revision_id==KnowledgeDocument.revision_id).count()
        notes.append(f'Cobertura da base: {current_count} de {active} documentos ativos com índice da revisão atual (a integridade é conferida na pesquisa).')
        if diagnostic.get('not_granted'):notes.append(f"{diagnostic['not_granted']} documento(s) candidato(s) sem autorização válida de IA privada para a revisão indexada.")
        if diagnostic.get('unreadable'):notes.append(f"{diagnostic['unreadable']} fonte(s) candidata(s) não puderam ser conferidas. Verifique arquivo oficial, revisão, vínculo Drive e integridade.")
        if not diagnostic.get('matched') or diagnostic.get('no_excerpt'):notes.append('Não foram encontrados trechos correspondentes entre os índices vigentes elegíveis. Confira se o assunto está nos documentos indexados; tente código, título ou termos como EMT, EMA, tolerância e checagem.')
        notes.append('Na administração, confira se o índice corresponde à revisão vigente e se a IA privada foi autorizada. A indexação não concede essa autorização.')
        return notes

    @app.get('/knowledge/search')
    def search(request:Request,q:str='',db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u)
        refs=retrieve(db,u,q[:300])
        manage=u.role in ('master','manager') and user_has_module(db,u,'documents',manage=True)
        results=[dict(doc={'code':r['code'],'title':r['title']},revision=r['revision'],location=r['location'] if manage else '',text=r['text'] if manage else '',href=r['href']) for r in refs]
        return no_cache(render('knowledge_09925.html',ctx(request,db,admin=False,q=q[:300],results=results,skipped=0)))

    @app.post('/knowledge/{doc_id}/private-grant')
    def grant_private(doc_id:int,request:Request,allow:bool=Form(False),confirm:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u,True)
        d=db.query(Document).filter_by(id=doc_id,org_id=u.org_id).first()
        if not d:raise HTTPException(404)
        g=db.query(KnowledgeAIGrant).filter_by(document_id=doc_id,org_id=u.org_id).first()
        if allow:
            if not confirm:raise HTTPException(400,'Confirme a autorização de processamento privado e os direitos de uso.')
            k=db.query(KnowledgeDocument).filter_by(document_id=doc_id,org_id=u.org_id).first()
            try:r,fp,*_=source(db,u,d)
            except Exception:raise HTTPException(409,'Fonte não verificável. Reindexe antes de autorizar.')
            if not k or k.revision_id!=r.id or k.fingerprint!=fp:raise HTTPException(409,'Índice desatualizado. Reindexe antes de autorizar.')
            if not g:g=KnowledgeAIGrant(document_id=doc_id,org_id=u.org_id);db.add(g)
            g.revision_id=r.id;g.fingerprint=fp;g.granted_by=u.id;g.granted_at=datetime.utcnow()
            detail=f'Revisão {r.revision}; envio privado autorizado (sem compartilhamento voluntário)'
        else:
            if g:db.delete(g)
            detail='Envio privado revogado'
        log(db,u.org_id,u.id,'Base de conhecimento: autorização IA privada','document',doc_id,detail);db.commit()
        return RedirectResponse('/knowledge',303)

    @app.post('/knowledge/private-grant-selected')
    def grant_selected(request:Request,doc_ids:list[int]=Form(default=[]),confirm:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u,True)
        ids=list(dict.fromkeys(doc_ids))
        if not confirm or not 1<=len(ids)<=20:raise HTTPException(400,'Selecione de 1 a 20 documentos e confirme os direitos de uso e confidencialidade.')
        docs=db.query(Document).filter(Document.org_id==u.org_id,Document.id.in_(ids)).all()
        if {d.id for d in docs}!=set(ids):raise HTTPException(404)
        validated=[]
        for d in docs:
            k=db.query(KnowledgeDocument).filter_by(document_id=d.id,org_id=u.org_id).first()
            try:r,fp,*_=source(db,u,d)
            except Exception:raise HTTPException(409,'Um dos arquivos não pôde ser verificado. Nenhuma autorização concedida; confira a fonte.')
            if not k or k.revision_id!=r.id or k.fingerprint!=fp:raise HTTPException(409,'Um dos índices está ausente ou desatualizado. Nenhuma autorização concedida.')
            validated.append((d.id,r.id,r.revision,fp))
        for did,rid,revision,fp in validated:
            g=db.query(KnowledgeAIGrant).filter_by(document_id=did,org_id=u.org_id).first()
            if not g:g=KnowledgeAIGrant(document_id=did,org_id=u.org_id);db.add(g)
            g.revision_id=rid;g.fingerprint=fp;g.granted_by=u.id;g.granted_at=datetime.utcnow()
            log(db,u.org_id,u.id,'Base de conhecimento: autorização IA privada','document',did,f'Revisão {revision}; autorização explícita em lote')
        db.commit()
        from urllib.parse import urlencode
        return RedirectResponse('/knowledge?'+urlencode({'notice':f'IA privada autorizada para {len(ids)} revisão(ões) selecionada(s).'}),303)

    def private_reason(db,u):
        c=db.get(AIClient,u.org_id)
        if not c or c.mode!='private':return 'Consulta documental generativa disponível somente na modalidade privada. A pesquisa local permanece disponível.'
        return ai.reason(db,db.get(AISettings,1),c)
    def question_page(request,db,u,question='',refs=None,digest='',answer=None,error='',status=200,diagnostics=None):
        response=render('knowledge_question_09926.html',ctx(request,db,question=question,refs=refs or [],digest=digest,answer=answer,error=error,why=private_reason(db,u),diagnostics=diagnostics or []))
        response.status_code=status
        return no_cache(response)

    @app.get('/knowledge/question')
    def question_home(request:Request,db:Session=Depends(get_db),u=Depends(require_user),q:str=''):
        guard(request,db,u)
        return question_page(request,db,u,q[:300])

    @app.post('/knowledge/question/review')
    def question_review(request:Request,question:str=Form(...),db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u)
        question=question.strip()
        if not 5<=len(question)<=300:raise HTTPException(400,'Informe uma pergunta de 5 a 300 caracteres.')
        why=private_reason(db,u)
        if why:return question_page(request,db,u,question,error=why,status=403)
        diagnostic={} if u.role=='master' else None
        refs=retrieve(db,u,question,True,diagnostic)
        if not refs:return question_page(request,db,u,question,error='Nenhuma fonte autorizada, vigente e verificável foi encontrada. Nenhuma consulta externa realizada.',diagnostics=explain_empty(db,u,diagnostic or {}))
        return question_page(request,db,u,question,refs,snapshot_digest(question,refs,u))

    @app.post('/knowledge/question/send')
    def question_send(request:Request,question:str=Form(...),digest:str=Form(...),confirm:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        guard(request,db,u);question=question.strip()
        if not confirm or not 5<=len(question)<=300:raise HTTPException(400,'Revise e autorize a transmissão dos trechos.')
        why=private_reason(db,u)
        if why:return question_page(request,db,u,question,error=why,status=403)
        refs=retrieve(db,u,question,True)
        if not refs or snapshot_digest(question,refs,u)!=digest:return question_page(request,db,u,question,error='Fontes ou permissões alteradas. Revise novamente antes de enviar.',status=409)
        # No user-controlled document IDs or text accepted; source list reconstructed on server.
        prompt=json.dumps({'pergunta':question,'fontes':[{'ref':f'F{i+1}','codigo':r['code'],'revisao':r['revision'],'local':r['location'],'trecho':r['text']} for i,r in enumerate(refs)]},ensure_ascii=False)
        uid=u.id;oid=u.org_id
        try:rid,p=ai.reserve(db,u,DOC_TOPIC,prompt,'private')
        except HTTPException as exc:return question_page(request,db,u,question,error=str(exc.detail),status=exc.status_code)
        # Recheck fresh permissions, grants and mode immediately before dispatch.
        db.expire_all();fresh=current_user(request,db)
        def unchanged(person):
            return bool(person and person.id==uid and person.org_id==oid and not request.session.get('impersonating') and user_has_module(db,person,'documents') and db.get(AIClient,oid) and db.get(AIClient,oid).mode=='private' and db.get(AIClient,oid).consent and snapshot_digest(question,retrieve(db,person,question,True),person)==digest)
        if not unchanged(fresh):
            usage=db.get(AIUsage,rid);usage.state='rejected';usage.charged=0;usage.finished_at=ai.utcnow();db.commit()
            return no_cache(JSONResponse({'error':'Permissões ou fontes mudaram antes do envio. Nenhuma chamada realizada.'},status_code=409))
        db.rollback()
        try:data=ai.request_provider(p,'private')
        except ai.ProviderError as exc:data=exc
        except Exception:data=None
        answer=ai.reconcile(db,rid,data);db.expire_all();fresh=current_user(request,db)
        # Revocation while the provider is processing must not expose the result.
        if not unchanged(fresh):return no_cache(JSONResponse({'error':'Permissões ou fontes mudaram durante a consulta. Resposta não exibida; confira o consumo.'},status_code=409))
        if not answer:
            usage=db.get(AIUsage,rid)
            return question_page(request,db,fresh,question,error=ai.ERRORS.get(usage.error_code,'Consulta não concluída; confira o consumo.'),status=422)
        log(db,oid,uid,'Base de conhecimento: consulta privada','organization',oid,'Consulta '+str(rid)+'; fontes '+','.join(str(r['id'])+':'+str(r['revision_id']) for r in refs));db.commit()
        return question_page(request,db,fresh,question,refs,answer=answer)

    # Direct selection for module assistants: no dependency on the local index.
    # Explicit authorization is bound to the same exact revision and fingerprint.
    def personnel_guard(request,db,u,check_budget=True):
        guard(request,db,u)
        if u.role not in ('master','manager') or not user_has_module(db,u,'personnel',manage=True) or not ai.client_enabled(db,u):raise HTTPException(403,'Assistente documental indisponível para este perfil.')
        c=db.get(AIClient,u.org_id);g=db.get(AISettings,1)
        if not c or c.mode!='private' or not c.consent or not c.real_allowed or not g or not g.enabled or not ai.keys_ok('private'):raise HTTPException(403,'Consulta documental exclusiva da IA privada autorizada.')
        if check_budget:
            why=private_reason(db,u)
            if why:raise HTTPException(403,why)
    def personnel_answers(context,batch=False):
        try:
            a=json.loads(context)
            if len(context)>ai.MAX_TEXT or not isinstance(a,dict) or set(a)!=set(personnel_flow.QUESTIONS) or any(not isinstance(v,str) or len(v)>1500 for v in a.values()) or (not batch and len(a['event'].strip())<20):raise ValueError
            return {k:v.strip() for k,v in a.items()}
        except (ValueError,TypeError):raise HTTPException(400,'Entrevista inválida. Para identificação documental, a entrevista é opcional.')
    def selected_refs(db,u,ids,answers,batch=False):
        if not 1<=len(ids)<=3 or len(set(ids))!=len(ids):raise HTTPException(400,'Selecione de um a três documentos distintos.')
        refs=[]
        groups=query_groups(' '.join(answers.values()))
        for did in ids:
            d=db.get(Document,did)
            if not visible(db,u,d):raise HTTPException(404,'Documento não disponível.')
            try:
                rev,fp,name,data,pdf,model=source(db,u,d,True)
                if not can_read_file(db,u,name,pdf,model):raise Unavailable('Formato não disponível para este perfil.')
                chunks=extract(data,name)
                # Prefer relevant passages; keep document order and bound the total external input.
                if batch:chosen=list(range(len(chunks)))
                elif len(chunks)>5:
                    ranked=sorted(range(len(chunks)),key=lambda j:(-rank_passage(groups,normalize(d.title),normalize(chunks[j]['text'])),j))
                    chosen=sorted(ranked[:5])
                else:chosen=list(range(len(chunks)))
                rid=rev.id;label=rev.revision
                db.refresh(d);r2,fp2,*_=source(db,u,d)
                if r2.id!=rid or fp2!=fp:raise Unavailable('Fonte modificada durante leitura.')
                refs.append({'id':did,'revision_id':rid,'fingerprint':fp,'code':d.code,'title':d.title,'revision':label,'chunks':[chunks[j] for j in chosen],'total_chunks':len(chunks)})
            except Unavailable as exc:raise HTTPException(409,f'{d.code}: {exc}') from None
            except ImportError:raise HTTPException(409,f'{d.code}: biblioteca de leitura ausente no servidor.') from None
            except Exception:raise HTTPException(409,f'{d.code}: não foi possível extrair texto do arquivo oficial. Confira se abre e possui texto selecionável.') from None
        if batch and sum(len(c['text']) for r in refs for c in r['chunks'])>activity_flow.MAX_SOURCE_CHARS:
            raise HTTPException(413,'Texto acima do limite de 60.000 caracteres por consulta completa. Selecione menos documentos. Se um único arquivo exceder o limite, a leitura integral ainda não está disponível; nenhum trecho foi enviado.')
        return refs
    def grants_ok(db,u,refs):
        return all(db.query(KnowledgeAIGrant).filter_by(org_id=u.org_id,document_id=r['id'],revision_id=r['revision_id'],fingerprint=r['fingerprint']).first() for r in refs)
    def personnel_digest(answers,refs,u,batch=False):
        return snapshot_digest(('activity-batch:' if batch else '')+json.dumps(answers,ensure_ascii=False,sort_keys=True),refs,u)
    def preview_result(db,u,answers,refs,batch=False):
        return no_cache(JSONResponse({'refs':refs,'digest':personnel_digest(answers,refs,u,batch),'authorized':grants_ok(db,u,refs),'can_grant':u.role=='master' and user_has_module(db,u,'documents',manage=True)}))
    @app.get('/knowledge/personnel-sources')
    def personnel_sources(request:Request,q:str='',db:Session=Depends(get_db),u=Depends(require_user)):
        personnel_guard(request,db,u,check_budget=False)
        docs=db.query(Document).filter_by(org_id=u.org_id,status='active').order_by(Document.code).all()
        out=[];unavailable=[]
        for d in docs:
            if not visible(db,u,d) or not matches_document(q[:120],d):continue
            hint=source_hint(db,u,d)
            if hint:
                if u.role=='master' and len(unavailable)<100:unavailable.append({'id':d.id,'code':d.code,'title':d.title,'reason':hint})
                continue
            r=current(db,u,d)
            out.append({'id':d.id,'code':d.code,'title':d.title,'revision':r.revision})
        return no_cache(JSONResponse({'documents':out[:100],'limited':len(out)>100,'unavailable':unavailable,'total':len(out)}))
    @app.post('/knowledge/personnel-preview')
    def personnel_preview(request:Request,context:str=Form(...),doc_ids:list[int]=Form(default=[]),activity_batch:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        personnel_guard(request,db,u);answers=personnel_answers(context,activity_batch);refs=selected_refs(db,u,doc_ids,answers,activity_batch)
        return preview_result(db,u,answers,refs,activity_batch)
    @app.post('/knowledge/personnel-grant')
    def personnel_grant(request:Request,context:str=Form(...),doc_ids:list[int]=Form(default=[]),digest:str=Form(...),confirm:bool=Form(False),activity_batch:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        personnel_guard(request,db,u);guard(request,db,u,True)
        if not confirm:raise HTTPException(400,'Confirme autorização, direitos e confidencialidade.')
        answers=personnel_answers(context,activity_batch);refs=selected_refs(db,u,doc_ids,answers,activity_batch)
        if personnel_digest(answers,refs,u,activity_batch)!=digest:raise HTTPException(409,'A fonte mudou. Revise novamente.')
        for r in refs:
            g=db.query(KnowledgeAIGrant).filter_by(document_id=r['id'],org_id=u.org_id).first()
            if not g:g=KnowledgeAIGrant(document_id=r['id'],org_id=u.org_id);db.add(g)
            g.revision_id=r['revision_id'];g.fingerprint=r['fingerprint'];g.granted_by=u.id;g.granted_at=datetime.utcnow()
            log(db,u.org_id,u.id,'Base de conhecimento: autorização IA privada direta','document',r['id'],f"Revisão {r['revision']}; seleção explícita no assistente")
        db.commit();return preview_result(db,u,answers,refs,activity_batch)
    @app.post('/knowledge/personnel-send')
    def personnel_send(request:Request,context:str=Form(...),doc_ids:list[int]=Form(default=[]),digest:str=Form(...),confirm:bool=Form(False),activity_batch:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        personnel_guard(request,db,u)
        if not confirm:raise HTTPException(400,'Confirme o envio dos trechos revisados.')
        answers=personnel_answers(context,activity_batch);refs=selected_refs(db,u,doc_ids,answers,activity_batch)
        if personnel_digest(answers,refs,u,activity_batch)!=digest or not grants_ok(db,u,refs):raise HTTPException(409,'Fontes ou autorizações alteradas. Revise a seleção.')
        # The exact previewed source bytes are the only documentary data sent.
        prompt=json.dumps({'entrevista':{personnel_flow.QUESTIONS[k]:v for k,v in answers.items()},'fontes':[{'ref':f'F{i+1}','codigo':r['code'],'revisao':r['revision'],'trechos':r['chunks'],'extracao_parcial':r['total_chunks']>len(r['chunks'])} for i,r in enumerate(refs)]},ensure_ascii=False)
        uid=u.id;oid=u.org_id;rid,p=ai.reserve(db,u,activity_flow.TOPIC if activity_batch else personnel_flow.DOCUMENT_TOPIC,prompt,'private')
        def still_allowed():
            db.expire_all();fresh=current_user(request,db)
            if not fresh or fresh.id!=uid or fresh.org_id!=oid:return False
            try:
                personnel_guard(request,db,fresh,False)
                new=selected_refs(db,fresh,doc_ids,answers,activity_batch)
                return personnel_digest(answers,new,fresh,activity_batch)==digest and grants_ok(db,fresh,new)
            except Exception:return False
        # Do not check remaining quota again after our own reservation: guard is used above,
        # but a reservation that consumes the last allowed query is not itself a revocation.
        if not still_allowed():
            db.rollback();usage=db.get(AIUsage,rid);usage.state='rejected';usage.charged=0;usage.finished_at=ai.utcnow();db.commit()
            return no_cache(JSONResponse({'error':'Fontes ou permissões mudaram antes do envio; nenhuma chamada realizada.'},status_code=409))
        db.rollback()
        try:data=ai.request_provider(p,'private')
        except ai.ProviderError as exc:data=exc
        except Exception:data=None
        answer=ai.reconcile(db,rid,data)
        if not still_allowed():return no_cache(JSONResponse({'error':'Fontes ou permissões mudaram durante a consulta; resposta não exibida. Confira o consumo.'},status_code=409))
        if not answer:
            usage=db.get(AIUsage,rid);return no_cache(JSONResponse({'error':ai.ERRORS.get(usage.error_code,'Consulta não concluída; confira o consumo.')},status_code=422))
        log(db,oid,uid,'Competências: proposta documental consultada','organization',oid,'Consulta '+str(rid)+'; fontes '+','.join(f"{r['id']}:{r['revision_id']}" for r in refs));db.commit()
        if activity_batch:
            # Store only exact source identifiers/fingerprints, not excerpts or model drafts.
            source_meta=[{k:r[k] for k in ('id','revision_id','fingerprint')} for r in refs]
            log(db,oid,uid,'Competências: fontes da lista de atividades','ai_usage',rid,json.dumps(source_meta));db.commit()
            existing=db.query(CompetencyActivity).filter_by(org_id=oid).all()
            used={a.code.upper() for a in existing}
            by_title={normalize(a.title).strip():a.code for a in existing if not a.code.startswith("EXC-ATV-")}
            prefix=re.sub(r'[^A-Z0-9]+','-',sorted(r['code'].strip().upper() for r in refs)[0]).strip('-')[:48] or 'ATV'
            stem=prefix+'-A'
            used_nums={int(c[len(stem):]) for c in used if c.startswith(stem) and c[len(stem):].isdigit()}
            n=1
            for row in answer['activities']:
                while n in used_nums:n+=1
                row['code']=f'{prefix}-A{n:02d}';used_nums.add(n);n+=1
                row['existing_code']=by_title.get(normalize(row['title']).strip(),'')
            return no_cache(JSONResponse({**answer,'usage_id':rid,'sources':[{'code':r['code'],'revision':r['revision'],'title':r['title'],'locations':list(dict.fromkeys(c['location'] for c in r['chunks']))} for r in refs]}))
        # No automatic transfer to shared records; no source text or proposal persisted.
        return no_cache(JSONResponse({'fields':answer,'sources':[{'code':r['code'],'revision':r['revision'],'title':r['title'],'locations':[c['location'] for c in r['chunks']]} for r in refs]}))

    def verify_activity_batch(request,db,u,usage_id):
        personnel_guard(request,db,u,False)
        receipt=db.query(AuditLog).filter_by(org_id=u.org_id,user_id=u.id,entity_type='ai_usage',entity_id=usage_id,action='Competências: fontes da lista de atividades').first()
        if not receipt:raise HTTPException(403,'Origem documental da proposta não confirmada.')
        try:
            refs=json.loads(receipt.details)
            if not 1<=len(refs)<=3 or not grants_ok(db,u,refs):raise ValueError
            for r in refs:
                rev,fp,name,_,pdf,model=source(db,u,db.get(Document,r['id']))
                if rev.id!=r['revision_id'] or fp!=r['fingerprint'] or not can_read_file(db,u,name,pdf,model):raise ValueError
        except Exception:raise HTTPException(409,'Documento, revisão ou autorização mudou. Gere novamente as propostas.') from None
        return refs
    app.state.verify_activity_batch=verify_activity_batch

    # Equipment assistant: no automatic transmission of inventory, certificates or history.
    def equipment_access(request,db,u,equipment_id):
        if request.session.get('impersonating') or u.role not in ('master','manager') or not user_has_module(db,u,'equipment',manage=True) or not ai.client_enabled(db,u):raise HTTPException(403,'Assistente metrológico indisponível para este perfil.')
        eq=db.query(LaboratoryEquipment).filter_by(id=equipment_id,org_id=u.org_id,active=True).first()
        if not eq:raise HTTPException(404,'Equipamento ativo não encontrado.')
        return eq
    def equipment_guard(request,db,u,equipment_id,check_budget=True):
        equipment_access(request,db,u,equipment_id);guard(request,db,u)
        c=db.get(AIClient,u.org_id);g=db.get(AISettings,1)
        if not c or c.mode!='private' or not c.consent or not c.real_allowed or not g or not g.enabled or not ai.keys_ok('private'):raise HTTPException(403,'Consulta documental exclusiva da IA privada autorizada.')
        if check_budget:
            why=private_reason(db,u)
            if why:raise HTTPException(403,why)
    def equipment_answers(context):
        try:
            a=json.loads(context)
            if len(context)>ai.MAX_TEXT or not isinstance(a,dict) or set(a)!=set(equipment_flow.QUESTIONS) or any(not isinstance(v,str) or len(v)>1500 for v in a.values()) or len(a['event'].strip())<20:raise ValueError
            return {k:v.strip() for k,v in a.items()}
        except (ValueError,TypeError):raise HTTPException(400,'Descreva a necessidade metrológica (mínimo 20 caracteres).')
    def equipment_digest(answers,refs,u,equipment_id):
        return snapshot_digest(json.dumps({'equipment':equipment_id,'flow':'equipment-guided-1','answers':answers},ensure_ascii=False,sort_keys=True),refs,u)
    def equipment_preview_result(db,u,answers,refs,equipment_id):
        return no_cache(JSONResponse({'refs':refs,'digest':equipment_digest(answers,refs,u,equipment_id),'authorized':grants_ok(db,u,refs),'can_grant':u.role=='master' and user_has_module(db,u,'documents',manage=True)}))
    @app.get('/equipment/{equipment_id}/assistant',response_class=HTMLResponse)
    def equipment_assistant(equipment_id:int,request:Request,db:Session=Depends(get_db),u=Depends(require_user)):
        eq=equipment_access(request,db,u,equipment_id)
        c=db.get(AIClient,u.org_id);g=db.get(AISettings,1)
        return no_cache(render('ai_equipment_09931.html',ctx(request,db,item=eq,equipment_ai_available=True,equipment_ai_why=ai.reason(db,g,c),equipment_ai_mode=c.mode,equipment_ai_questions=equipment_flow.QUESTIONS,equipment_ai_fields=list(equipment_flow.FIELDS.items()),equipment_ai_docs=user_has_module(db,u,'documents'))))
    @app.post('/equipment/{equipment_id}/assistant/generate')
    def equipment_generate(equipment_id:int,request:Request,context:str=Form(...),confirm:bool=Form(False),expected_mode:str=Form(...),db:Session=Depends(get_db),u=Depends(require_user)):
        equipment_access(request,db,u,equipment_id)
        if not confirm:raise HTTPException(400,'Confirme o envio de contexto anonimizado.')
        answers=equipment_answers(context)
        prompt=json.dumps({equipment_flow.QUESTIONS[k]:v for k,v in answers.items()},ensure_ascii=False)
        uid,oid=u.id,u.org_id
        rid,p=ai.reserve(db,u,equipment_flow.TOPIC,prompt,expected_mode)
        actual=db.get(AIUsage,rid).mode
        def still_allowed():
            db.expire_all();fresh=current_user(request,db)
            if not fresh or fresh.id!=uid or fresh.org_id!=oid:return False
            try:
                equipment_access(request,db,fresh,equipment_id)
                c=db.get(AIClient,oid);g=db.get(AISettings,1)
                return bool(c and g and c.real_allowed and c.mode==actual and ai.keys_ok(actual) and ((actual=='private' and c.consent and g.enabled) or (actual=='free' and c.free_consent and c.free_allowed and g.free_enabled)))
            except Exception:return False
        if not still_allowed():
            db.rollback();usage=db.get(AIUsage,rid);usage.state='rejected';usage.charged=0;usage.finished_at=ai.utcnow();db.commit()
            return no_cache(JSONResponse({'error':'Permissões alteradas antes do envio.'},status_code=409))
        db.rollback()
        try:data=ai.request_provider(p,actual)
        except ai.ProviderError as exc:data=exc
        except Exception:data=None
        answer=ai.reconcile(db,rid,data)
        if not still_allowed():return no_cache(JSONResponse({'error':'Permissões mudaram durante a consulta; resposta não exibida. Confira o consumo.'},status_code=409))
        if not answer:
            usage=db.get(AIUsage,rid);return no_cache(JSONResponse({'error':ai.ERRORS.get(usage.error_code,'Consulta não concluída; confira o consumo.')},status_code=422))
        log(db,oid,uid,'Metrologia: proposta consultada','equipment',equipment_id,'Consulta '+str(rid));db.commit()
        return no_cache(JSONResponse({'fields':answer,'usage_id':rid,'mode':actual}))

    @app.get('/equipment/{equipment_id}/assistant/sources')
    def equipment_sources(equipment_id:int,request:Request,q:str='',db:Session=Depends(get_db),u=Depends(require_user)):
        equipment_guard(request,db,u,equipment_id,check_budget=False)
        docs=db.query(Document).filter_by(org_id=u.org_id,status='active').order_by(Document.code).all()
        out=[];unavailable=[]
        for d in docs:
            if not visible(db,u,d) or not matches_document(q[:120],d):continue
            hint=source_hint(db,u,d)
            if hint:
                if u.role=='master' and len(unavailable)<100:unavailable.append({'id':d.id,'code':d.code,'title':d.title,'reason':hint})
                continue
            r=current(db,u,d)
            out.append({'id':d.id,'code':d.code,'title':d.title,'revision':r.revision})
        return no_cache(JSONResponse({'documents':out[:100],'limited':len(out)>100,'unavailable':unavailable,'total':len(out)}))
    @app.post('/equipment/{equipment_id}/assistant/preview')
    def equipment_preview(equipment_id:int,request:Request,context:str=Form(...),doc_ids:list[int]=Form(default=[]),db:Session=Depends(get_db),u=Depends(require_user)):
        equipment_guard(request,db,u,equipment_id);answers=equipment_answers(context);refs=selected_refs(db,u,doc_ids,answers)
        return equipment_preview_result(db,u,answers,refs,equipment_id)
    @app.post('/equipment/{equipment_id}/assistant/grant')
    def equipment_grant(equipment_id:int,request:Request,context:str=Form(...),doc_ids:list[int]=Form(default=[]),digest:str=Form(...),confirm:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        equipment_guard(request,db,u,equipment_id);guard(request,db,u,True)
        if not confirm:raise HTTPException(400,'Confirme autorização, direitos e confidencialidade.')
        answers=equipment_answers(context);refs=selected_refs(db,u,doc_ids,answers)
        if equipment_digest(answers,refs,u,equipment_id)!=digest:raise HTTPException(409,'A fonte mudou. Revise novamente.')
        for r in refs:
            g=db.query(KnowledgeAIGrant).filter_by(document_id=r['id'],org_id=u.org_id).first()
            if not g:g=KnowledgeAIGrant(document_id=r['id'],org_id=u.org_id);db.add(g)
            g.revision_id=r['revision_id'];g.fingerprint=r['fingerprint'];g.granted_by=u.id;g.granted_at=datetime.utcnow()
            log(db,u.org_id,u.id,'Base de conhecimento: autorização IA privada direta','document',r['id'],f"Revisão {r['revision']}; seleção explícita no assistente")
        db.commit();return equipment_preview_result(db,u,answers,refs,equipment_id)
    @app.post('/equipment/{equipment_id}/assistant/send')
    def equipment_send(equipment_id:int,request:Request,context:str=Form(...),doc_ids:list[int]=Form(default=[]),digest:str=Form(...),confirm:bool=Form(False),db:Session=Depends(get_db),u=Depends(require_user)):
        equipment_guard(request,db,u,equipment_id)
        if not confirm:raise HTTPException(400,'Confirme o envio dos trechos revisados.')
        answers=equipment_answers(context);refs=selected_refs(db,u,doc_ids,answers)
        if equipment_digest(answers,refs,u,equipment_id)!=digest or not grants_ok(db,u,refs):raise HTTPException(409,'Fontes ou autorizações alteradas. Revise a seleção.')
        # The exact previewed source bytes are the only documentary data sent.
        prompt=json.dumps({'entrevista':{equipment_flow.QUESTIONS[k]:v for k,v in answers.items()},'fontes':[{'ref':f'F{i+1}','codigo':r['code'],'revisao':r['revision'],'trechos':r['chunks'],'extracao_parcial':r['total_chunks']>len(r['chunks'])} for i,r in enumerate(refs)]},ensure_ascii=False)
        uid=u.id;oid=u.org_id;rid,p=ai.reserve(db,u,equipment_flow.DOCUMENT_TOPIC,prompt,'private')
        def still_allowed():
            db.expire_all();fresh=current_user(request,db)
            if not fresh or fresh.id!=uid or fresh.org_id!=oid:return False
            try:
                equipment_guard(request,db,fresh,equipment_id,False)
                new=selected_refs(db,fresh,doc_ids,answers)
                return equipment_digest(answers,new,fresh,equipment_id)==digest and grants_ok(db,fresh,new)
            except Exception:return False
        # Do not check remaining quota again after our own reservation: guard is used above,
        # but a reservation that consumes the last allowed query is not itself a revocation.
        if not still_allowed():
            db.rollback();usage=db.get(AIUsage,rid);usage.state='rejected';usage.charged=0;usage.finished_at=ai.utcnow();db.commit()
            return no_cache(JSONResponse({'error':'Fontes ou permissões mudaram antes do envio; nenhuma chamada realizada.'},status_code=409))
        db.rollback()
        try:data=ai.request_provider(p,'private')
        except ai.ProviderError as exc:data=exc
        except Exception:data=None
        answer=ai.reconcile(db,rid,data)
        if not still_allowed():return no_cache(JSONResponse({'error':'Fontes ou permissões mudaram durante a consulta; resposta não exibida. Confira o consumo.'},status_code=409))
        if not answer:
            usage=db.get(AIUsage,rid);return no_cache(JSONResponse({'error':ai.ERRORS.get(usage.error_code,'Consulta não concluída; confira o consumo.')},status_code=422))
        log(db,oid,uid,'Metrologia: proposta documental consultada','equipment',equipment_id,'Consulta '+str(rid)+'; fontes '+','.join(f"{r['id']}:{r['revision_id']}" for r in refs));db.commit()
        # No automatic transfer to shared records; no source text or proposal persisted.
        return no_cache(JSONResponse({'fields':answer,'sources':[{'code':r['code'],'revision':r['revision'],'title':r['title'],'locations':[c['location'] for c in r['chunks']]} for r in refs]}))

    @app.get('/workspace/assist')
    def assist(request:Request,q:str='',db:Session=Depends(get_db),u=Depends(require_user)):
        if request.session.get('impersonating'):raise HTTPException(403)
        text=normalize(q[:300]);choices=[]
        def add(module,label,href,manage=False):
            if user_has_module(db,u,module,manage=manage) and (not manage or u.role in ('master','manager')) and (module not in ('corrective','risks') or u.role in ('master','manager','auditor')):choices.append((label,href))
        if any(w in text for w in ('balanc','equipamento','calibr','verific','checagem','metrolog','manutenc')):
            if user_has_module(db,u,'equipment'):
                items=db.query(LaboratoryEquipment).filter_by(org_id=u.org_id,active=True).order_by(LaboratoryEquipment.code).limit(500).all()
                matched=[e for e in items if ('balanc' in text and 'balanc' in normalize(e.name+' '+(e.category or ''))) or (len(e.code)>2 and normalize(e.code) in text)]
                for e in matched[:15]:
                    add('equipment',e.code+' — '+e.name,f'/equipment/{e.id}?sgqpage=controles')
                    kind='calibration' if 'calibr' in text else 'maintenance' if 'manutenc' in text else 'check' if any(w in text for w in ('verific','checag','conferen')) else None
                    if kind:
                        plans=db.query(EquipmentControl).filter_by(org_id=u.org_id,equipment_id=e.id,kind=kind,retired_at=None).order_by(EquipmentControl.title).limit(10).all()
                        execute=u.role in ('master','manager') and user_has_module(db,u,'equipment',manage=True) and any(w in text for w in ('registr','cadastr','lancar','realizar'))
                        for p in plans:add('equipment',('Registrar ' if execute else 'Consultar ')+e.code+' · '+p.title,f'/equipment/{e.id}?sgqpage=controles&control_view={"execute" if execute else "detail"}&control_id={p.id}',execute)
                        if not plans and execute:add('equipment',e.code+' · Registrar controle geral',f'/equipment/{e.id}?sgqpage=evento',True)
                add('equipment','Consultar inventário de equipamentos','/equipment')
        if any(w in text for w in ('conformidade','desvio','trabalho nao conforme')) or re.search(r'\bnc\b',text):
            add('corrective','Registrar ocorrência','/corrective?view_mode=new',True);add('corrective','Consultar ocorrências','/corrective')
        if any(w in text for w in ('risco','oportunidade')):
            add('risks','Registrar risco ou oportunidade','/risks?view_mode=new',True);add('risks','Consultar riscos e oportunidades','/risks')
        if any(w in text for w in ('treinamento','capacitacao','competencia','colaborador')):
            add('personnel','Registrar treinamento','/trainings/new',True);add('personnel','Pessoal e competências','/module/personnel')
        if any(w in text for w in ('registro','formulario','evidencia')):
            add('records','Consultar registros','/records')
        if any(w in text for w in ('pendencia','minhas acoes','prazo','vencido')):choices.append(('Minhas ações e acompanhamentos','/dashboard#minhas-acoes'))
        if user_has_module(db,u,'documents'):
            from urllib.parse import urlencode
            add('documents','Pesquisar na base de conhecimento','/knowledge/search?'+urlencode({'q':q[:300]}));add('documents','Consultar lista mestra','/documents');add('documents','Perguntar sobre procedimentos (IA privada)','/knowledge/question?'+urlencode({'q':q[:300]}))
        return render('workspace_assist_09925.html',ctx(request,db,q=q[:300],choices=choices))
