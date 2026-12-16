from __future__ import annotations
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
import os
from time import perf_counter
import re
import io
import csv
import zipfile
import tempfile
import sqlite3
import shutil
import json
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import unicodedata
from difflib import SequenceMatcher
import mimetypes
from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, StreamingResponse, Response, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.background import BackgroundTask
from sqlalchemy.orm import Session
from sqlalchemy import func, or_

from .document_viewer import get_cached_pdf, pdf_page_count, render_page, search_pages, controlled_print_pdf
from .database import Base, engine, get_db
from .models import *
from .security import hash_password, verify_password
from .storage import save_upload, save_logo, save_import_upload, safe_name, ROOT as STORAGE_ROOT
from .tenant_branding import (
    tenant_theme, brand_file, save_brand_logo, palette_suggestions,
    validate_palette, DEFAULT_PRIMARY, DEFAULT_SOFT
)
from .migrations import run_lightweight_migrations
from .online_security import (validate_secrets, PUBLIC_HTTPS, csrf_guard, csrf_token,
    valid_external_url, password_valid, login_blocked, login_failed, login_succeeded,
    make_google_oauth_state, read_google_oauth_state)

from .importer import parse_fq01
from .batch_migration import classify_files, candidate_rank, edition_matches, STAGING_FOLDER, LEGACY_STAGING_FOLDER
from .google_drive import (
    client_secret_summary, save_client_secret, delete_client_secret, redirect_uri as google_redirect_uri,
    build_flow as google_build_flow, fetch_token_robust as google_fetch_token, encrypt_token as google_encrypt_token, credentials_json as google_credentials_json,
    credentials_from_encrypted as google_credentials_from_encrypted, drive_service as google_drive_service,
    account_info as google_account_info, list_shared_drives as google_list_shared_drives,
    test_shared_drive as google_test_shared_drive, ensure_sgq_structure as google_ensure_sgq_structure,
    list_direct_subfolders as google_list_direct_subfolders,
    list_drive_files as google_list_drive_files, get_drive_file as google_get_drive_file,
    upload_drive_file as google_upload_drive_file, download_drive_file as google_download_drive_file,
    ensure_folder as google_ensure_folder, list_drive_inventory as google_list_drive_inventory, copy_drive_file as google_copy_drive_file,
    move_drive_file as google_move_drive_file, trash_drive_file as google_trash_drive_file,
)
from .external_docs_09859 import register_external_routes, process_external_verify
from .document_analysis import register_analysis
from .services import (
    log, sync_revision_requirements, publish_revision, user_can_access_document, assigned_user_ids,
    MODULE_CATALOG, module_meta, ensure_org_modules, ensure_user_module_defaults,
    user_has_module, visible_modules, organization_module_enabled, add_months,
    ensure_all_group, ensure_all_membership, reconcile_document_distribution, document_pending_counts,
    has_individual_distribution, inherited_distribution_flags
)

from . import personnel_models, personnel_workflow_models, personnel_authorization_models, personnel_training_links, training_center_models, equipment_models  # F3.4: modelos antes do create_all

BASE_DIR = Path(__file__).resolve().parent
from . import pending_drive  # SGQIA_PENDING_DRIVE_09863 - registrar modelo antes do create_all
from . import external_workflow_09866  # registrar tabela de propostas ANTES do create_all
from . import personnel_monitoring_models  # SGQIA 0.9.13
from . import corrective_models, risk_models, ai_models, knowledge_09925, competency_cycle_models, supplier_models
Base.metadata.create_all(bind=engine)
run_lightweight_migrations(engine)
ai_models.migrate_ai_09921(engine)

app = FastAPI(title="SGQIA", version="0.9.46", dependencies=[Depends(csrf_guard)])
app.add_middleware(SessionMiddleware, secret_key=validate_secrets(), same_site="lax",
                   https_only=PUBLIC_HTTPS, max_age=8 * 60 * 60, session_cookie="danken_sgq_session")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["csrf_token"] = csrf_token
templates.env.globals["safe_external_url"] = valid_external_url

# Os timestamps existentes foram persistidos em UTC sem informacao de timezone.
# A conversao acontece apenas na apresentacao: nao altera dados historicos.
def _br_datetime(value):
    if value is None:
        return '—'
    aware = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    try:
        tz = ZoneInfo('America/Sao_Paulo')
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(hours=-3))  # contingencia Windows sem base IANA
    return aware.astimezone(tz).strftime('%d/%m/%Y %H:%M') + ' (Brasília)'


templates.env.globals["br_datetime"] = _br_datetime

@app.middleware("http")
async def prevent_stale_assets(request: Request, call_next):
    """Evita CSS/JS antigos durante homologação e atualização local do aplicativo."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    # Nao manter respostas autenticadas ou dados pessoais em cache compartilhado.
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if PUBLIC_HTTPS:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response

def render(name: str, context: dict, status_code: int = 200):
    """Compatibilidade com a API atual do Starlette/Jinja2Templates.

    O request passou a ser o primeiro argumento obrigatório do TemplateResponse
    nas versões recentes do Starlette. Centralizar a chamada aqui evita que
    mudanças de assinatura fiquem espalhadas pelas rotas.
    """
    request = context.get("request")
    if request is None:
        raise RuntimeError("Contexto de template sem Request")
    return templates.TemplateResponse(
        request=request,
        name=name,
        context=context,
        status_code=status_code,
    )

def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    return value or "cliente"


def parse_optional_date(value: str | None) -> date | None:
    value=(value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, "Data inválida")

def current_platform_admin(request: Request, db: Session) -> PlatformAdmin | None:
    aid = request.session.get("platform_admin_id")
    if not aid:
        return None
    admin = db.get(PlatformAdmin, aid)
    if (not admin or not admin.active or
            request.session.get("_pwdv_admin") != (admin.password_changed_at.isoformat() if admin.password_changed_at else "")):
        request.session.pop("platform_admin_id", None)
        request.session.pop("impersonating", None)
        return None
    return admin


def platform_log(db: Session, admin: PlatformAdmin | None, action: str, org_id: int | None = None,
                 target_user_id: int | None = None, details: str | None = None):
    db.add(PlatformAuditLog(
        platform_admin_id=admin.id if admin else None,
        org_id=org_id,
        target_user_id=target_user_id,
        action=action,
        details=details,
    ))


def _account_belongs_to_archived_person(db: Session, user: User) -> bool:
    # Defense in depth: reativar a conta em Usuarios nao ignora arquivamento no Pessoal.
    return bool(db.query(personnel_models.LaboratoryPerson.id).filter_by(
        org_id=user.org_id, linked_user_id=user.id, active=False).first())


def current_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("user_id")
    if not uid:
        return None
    user = db.get(User, uid)
    if (not user or not user.active or user.deleted_at is not None or not user.organization or not user.organization.active or
            request.session.get("_pwdv_user") != (user.password_changed_at.isoformat() if user.password_changed_at else "")):
        request.session.pop("user_id", None)
        request.session.pop("impersonating", None)
        return None
    if _account_belongs_to_archived_person(db, user):
        request.session.pop("user_id", None)
        request.session.pop("impersonating", None)
        return None
    return user


def require_platform_admin(request: Request, db: Session = Depends(get_db)) -> PlatformAdmin:
    admin = current_platform_admin(request, db)
    if not admin:
        raise HTTPException(status_code=401)
    return admin


DOCUMENT_MODULE_PREFIXES = (
    "/documents", "/external", "/pending", "/my-documents", "/ack",
    "/training", "/copies", "/revisions", "/audit", "/export/documents", "/export/audit", "/export/documents.csv", "/export/audit.csv"
)

def is_document_module_path(path: str) -> bool:
    """Confere limites de segmentos: /training nao inclui /trainings.

    O cadastro unico de treinamentos pertence ao modulo Pessoal; as rotas
    documentais legadas (/training/<id>/complete) continuam protegidas.
    """
    return any(path == prefix or path.startswith(prefix + "/")
               for prefix in DOCUMENT_MODULE_PREFIXES)

def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    user = current_user(request, db)
    if not user:
        raise HTTPException(status_code=401)
    # Segurança por módulo: esconder um link não basta; o acesso também é bloqueado na rota.
    if is_document_module_path(request.url.path):
        if not user_has_module(db,user,"documents"):
            raise HTTPException(status_code=403, detail="Seu usuário não possui acesso ao módulo Controle documental")
        # Usuários com acesso de consulta podem executar apenas ações pessoais
        # explicitamente permitidas. Confirmar a própria ciência não é uma alteração
        # gerencial do módulo; a rota /ack/{id} ainda valida que o registro pertence
        # ao usuário autenticado.
        self_service_post = (
            request.method == "POST"
            and request.url.path.startswith("/ack/")
        )
        if request.method not in ("GET","HEAD") and not self_service_post and not user_has_module(db,user,"documents",manage=True):
            raise HTTPException(status_code=403, detail="Seu usuário possui acesso de consulta, sem permissão para alterar o módulo")
        if request.url.path.startswith("/documents/new") and not user_has_module(db,user,"documents",manage=True):
            raise HTTPException(status_code=403, detail="Seu usuário possui acesso de consulta, sem permissão para cadastrar documentos")
    return user


def master_only(user: User):
    if user.role != "master":
        raise HTTPException(status_code=403, detail="Acesso exclusivo do usuário Master")


def management_only(user: User):
    if user.role not in ("master", "manager"):
        raise HTTPException(status_code=403, detail="Acesso restrito à gestão")

def document_management_only(db: Session, user: User):
    management_only(user)
    if not user_has_module(db,user,"documents",manage=True):
        raise HTTPException(status_code=403, detail="Seu usuário não possui permissão de gestão no módulo Controle documental")


def _active_module(path: str) -> str | None:
    if path.startswith(('/trainings','/competency-cycle')): return 'personnel'
    if path.startswith('/module/documents') or is_document_module_path(path):
        return "documents"
    if path.startswith(("/personnel", "/personnel-activities", "/trainings")):
        return "personnel"
    if path.startswith("/records"):
        return "records"
    if path.startswith("/corrective"): return "corrective"
    if path.startswith("/risks"): return "risks"
    if path.startswith("/suppliers"): return "suppliers"
    if path.startswith("/equipment"):
        return "equipment"
    if path.startswith("/module/"):
        return path.split("/",3)[2] if len(path.split("/")) > 2 else None
    return None


def _module_subnav(module_key: str | None, user: User, db: Session):
    """A navegação expõe tarefas; controles raros ficam em Avançado.

    A autorização continua sendo aplicada no backend de cada rota, inclusive
    quando alguém digita a URL diretamente.
    """
    if module_key == "equipment":
        return [{"label":"Inventário e situação", "href":"/equipment", "match":["/equipment"]}]
    if module_key == "personnel":
        items = [{"label":"Equipe", "href":"/personnel", "match":["/personnel"]},
                 {"label":"Gestão de treinamentos", "href":"/trainings", "match":["/trainings"]}]
        if user.role in ("master", "manager", "auditor"):
            items.append({"label":"Atividades e requisitos", "href":"/personnel-activities", "match":["/personnel-activities"]})
        if user.role in ("master", "manager") and user_has_module(db, user, "personnel", manage=True):
            items.append({"label":"Funções e responsabilidades", "href":"/personnel-functions", "match":["/personnel-functions"]})
        return items
    if module_key == "records":
        if user.role in ('master','manager') and user_has_module(db, user, "records", manage=True):
            items = [{"label":"Registros", "href":"/records", "match":["/records"]}]
            items.append({"label":"Resolver pendências", "href":"/records?view=pendencias&retention_filter=needs_review", "match":[]})
            items.append({"label":"Administração", "href":"/records?view=administrar", "match":[]})
            if user.role=='master':
                items.append({"label":"Configurar prazos", "href":"/records/retention-policies", "match":["/records/retention-policies"]})
            items.insert(1,{"label":"Novo registro", "href":"/records/new", "match":["/records/new"]})
            return items
        return [{"label":"Registros", "href":"/records", "match":["/records"]}]
    if module_key != "documents":
        return []
    if user.role == "user":
        return [
            {"label":"Visão geral", "href":"/module/documents", "match":["/module/documents"]},
            {"label":"Consultar documentos", "href":"/documents", "match":["/documents"]},
            {"label":"Minhas pendências", "href":"/my-documents?filter=pending", "match":[]},
        ]
    items = [
        {"label":"Painel", "href":"/module/documents", "match":["/module/documents"]},
        {"label":"Documentos", "href":"/documents", "match":["/documents"]},
    ]
    can_manage = (user.role in ("master", "manager") and user_has_module(db, user, "documents", manage=True))
    if can_manage:
        items.append({"label":"Acompanhar revisões", "href":"/documents/revisions", "match":["/documents/revisions"]})
        items.append({"label":"Ciências e pendências", "href":"/pending", "match":["/pending"]})
        items.append({"label":"Cópias controladas", "href":"/module/documents/copies", "match":["/module/documents/copies", "/copies"]})
    if can_manage or user.role == "auditor":
        items.append({"label":"Avançado", "href":"/module/documents/advanced", "match":["/module/documents/advanced","/module/documents/import","/module/documents/migration","/audit"]})
    return items


def ctx(request: Request, db: Session, **kwargs):
    user = current_user(request, db)
    org = user.organization if user else None
    platform_admin = current_platform_admin(request, db)
    role_labels = {"master":"Master", "manager":"Gestor / GT", "user":"Usuário", "auditor":"Auditor / Consulta"}
    active_module = _active_module(request.url.path) if user else None
    modules = visible_modules(db,user) if user else []
    if user:
        db.commit()  # persiste inicialização segura das permissões padrão em bases antigas
    base = {
        "request": request, "user": user, "org": org, "today": date.today(), "role_labels": role_labels,
        "tenant_theme": tenant_theme(org.primary_color, org.secondary_color) if org else {},
        "module_catalog": MODULE_CATALOG, "visible_modules": modules, "active_module": active_module,
        "active_module_meta": module_meta(active_module) if active_module else None,
        "module_subnav": _module_subnav(active_module,user,db) if user else [],
        "app_version": app.version,
        "platform_admin": platform_admin,
        "is_impersonating": bool(request.session.get("impersonating") and platform_admin and user),
    }
    if user and active_module in ('corrective','risks') and user.role in ('master','manager') and not request.session.get('impersonating'):
        from .ai_module import client_enabled, reason
        from .ai_models import AIClient, AISettings
        from .ai_guided import QUESTIONS, GROUPS
        base['ai_available'] = client_enabled(db,user) and user_has_module(db,user,active_module,manage=True)
        base.update(ai_questions=QUESTIONS,ai_groups=[(label,list(fields.items())) for label,fields in GROUPS])
        if base['ai_available']:
            client=db.get(AIClient,user.org_id)
            base.update(ai_mode=client.mode,ai_why=reason(db,db.get(AISettings,1),client),ai_questions=QUESTIONS,ai_groups=[(label,list(fields.items())) for label,fields in GROUPS])
    base.update(kwargs)
    return base


def platform_ctx(request: Request, db: Session, **kwargs):
    admin = current_platform_admin(request, db)
    base = {
        "request": request,
        "platform_admin": admin,
        "module_catalog": MODULE_CATALOG,
        "today": date.today(),
    }
    base.update(kwargs)
    return base


def google_service_for_org(org: Organization, timing: dict | None = None):
    creds = google_credentials_from_encrypted(org.google_oauth_token, timing=timing)
    service = google_drive_service(creds)
    return creds, service


def persist_google_credentials(org: Organization, creds) -> None:
    org.google_oauth_token = google_encrypt_token(google_credentials_json(creds))


def unique_slug(db: Session, name: str) -> str:
    base = slugify(name)
    candidate = base
    n = 2
    while db.query(Organization).filter_by(slug=candidate).first():
        candidate = f"{base}-{n}"
        n += 1
    return candidate


def create_organization_with_master(db: Session, organization: str, master_name: str, email: str, password: str,
                                    primary_color: str = "#1f6b4f", secondary_color: str = "#eef6f1") -> tuple[Organization, User]:
    org = Organization(
        name=organization.strip(), slug=unique_slug(db, organization),
        primary_color=primary_color or "#1f6b4f", secondary_color=secondary_color or "#eef6f1", active=True,
    )
    db.add(org); db.flush()
    user = User(
        org_id=org.id, name=master_name.strip(), email=email.strip().lower(),
        password_hash=hash_password(password), role="master", active=True,
        password_changed_at=datetime.utcnow(),
    )
    db.add(user); db.flush()
    created_groups=[]
    for name, desc in [
        ("Todos", "Documentos aplicáveis a todo o pessoal"),
        ("Qualidade", "Equipe do sistema de gestão"),
        ("Gerência Técnica", "Pessoal com responsabilidades técnicas"),
        ("Laboratório", "Equipe de laboratório"),
        ("Campo", "Equipe de amostragem/campo"),
    ]:
        g=Group(org_id=org.id, name=name, description=desc); db.add(g); created_groups.append(g)
    db.flush()
    user.groups=[g for g in created_groups if g.name in ("Todos","Qualidade")]
    ensure_org_modules(db, org.id)
    ensure_user_module_defaults(db, user)
    log(db, org.id, user.id, "Configuração inicial do ambiente", "organization", org.id, f"Organização criada: {org.name}")
    return org, user


@app.exception_handler(401)
async def unauthorized(request: Request, exc):
    if request.url.path.startswith("/platform"):
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/login", status_code=303)

@app.get("/health")
def health():
    return {"status":"ok", "version":app.version}

@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    if db.query(PlatformAdmin).count() == 0:
        return RedirectResponse("/platform/setup", status_code=303)
    if current_platform_admin(request, db) and not current_user(request, db):
        return RedirectResponse("/platform", status_code=303)
    if current_user(request, db):
        return RedirectResponse("/dashboard", status_code=303)
    return RedirectResponse("/login", status_code=303)


@app.get("/platform/setup", response_class=HTMLResponse)
def platform_setup_get(request: Request, db: Session = Depends(get_db)):
    if db.query(PlatformAdmin).count() > 0:
        return RedirectResponse("/login", status_code=303)
    return render("platform_setup.html", {"request":request, "error":None})


@app.post("/platform/setup", response_class=HTMLResponse)
def platform_setup_post(request: Request, name: str=Form(...), email: str=Form(...), password: str=Form(...), db: Session=Depends(get_db)):
    if db.query(PlatformAdmin).count() > 0:
        return RedirectResponse("/login", status_code=303)
    if not password_valid(password):
        return render("platform_setup.html", {"request":request, "error":"Use uma senha com pelo menos 10 caracteres."}, status_code=400)
    admin=PlatformAdmin(name=name.strip(),email=email.strip().lower(),password_hash=hash_password(password),password_changed_at=datetime.utcnow())
    db.add(admin); db.flush()
    platform_log(db,admin,"Conta Super Master criada",details=admin.email)
    db.commit()
    request.session.clear(); request.session["platform_admin_id"]=admin.id
    request.session["_pwdv_admin"] = admin.password_changed_at.isoformat()
    return RedirectResponse("/platform",status_code=303)


# Rota antiga mantida apenas para não quebrar favoritos da fase de protótipo.
@app.get("/setup")
def legacy_setup_redirect():
    return RedirectResponse("/platform/setup",status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_get(request: Request, db: Session = Depends(get_db)):
    if db.query(PlatformAdmin).count() == 0:
        return RedirectResponse("/platform/setup", status_code=303)
    return render("login.html", {"request":request, "error":None})

@app.post("/login", response_class=HTMLResponse)

def login_post(request: Request, email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    normalized=email.strip().lower()
    if login_blocked(request, normalized):
        return render("login.html", {"request":request, "error":"Muitas tentativas. Aguarde 15 minutos antes de tentar novamente."}, status_code=429)
    admin=db.query(PlatformAdmin).filter(func.lower(PlatformAdmin.email)==normalized,PlatformAdmin.active==True).first()
    if admin and verify_password(password,admin.password_hash):
        request.session.clear()
        request.session["platform_admin_id"]=admin.id
        request.session["_pwdv_admin"]=admin.password_changed_at.isoformat()
        login_succeeded(request, normalized)
        admin.last_login_at=datetime.utcnow()
        platform_log(db,admin,"Login Super Master")
        db.commit()
        return RedirectResponse("/platform",status_code=303)

    candidates=(db.query(User).join(Organization)
        .filter(func.lower(User.email)==normalized,User.active==True,User.deleted_at==None,Organization.active==True).all())
    matches=[u for u in candidates if verify_password(password,u.password_hash)
             and not _account_belongs_to_archived_person(db,u)]
    if len(matches) != 1:
        login_failed(request, normalized)
        message="E-mail ou senha inválidos."
        if len(matches) > 1:
            message="Estas credenciais correspondem a mais de um ambiente. Solicite ao administrador a diferenciação do acesso."
        return render("login.html", {"request":request, "error":message}, status_code=400)
    user=matches[0]
    login_succeeded(request, normalized)
    request.session.clear(); request.session["user_id"] = user.id
    request.session["_pwdv_user"] = user.password_changed_at.isoformat()
    user.last_login_at=datetime.utcnow()
    log(db, user.org_id, user.id, "Login", "user", user.id)
    db.commit()
    return RedirectResponse("/dashboard", status_code=303)

@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# =========================================================
# ADMINISTRAÇÃO GLOBAL DANKE N — SUPER MASTER
# =========================================================

@app.get("/platform", response_class=HTMLResponse)
def platform_dashboard(request: Request, db: Session=Depends(get_db), admin: PlatformAdmin=Depends(require_platform_admin)):
    request.session.pop("user_id", None)
    request.session.pop("impersonating", None)
    orgs=db.query(Organization).order_by(Organization.name).all()
    rows=[]
    today=date.today()
    attention_count=0
    for org in orgs:
        masters=(db.query(User).filter(User.org_id==org.id,User.role=="master",User.deleted_at==None).order_by(User.name).all())
        modules=ensure_org_modules(db,org.id)
        enabled=[m for m in MODULE_CATALOG if modules.get(m["key"]) and modules[m["key"]].enabled]
        last_login=db.query(func.max(User.last_login_at)).filter(User.org_id==org.id,User.deleted_at==None).scalar()
        flags=[]
        if not any(m.active for m in masters): flags.append("Sem Master ativo")
        if org.cloud_status not in ("connected","testing"): flags.append("Nuvem não conectada")
        if org.support_until and org.support_until <= today + timedelta(days=30): flags.append("Suporte próximo do vencimento")
        if not org.active: flags.append("Cliente suspenso")
        if flags: attention_count += 1
        rows.append({
            "org":org,
            "masters":masters,
            "enabled_modules":enabled,
            "user_count":db.query(User).filter(User.org_id==org.id,User.deleted_at==None).count(),
            "last_login":last_login,
            "flags":flags,
        })
    recent=db.query(PlatformAuditLog).order_by(PlatformAuditLog.created_at.desc()).limit(12).all()
    return render("platform_admin_dashboard.html",platform_ctx(
        request,db,organizations=rows,recent_logs=recent,
        stats={
            "clients":len(orgs),
            "active":sum(1 for o in orgs if o.active),
            "pilots":sum(1 for o in orgs if o.implementation_status in ("pilot","homologation","onboarding")),
            "cloud":sum(1 for o in orgs if o.cloud_status=="connected"),
            "attention":attention_count,
            "users":db.query(User).filter(User.deleted_at==None).count(),
        }
    ))


@app.post("/platform/organizations")
def platform_organization_create(
    request:Request, organization:str=Form(...), master_name:str=Form(...), master_email:str=Form(...),
    master_password:str=Form(...), primary_color:str=Form("#1f6b4f"), secondary_color:str=Form("#eef6f1"),
    db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)
):
    if not password_valid(master_password):
        raise HTTPException(400,"A senha inicial do Master deve ter entre 10 e 256 caracteres")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", primary_color) or not re.fullmatch(r"#[0-9a-fA-F]{6}", secondary_color):
        raise HTTPException(400, "Cor invalida: use formato hexadecimal #RRGGBB")
    org,master=create_organization_with_master(db,organization,master_name,master_email,master_password,primary_color,secondary_color)
    platform_log(db,admin,"Cliente criado",org.id,master.id,f"{org.name}; Master: {master.email}")
    db.commit()
    return RedirectResponse(f"/platform/organizations/{org.id}",status_code=303)


@app.get("/platform/organizations/{org_id}", response_class=HTMLResponse)
def platform_organization_detail(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    masters=(db.query(User).filter(User.org_id==org.id,User.role=="master",User.deleted_at==None).order_by(User.name).all())
    users=(db.query(User).filter(User.org_id==org.id,User.deleted_at==None).order_by(User.name).all())
    org_modules=ensure_org_modules(db,org.id)
    logs=db.query(PlatformAuditLog).filter_by(org_id=org.id).order_by(PlatformAuditLog.created_at.desc()).limit(20).all()
    document_count=db.query(Document).filter(Document.org_id==org.id).count()
    checklist={
        "master": any(m.active for m in masters),
        "module": bool(org_modules.get("documents") and org_modules["documents"].enabled),
        "cloud": org.cloud_status in ("planned","testing","connected"),
        "data": document_count > 0,
    }
    db.commit()
    return render("platform_org_detail.html",platform_ctx(
        request,db,org=org,masters=masters,users=users,org_modules=org_modules,logs=logs,
        document_count=document_count,checklist=checklist,google_config=client_secret_summary(),
        branding_suggestions=palette_suggestions(org.id,org.logo_path),
        google_connected=bool(org.google_oauth_token)
    ))


@app.post("/platform/organizations/{org_id}/update")
def platform_organization_update(
    org_id:int,request:Request,name:str=Form(...),commercial_note:str=Form(""),
    db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    org.name=name.strip(); org.commercial_note=commercial_note.strip()
    platform_log(db,admin,"Dados do cliente atualizados",org.id,details=org.name)
    db.commit(); return RedirectResponse(f"/platform/organizations/{org.id}",status_code=303)


@app.get("/platform/organizations/{org_id}/branding/logo")
def platform_organization_brand_logo(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    p=brand_file(org.id,org.logo_path)
    if not p: raise HTTPException(404)
    return FileResponse(str(p), media_type='image/png' if p.suffix.lower()=='.png' else None)

@app.post("/platform/organizations/{org_id}/branding/upload")
def platform_organization_brand_upload(
    org_id:int,request:Request,logo:UploadFile=File(...),
    db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    try:
        uploaded=save_brand_logo(logo,org.id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    org.logo_path=uploaded
    platform_log(db,admin,'Logomarca atualizada',org.id,details='Novo arquivo validado (PNG).')
    db.commit()
    return RedirectResponse(f'/platform/organizations/{org.id}#identidade',status_code=303)

@app.post("/platform/organizations/{org_id}/branding/colors")
def platform_organization_brand_colors(
    org_id:int,request:Request,primary_color:str=Form(...),secondary_color:str=Form(...),
    db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    try:
        primary,secondary=validate_palette(primary_color,secondary_color)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    previous=f'{org.primary_color} / {org.secondary_color}'
    org.primary_color=primary
    org.secondary_color=secondary
    platform_log(db,admin,'Paleta visual atualizada',org.id,details=f'{previous} -> {primary} / {secondary}')
    db.commit()
    return RedirectResponse(f'/platform/organizations/{org.id}#identidade',status_code=303)

@app.post("/platform/organizations/{org_id}/branding/reset")
def platform_organization_brand_reset(
    org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    org.primary_color=DEFAULT_PRIMARY
    org.secondary_color=DEFAULT_SOFT
    platform_log(db,admin,'Cores visuais restauradas',org.id,details='Paleta padrao SGQIA; logomarca preservada')
    db.commit()
    return RedirectResponse(f'/platform/organizations/{org.id}#identidade',status_code=303)

@app.post("/platform/organizations/{org_id}/portfolio")
def platform_organization_portfolio(
    org_id:int, request:Request, implementation_status:str=Form("pilot"), commercial_status:str=Form("pilot"),
    deployed_version:str=Form(""), contract_start:str=Form(""), support_until:str=Form(""), technical_note:str=Form(""),
    db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    if implementation_status not in {"onboarding","pilot","homologation","production","paused"}: raise HTTPException(400,"Status de implantação inválido")
    if commercial_status not in {"pilot","trial","active","paused","ended"}: raise HTTPException(400,"Status comercial inválido")
    org.implementation_status=implementation_status
    org.commercial_status=commercial_status
    org.deployed_version=deployed_version.strip() or None
    org.contract_start=parse_optional_date(contract_start)
    org.support_until=parse_optional_date(support_until)
    org.technical_note=technical_note.strip() or None
    platform_log(db,admin,"Implantação do cliente atualizada",org.id,details=f"{implementation_status}; {commercial_status}; versão {org.deployed_version or '—'}")
    db.commit(); return RedirectResponse(f"/platform/organizations/{org.id}#implantation",status_code=303)


@app.post("/platform/organizations/{org_id}/cloud")
def platform_organization_cloud(
    org_id:int, request:Request, cloud_provider:str=Form("local"), cloud_ownership:str=Form("client"),
    cloud_status:str=Form("not_configured"), cloud_account:str=Form(""), cloud_drive_id:str=Form(""),
    cloud_root_folder_id:str=Form(""), cloud_note:str=Form(""),
    db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    if cloud_provider not in {"local","google_drive","onedrive","other"}: raise HTTPException(400,"Provedor de nuvem inválido")
    if cloud_ownership not in {"client","danken","mixed"}: raise HTTPException(400,"Titularidade de nuvem inválida")
    if cloud_status not in {"not_configured","planned","testing","connected","error"}: raise HTTPException(400,"Status de nuvem inválido")
    if cloud_provider=="google_drive" and cloud_status=="connected" and not org.google_oauth_token:
        raise HTTPException(400,"Para Google Drive, o status Conectada só pode ser usado após a autorização OAuth e homologação do Drive")
    org.cloud_provider=cloud_provider; org.cloud_ownership=cloud_ownership; org.cloud_status=cloud_status
    org.cloud_account=cloud_account.strip() or None
    org.cloud_drive_id=cloud_drive_id.strip() or None
    org.cloud_root_folder_id=cloud_root_folder_id.strip() or None
    org.cloud_note=cloud_note.strip() or None
    platform_log(db,admin,"Configuração de nuvem atualizada",org.id,details=f"{cloud_provider}; {cloud_ownership}; {cloud_status}")
    db.commit(); return RedirectResponse(f"/platform/organizations/{org.id}#cloud",status_code=303)


@app.post("/platform/organizations/{org_id}/toggle")
def platform_organization_toggle(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    org.active=not org.active
    platform_log(db,admin,"Cliente ativado" if org.active else "Cliente suspenso",org.id,details=org.name)
    db.commit(); return RedirectResponse(f"/platform/organizations/{org.id}",status_code=303)


async def parse_commercial_modules(request):
    form=await request.form();changes={}
    for k,v in form.multi_items():
        if k=='_csrf':continue
        if not k.startswith('module_') or k[7:] in changes or v not in ('true','false'):raise HTTPException(400,'Seleção de módulos inválida')
        meta=module_meta(k[7:])
        if not meta or not meta['implemented']:raise HTTPException(400,'Módulo indisponível')
        changes[k[7:]]=v=='true'
    if not changes:raise HTTPException(400,'Nenhum módulo informado')
    return changes

@app.post("/platform/organizations/{org_id}/modules")
async def platform_modules_batch(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org:raise HTTPException(404)
    changes=await parse_commercial_modules(request);rows=ensure_org_modules(db,org.id)
    for key,enabled in changes.items():
        row=rows[key]
        if row.enabled==enabled:continue
        row.enabled=enabled
        platform_log(db,admin,'Módulo comercial atualizado',org.id,details=f'{key}: {"habilitado" if enabled else "desabilitado"}')
    db.commit()
    return RedirectResponse(f'/platform/organizations/{org.id}?modules_saved=1#modules',303)

@app.post("/platform/organizations/{org_id}/modules/{module_key}")
def platform_module_toggle(org_id:int,module_key:str,request:Request,enabled:bool=Form(False),db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id); meta=module_meta(module_key)
    if not org or not meta: raise HTTPException(404)
    if enabled and not meta["implemented"]:
        raise HTTPException(400,"Este módulo ainda está em desenvolvimento")
    rows=ensure_org_modules(db,org.id); row=rows[module_key]; row.enabled=bool(enabled)
    platform_log(db,admin,"Módulo comercial atualizado",org.id,details=f"{module_key}: {'habilitado' if row.enabled else 'desabilitado'}")
    db.commit(); return RedirectResponse(f"/platform/organizations/{org.id}#modules",status_code=303)


@app.post("/platform/organizations/{org_id}/masters")
def platform_master_create(
    org_id:int,request:Request,name:str=Form(...),email:str=Form(...),password:str=Form(...),
    db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    if not password_valid(password): raise HTTPException(400,"A senha deve ter entre 10 e 256 caracteres")
    if db.query(User).filter_by(org_id=org.id,email=email.strip().lower()).first():
        raise HTTPException(400,"Já existe usuário com esse e-mail neste cliente")
    master=User(org_id=org.id,name=name.strip(),email=email.strip().lower(),password_hash=hash_password(password),role="master",active=True,password_changed_at=datetime.utcnow())
    all_group=ensure_all_group(db,org.id); quality=db.query(Group).filter_by(org_id=org.id,name="Qualidade").first()
    master.groups=[g for g in (all_group,quality) if g]
    db.add(master); db.flush(); ensure_user_module_defaults(db,master)
    reconcile_document_distribution(db,org.id)
    log(db,org.id,None,"Master criado pela administração SGQIA","user",master.id,master.email)
    platform_log(db,admin,"Master do cliente criado",org.id,master.id,master.email)
    db.commit(); return RedirectResponse(f"/platform/organizations/{org.id}",status_code=303)


@app.post("/platform/users/{uid}/credentials")
def platform_user_credentials(
    uid:int,request:Request,name:str=Form(...),email:str=Form(...),new_password:str=Form(""),active:bool=Form(False),
    db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)
):
    target=db.get(User,uid)
    if not target or target.deleted_at is not None: raise HTTPException(404)
    normalized=email.strip().lower()
    exists=db.query(User).filter(User.org_id==target.org_id,func.lower(User.email)==normalized,User.id!=target.id).first()
    if exists: raise HTTPException(400,"Já existe usuário com esse e-mail neste cliente")
    before_email=target.email
    target.name=name.strip(); target.email=normalized; target.active=bool(active)
    changes=[]
    if before_email!=target.email: changes.append(f"e-mail: {before_email} → {target.email}")
    if new_password.strip():
        if not password_valid(new_password): raise HTTPException(400,"A nova senha deve ter entre 10 e 256 caracteres")
        target.password_hash=hash_password(new_password); target.password_changed_at=datetime.utcnow(); changes.append("senha redefinida")
    changes.append("ativo" if target.active else "inativo")
    ensure_all_membership(db,target)
    reconcile_document_distribution(db,target.org_id)
    platform_log(db,admin,"Credenciais de usuário atualizadas",target.org_id,target.id,"; ".join(changes))
    log(db,target.org_id,None,"Credenciais atualizadas pela administração SGQIA","user",target.id,"; ".join(changes))
    db.commit(); return RedirectResponse(f"/platform/organizations/{target.org_id}",status_code=303)


@app.post("/platform/impersonate/{uid}")
def platform_impersonate(uid:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    target=db.get(User,uid)
    if not target or target.role!="master" or not target.active or target.deleted_at is not None or not target.organization.active:
        raise HTTPException(400,"Selecione um Master ativo de um cliente ativo")
    request.session["user_id"]=target.id
    request.session["_pwdv_user"]=target.password_changed_at.isoformat()
    request.session["impersonating"]=True
    platform_log(db,admin,"Acesso assistido iniciado",target.org_id,target.id,f"Entrou como Master {target.email}")
    log(db,target.org_id,None,"Acesso assistido pelo SGQIA","user",target.id,f"Super Master {admin.email} iniciou acesso ao ambiente")
    db.commit(); return RedirectResponse("/dashboard",status_code=303)


@app.post("/platform/return")
def platform_return(request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    uid=request.session.get("user_id")
    if uid:
        target=db.get(User,uid)
        if target:
            platform_log(db,admin,"Acesso assistido encerrado",target.org_id,target.id,target.email)
            log(db,target.org_id,None,"Acesso assistido encerrado","user",target.id,f"Super Master {admin.email} retornou ao painel global")
    request.session.pop("user_id",None); request.session.pop("_pwdv_user",None); request.session.pop("impersonating",None)
    db.commit(); return RedirectResponse("/platform",status_code=303)


@app.get("/platform/audit", response_class=HTMLResponse)
def platform_audit(request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    logs=db.query(PlatformAuditLog).order_by(PlatformAuditLog.created_at.desc()).limit(500).all()
    return render("platform_audit.html",platform_ctx(request,db,logs=logs))



# =========================================================
# INTEGRAÇÕES GLOBAIS / GOOGLE WORKSPACE
# =========================================================

@app.get("/platform/integrations", response_class=HTMLResponse)
def platform_integrations(request:Request, db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)):
    return render("platform_integrations.html", platform_ctx(
        request, db,
        google_config=client_secret_summary(),
        redirect_uri=google_redirect_uri(request),
    ))


@app.post("/platform/integrations/google/client-secret")
def platform_google_client_secret_upload(
    request:Request, file:UploadFile=File(...), db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)
):
    if not file.filename or not file.filename.lower().endswith(".json"):
        raise HTTPException(400, "Envie o arquivo JSON do cliente OAuth do Google Cloud")
    try:
        summary=save_client_secret(file)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    platform_log(db,admin,"Credencial OAuth Google configurada",details=f"tipo={summary.get('kind')}; client_id={summary.get('client_id')}")
    db.commit()
    return RedirectResponse("/platform/integrations?ok=google",status_code=303)


@app.post("/platform/integrations/google/remove")
def platform_google_client_secret_remove(request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    delete_client_secret()
    platform_log(db,admin,"Credencial OAuth Google removida")
    db.commit()
    return RedirectResponse("/platform/integrations",status_code=303)


@app.get("/platform/organizations/{org_id}/google", response_class=HTMLResponse)
def platform_google_org(org_id:int, request:Request, db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    drives=[]; google_error=None; account=None; service=None
    if org.google_oauth_token:
        try:
            creds,service=google_service_for_org(org)
            account=google_account_info(service)
            drives=google_list_shared_drives(service)
            persist_google_credentials(org,creds)
            org.google_last_error=None
            db.commit()
        except Exception as exc:
            google_error=str(exc)
            org.google_last_error=google_error
            db.commit()
    structure={}
    if org.cloud_structure_json:
        try: structure=json.loads(org.cloud_structure_json)
        except Exception: structure={}
    # Categorias dos registros sao criadas dinamicamente pelo envio de evidencias.
    # Nunca inferir sua ausencia a partir do mapa fixo de homologacao.
    records_category_folders=[]; records_folder_warning=False
    records_parent_id=structure.get('03_REGISTROS') if isinstance(structure,dict) else None
    if service is not None and org.cloud_drive_id and records_parent_id:
        try:
            records_category_folders=google_list_direct_subfolders(service, org.cloud_drive_id, records_parent_id)
        except Exception:
            import logging
            logging.getLogger('sgqia.drive').warning(
                'Consulta de categorias de registros indisponivel org=%s', org.id, exc_info=True)
            records_folder_warning=True
    # Mesmo criterio de registros_module.py: anexos sem vinculo de copia
    # verificada no Drive. Nao confundir com pendencias de prazo de guarda.
    records_attachments_total=(db.query(EvidenceAttachment.id)
        .filter(EvidenceAttachment.org_id==org.id).count())
    records_unsynced_count=(db.query(EvidenceAttachment.id)
        .outerjoin(EvidenceDriveCopy,
            (EvidenceDriveCopy.attachment_id==EvidenceAttachment.id) &
            (EvidenceDriveCopy.org_id==org.id))
        .filter(EvidenceAttachment.org_id==org.id,
                EvidenceDriveCopy.id.is_(None)).count())
    auth_message = str(google_error or org.google_last_error or '').lower()
    oauth_needs_reconnect = any(marker in auth_message for marker in (
        'invalid_grant', 'token has been expired', 'expired or revoked',
        'refresh token', 'token google ausente', 'autorizacao google sem',
    ))
    return render("platform_google.html",platform_ctx(
        request,db,org=org,google_config=client_secret_summary(),redirect_uri=google_redirect_uri(request),
        drives=drives,google_error=google_error,account=account,structure=structure,
        records_category_folders=records_category_folders,
        records_folder_warning=records_folder_warning,
        oauth_needs_reconnect=oauth_needs_reconnect,
        records_unsynced_count=records_unsynced_count,
        records_attachments_total=records_attachments_total,
        callback_is_local=google_redirect_uri(request).startswith(('http://127.0.0.1:', 'http://localhost:')),
    ))


@app.get("/platform/organizations/{org_id}/google/connect")
def platform_google_connect(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    try:
        # Estado assinado e com prazo: callback continua seguro mesmo se o cookie
        # de sessao nao retornar apos a visita a accounts.google.com.
        pwdv=admin.password_changed_at.isoformat() if admin.password_changed_at else ''
        state=make_google_oauth_state(org.id,admin.id,pwdv)
        flow=google_build_flow(request=request)
        authorization_url,_=flow.authorization_url(
            access_type="offline", include_granted_scopes="true", prompt="consent", state=state
        )
    except Exception as exc:
        raise HTTPException(400,"Nao foi possivel iniciar a autorizacao Google. Verifique as configuracoes OAuth.") from exc
    platform_log(db,admin,"Autorização Google iniciada",org.id,details=org.name)
    db.commit()
    return RedirectResponse(authorization_url,status_code=302)


@app.get("/platform/google/callback")
def platform_google_callback(request:Request,db:Session=Depends(get_db)):
    """Conclui OAuth usando estado assinado, sem depender da sessao no retorno.

    O estado somente pode ter sido emitido pela rota autenticada de conexao,
    vale ate 20 minutos e e vinculado ao administrador e ao laboratorio.
    A troca OAuth usa o HTTPS cadastrado, sem confiar no Host do navegador.
    """
    try:
        state=str(request.query_params.get('state') or '')
        context=read_google_oauth_state(state)
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc

    admin=db.get(PlatformAdmin,context['admin'])
    if (not admin or not admin.active or
        (admin.password_changed_at.isoformat() if admin.password_changed_at else '') != context['pwdv']):
        raise HTTPException(403,'Conta administrativa alterada durante a autorizacao. Inicie novamente.')
    browser_admin=request.session.get('platform_admin_id')
    if browser_admin is not None and str(browser_admin) != str(admin.id):
        raise HTTPException(403,'Sessao de administrador diferente daquela que iniciou a autorizacao.')
    org=db.get(Organization,context['org'])
    if not org:
        raise HTTPException(404,'Laboratorio associado a autorizacao nao encontrado.')
    if request.query_params.get('error'):
        raise HTTPException(400,'O Google nao concedeu a autorizacao. Nenhum token anterior foi alterado.')
    if not request.query_params.get('code'):
        raise HTTPException(400,'O Google nao retornou codigo de autorizacao. Tente novamente.')

    try:
        flow=google_build_flow(state=state,request=request)
        # Usa exclusivamente o redirect configurado no SGQIA/Google Cloud.
        # A requisição na rede local pode estar em HTTP atras do Cloudflare Tunnel.
        callback_uri=google_redirect_uri(request)
        authorization_response = callback_uri + '?' + str(request.url.query)
        google_fetch_token(flow, authorization_response=authorization_response)
        creds=flow.credentials
        if not getattr(creds,'refresh_token',None):
            raise RuntimeError('O Google nao forneceu refresh token. A credencial anterior foi preservada.')

        # Antes de substituir a credencial do laboratorio, confirma a conta.
        service=google_drive_service(creds)
        account=google_account_info(service)
        authorized_email=(account.get('emailAddress') or '').strip().casefold()
        expected_email=(org.cloud_account or '').strip().casefold()
        if not authorized_email:
            raise RuntimeError('O Google nao retornou a conta autorizada. Token anterior preservado.')
        if expected_email and authorized_email != expected_email:
            raise RuntimeError(
                'Foi selecionada outra conta Google. Autorize com a mesma conta que ja opera o Drive do laboratorio. '
                'Os dados anteriores foram preservados.'
            )
        # Se havia um Drive vinculado, valida o acesso antes de aceitar o novo token.
        if org.cloud_drive_id:
            google_test_shared_drive(service,org.cloud_drive_id)

        # Unica substituicao persistente: credenciais e status. IDs e vínculos
        # existentes nao sao apagados nem recriados nesta autorizacao.
        org.google_oauth_token=google_encrypt_token(google_credentials_json(creds))
        org.google_connected_at=datetime.utcnow()
        org.google_last_error=None
        org.cloud_provider='google_drive'
        org.cloud_ownership='client'
        org.cloud_status='connected' if org.cloud_drive_id and org.cloud_structure_json else 'testing'
        org.cloud_account=account.get('emailAddress')
        platform_log(db,admin,'Google Workspace autorizado',org.id,details=org.cloud_account)
        db.commit()
    except Exception as exc:
        db.rollback()
        # Nunca desliga Drive nem apaga token anterior em erros de reconexao.
        # Nao registrar query OAuth, codigo nem credenciais no log/retorno.
        from logging import getLogger
        getLogger('sgqia.oauth').warning('Falha no retorno OAuth para org_id=%s; tipo=%s',org.id,type(exc).__name__)
        raise HTTPException(400,'Falha ao concluir reconexao Google. Verifique a conta e as permissoes do Drive, '
                                'e tente novamente. O vinculo anterior foi preservado.') from exc

    return RedirectResponse(f'/platform/organizations/{org.id}/google?reconnected=1',status_code=303)


@app.post("/platform/organizations/{org_id}/google/select-drive")
def platform_google_select_drive(
    org_id:int, request:Request, drive_id:str=Form(...), db:Session=Depends(get_db), admin:PlatformAdmin=Depends(require_platform_admin)
):
    org=db.get(Organization,org_id)
    if not org or not org.google_oauth_token: raise HTTPException(404)
    try:
        creds,service=google_service_for_org(org)
        drives=google_list_shared_drives(service)
        chosen=next((d for d in drives if d.get("id")==drive_id),None)
        if not chosen: raise HTTPException(400,"Drive compartilhado não encontrado para a conta autorizada")
        org.cloud_drive_id=drive_id
        org.cloud_root_folder_id=drive_id
        org.cloud_provider="google_drive"; org.cloud_ownership="client"; org.cloud_status="testing"
        org.cloud_note=f"Drive compartilhado selecionado: {chosen.get('name','')}"
        persist_google_credentials(org,creds)
        platform_log(db,admin,"Drive compartilhado selecionado",org.id,details=f"{chosen.get('name')} ({drive_id})")
        db.commit()
    except HTTPException: raise
    except Exception as exc:
        org.google_last_error=str(exc); org.cloud_status="error"; db.commit(); raise HTTPException(400,str(exc))
    return RedirectResponse(f"/platform/organizations/{org.id}/google",status_code=303)


@app.post("/platform/organizations/{org_id}/google/test")
def platform_google_test(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org or not org.google_oauth_token or not org.cloud_drive_id:
        raise HTTPException(400,"Autorize o Google Workspace e selecione um Drive compartilhado antes do teste")
    try:
        creds,service=google_service_for_org(org)
        result=google_test_shared_drive(service,org.cloud_drive_id)
        org.google_last_test_at=datetime.utcnow(); org.google_last_error=None
        # Teste de leitura nao deve rebaixar repositorio ja homologado.
        # Somente integracoes ainda sem estrutura validada passam a 'testing'.
        if org.cloud_status != 'connected':
            org.cloud_status='testing'
        persist_google_credentials(org,creds)
        platform_log(db,admin,"Teste Google Drive concluído",org.id,details=f"Drive {result['drive'].get('name')}; leitura OK")
        db.commit()
    except Exception as exc:
        org.google_last_test_at=datetime.utcnow(); org.google_last_error=str(exc); org.cloud_status="error"; db.commit()
        raise HTTPException(400,f"Falha no teste do Drive: {exc}")
    return RedirectResponse(f"/platform/organizations/{org.id}/google?tested=1",status_code=303)


@app.post("/platform/organizations/{org_id}/google/create-structure")
def platform_google_create_structure(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org or not org.google_oauth_token or not org.cloud_drive_id:
        raise HTTPException(400,"Conecte e selecione o Drive compartilhado antes de criar a estrutura")
    try:
        creds,service=google_service_for_org(org)
        structure=google_ensure_sgq_structure(service,org.cloud_drive_id)
        org.cloud_structure_json=json.dumps(structure,ensure_ascii=False)
        org.cloud_root_folder_id=org.cloud_drive_id
        org.cloud_status="connected"; org.google_last_test_at=datetime.utcnow(); org.google_last_error=None
        persist_google_credentials(org,creds)
        platform_log(db,admin,"Estrutura SGQ criada/verificada no Google Drive",org.id,details=f"{len(structure)} pastas mapeadas")
        db.commit()
    except Exception as exc:
        org.google_last_error=str(exc); org.cloud_status="error"; db.commit(); raise HTTPException(400,f"Falha ao criar estrutura: {exc}")
    return RedirectResponse(f"/platform/organizations/{org.id}/google?structure=1",status_code=303)


@app.post("/platform/organizations/{org_id}/google/disconnect")
def platform_google_disconnect(org_id:int,request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    org=db.get(Organization,org_id)
    if not org: raise HTTPException(404)
    org.google_oauth_token=None; org.google_connected_at=None; org.google_last_test_at=None; org.google_last_error=None
    org.cloud_drive_id=None; org.cloud_root_folder_id=None; org.cloud_structure_json=None
    org.cloud_status="planned" if org.cloud_provider=="google_drive" else "not_configured"
    platform_log(db,admin,"Google Workspace desconectado",org.id,details=org.name)
    db.commit()
    return RedirectResponse(f"/platform/organizations/{org.id}/google",status_code=303)


# =========================================================
# IMPORTAÇÃO ASSISTIDA DO FQ01-00
# =========================================================

def _import_batch_for_user(db:Session,batch_id:int,user:User) -> DocumentImportBatch:
    batch=db.get(DocumentImportBatch,batch_id)
    if not batch or batch.org_id!=user.org_id: raise HTTPException(404)
    return batch


@app.get("/module/documents/import",response_class=HTMLResponse)
def document_import_home(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db,user)
    batches=db.query(DocumentImportBatch).filter_by(org_id=user.org_id).order_by(DocumentImportBatch.created_at.desc()).all()
    return render("document_import.html",ctx(request,db,batches=batches))


@app.post("/module/documents/import/upload")
def document_import_upload(
    request:Request,file:UploadFile=File(...),db:Session=Depends(get_db),user:User=Depends(require_user)
):
    document_management_only(db,user)
    if not file.filename or Path(file.filename).suffix.lower() not in {".xlsx",".xlsm"}:
        raise HTTPException(400,"Envie a planilha FQ01-00 em formato .xlsx ou .xlsm")
    token=uuid.uuid4().hex
    path=save_import_upload(file,user.org_id,token)
    try:
        parsed=parse_fq01(path)
    except Exception as exc:
        try: Path(path).unlink(missing_ok=True)
        except Exception: pass
        raise HTTPException(400,f"Não foi possível ler o FQ01-00: {exc}")
    batch=DocumentImportBatch(
        org_id=user.org_id,uploaded_by_id=user.id,source_name=file.filename,stored_path=path,
        warnings=" | ".join(parsed.get("warnings") or []) or None,status="preview"
    )
    db.add(batch); db.flush()
    code_counts={}
    for data in parsed["items"]:
        key=(data["code"] or "").strip().upper()
        code_counts[key]=code_counts.get(key,0)+1
    for data in parsed["items"]:
        key=(data["code"] or "").strip().upper()
        existing=db.query(Document).filter(Document.org_id==user.org_id,func.lower(Document.code)==data["code"].lower()).first()
        if code_counts.get(key,0)>1:
            extra=f"Código repetido em {code_counts[key]} linhas do FQ01-00; revisar manualmente antes de cadastrar."
            data["issues"]=(data.get("issues")+" | " if data.get("issues") else "")+extra
        item=DocumentImportItem(batch_id=batch.id,**data)
        if existing:
            item.import_action="skip_duplicate"; item.duplicate_document_id=existing.id
        elif code_counts.get(key,0)>1:
            item.import_action="skip_duplicate"
        db.add(item)
    log(db,user.org_id,user.id,"FQ01-00 carregado para prévia","import",batch.id,f"{file.filename}; {parsed['summary']['total']} registros")
    db.commit()
    return RedirectResponse(f"/module/documents/import/{batch.id}",status_code=303)


@app.get("/module/documents/import/{batch_id}",response_class=HTMLResponse)
def document_import_preview(batch_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db,user); batch=_import_batch_for_user(db,batch_id,user)
    items=db.query(DocumentImportItem).filter_by(batch_id=batch.id).order_by(DocumentImportItem.kind,DocumentImportItem.code).all()
    summary={
        "total":len(items),
        "internal":sum(1 for i in items if i.kind=="internal"),
        "external":sum(1 for i in items if i.kind=="external"),
        "create":sum(1 for i in items if i.import_action=="create"),
        "duplicates":sum(1 for i in items if i.import_action=="skip_duplicate"),
        "issues":sum(1 for i in items if i.issues),
    }
    return render("document_import_preview.html",ctx(request,db,batch=batch,items=items,summary=summary))


@app.post("/module/documents/import/{batch_id}/apply")
def document_import_apply(
    batch_id:int,request:Request,item_ids:list[int]=Form(default=[]),require_ack_selected:bool=Form(False),db:Session=Depends(get_db),user:User=Depends(require_user)
):
    document_management_only(db,user); batch=_import_batch_for_user(db,batch_id,user)
    if batch.status not in {"preview","partial"}: raise HTTPException(400,"Este lote já foi finalizado")
    selected=set(item_ids)
    if not selected: raise HTTPException(400,"Selecione ao menos um documento para importar")
    items=db.query(DocumentImportItem).filter(DocumentImportItem.batch_id==batch.id,DocumentImportItem.id.in_(selected)).all()
    created=0; skipped=0
    groups={g.name:g for g in db.query(Group).filter_by(org_id=user.org_id).all()}
    for item in items:
        existing=db.query(Document).filter_by(org_id=user.org_id,code=item.code).first()
        if existing or item.import_action=="skip_duplicate":
            item.import_action="skip_duplicate"; item.duplicate_document_id=existing.id if existing else item.duplicate_document_id; skipped+=1; continue
        next_review=add_months(item.review_date,12) if item.review_date and item.status=="active" else None
        d=Document(
            org_id=user.org_id,code=item.code,title=item.title,doc_type=item.doc_type,area=item.area or "",
            status=item.status,review_interval_months=12,next_review_date=next_review,requires_ack_default=require_ack_selected
        )
        db.add(d); db.flush()
        if item.kind=="external":
            db.add(ExternalReference(
                document_id=d.id,issuing_body=item.issuing_body or None,source_url=item.source_url or None,
                edition=item.edition or None,last_verified=item.last_verified,next_verification=None,
                impact_assessment="Importado do FQ01-00; periodicidade futura deve ser confirmada."
            ))
            # Documentos externos normalmente não trazem uma "revisão" interna. Quando
            # o Master opta por exigir ciência na importação, criamos uma versão de
            # controle para associar a edição vigente às pendências dos usuários.
            if item.status=="active" and require_ack_selected:
                label=(item.edition or "Vigente").strip()[:30] or "Vigente"
                rev=DocumentRevision(
                    document_id=d.id,revision=label,status="published",
                    change_summary="Versão externa vigente registrada na migração do FQ01-00 para controle de distribuição e ciência.",
                    created_by_id=user.id,approved_by_id=None,effective_date=None,requires_ack=True,requires_training=False
                )
                db.add(rev); db.flush(); d.current_revision_id=rev.id
        elif item.revision:
            rev=DocumentRevision(
                document_id=d.id,revision=item.revision,status="published" if item.status=="active" else "obsolete",
                change_summary="Importado do cadastro legado FQ01-00. Aprovação/vigência devem ser conferidas no documento original.",
                created_by_id=user.id,approved_by_id=None,effective_date=None,requires_ack=(require_ack_selected and item.status=="active"),requires_training=False
            )
            db.add(rev); db.flush()
            if item.status=="active": d.current_revision_id=rev.id
        try: suggested=json.loads(item.suggested_groups or "[]")
        except Exception: suggested=[]
        for group_name in suggested:
            group=groups.get(group_name)
            if group and not db.query(DocumentAssignment).filter_by(document_id=d.id,group_id=group.id).first():
                db.add(DocumentAssignment(document_id=d.id,group_id=group.id,access_level="read"))
        db.flush()
        if d.current_revision_id:
            sync_revision_requirements(db, db.get(DocumentRevision,d.current_revision_id))
        item.import_action="applied"; item.created_document_id=d.id; created+=1
        log(db,user.org_id,user.id,"Documento importado do FQ01-00","document",d.id,f"{d.code} - {d.title}")
    db.flush()
    remaining=db.query(DocumentImportItem).filter_by(batch_id=batch.id,import_action="create").count()
    batch.status="partial" if remaining else "applied"
    if not remaining: batch.applied_at=datetime.utcnow()
    log(db,user.org_id,user.id,"Importação FQ01-00 aplicada","import",batch.id,f"{created} criado(s); {skipped} ignorado(s); {remaining} pendente(s) no lote")
    db.commit()
    return RedirectResponse(f"/module/documents/import/{batch.id}?applied=1",status_code=303)


@app.post("/module/documents/import/{batch_id}/cancel")
def document_import_cancel(batch_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db,user); batch=_import_batch_for_user(db,batch_id,user)
    if batch.status=="preview": batch.status="cancelled"
    log(db,user.org_id,user.id,"Prévia de importação cancelada","import",batch.id,batch.source_name)
    db.commit(); return RedirectResponse("/module/documents/import",status_code=303)



# =========================================================
# v0.7 · ASSISTENTE DE MIGRAÇÃO GOOGLE DRIVE
# =========================================================

def _cloud_structure(org: Organization) -> dict[str, str]:
    try:
        data = json.loads(org.cloud_structure_json or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalize_match_text(value: str | None) -> str:
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch)).lower()
    return " ".join(re.findall(r"[a-z0-9]+", value))


def _compact_match_text(value: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", _normalize_match_text(value))


def _target_folder_key(doc: Document) -> str:
    if doc.external:
        body = _normalize_match_text(" ".join(filter(None, [doc.external.issuing_body, doc.code, doc.title])))
        if "abnt" in body or "nbr" in body:
            return "02_DOCUMENTOS_EXTERNOS/ABNT"
        if "cgc" in body or "inmetro" in body:
            return "02_DOCUMENTOS_EXTERNOS/CGCRE"
        if "cetesb" in body or "l9" in body:
            return "02_DOCUMENTOS_EXTERNOS/CETESB"
        if any(x in body for x in ("iat", "sedest", "parana")):
            return "02_DOCUMENTOS_EXTERNOS/IAT"
        return "02_DOCUMENTOS_EXTERNOS/OUTROS"
    kind = (doc.doc_type or "").lower()
    if "qualidade" in kind or doc.code.upper().startswith("MQ"):
        return "01_DOCUMENTOS_VIGENTES/MQ"
    if "proced" in kind or doc.code.upper().startswith("PQ"):
        return "01_DOCUMENTOS_VIGENTES/PQ"
    if "trein" in kind or doc.code.upper().startswith("MT"):
        return "01_DOCUMENTOS_VIGENTES/MT"
    if "form" in kind or doc.code.upper().startswith("FQ"):
        return "01_DOCUMENTOS_VIGENTES/FQ_MODELOS"
    return "01_DOCUMENTOS_VIGENTES"


def _target_revision(doc: Document) -> DocumentRevision | None:
    if doc.current_revision_id:
        return next((r for r in doc.revisions if r.id == doc.current_revision_id), None)
    if doc.revisions:
        return sorted(doc.revisions, key=lambda r: r.created_at or datetime.min, reverse=True)[0]
    return None


def _active_drive_link(db: Session, doc: Document) -> DocumentFileLink | None:
    rev = _target_revision(doc)
    q = db.query(DocumentFileLink).filter_by(org_id=doc.org_id, document_id=doc.id, active=True)
    if rev:
        link = q.filter_by(revision_id=rev.id).order_by(DocumentFileLink.linked_at.desc()).first()
        if link:
            return link
    return q.filter(DocumentFileLink.revision_id == None).order_by(DocumentFileLink.linked_at.desc()).first()


def _candidate_score(doc: Document, file_meta: dict, target_parent_id: str | None) -> tuple[int, list[str]]:
    name = file_meta.get("name") or ""
    name_norm = _normalize_match_text(name)
    name_compact = _compact_match_text(name)
    code_compact = _compact_match_text(doc.code)
    title_norm = _normalize_match_text(doc.title)
    reasons: list[str] = []
    score = 0.0

    if code_compact and code_compact in name_compact:
        score += 68
        reasons.append("código encontrado no nome")
    else:
        code_ratio = SequenceMatcher(None, code_compact, name_compact[: max(len(code_compact), 1) + 8]).ratio() if code_compact else 0
        score += min(26, code_ratio * 26)

    title_tokens = {x for x in title_norm.split() if len(x) >= 4}
    name_tokens = set(name_norm.split())
    if title_tokens:
        overlap = len(title_tokens & name_tokens) / max(1, len(title_tokens))
        score += overlap * 20
        if overlap >= .45:
            reasons.append("título semelhante")

    rev = _target_revision(doc)
    revision_label = (rev.revision if rev else (doc.external.edition if doc.external else "")) or ""
    rev_compact = _compact_match_text(revision_label)
    if rev_compact and (f"rev{rev_compact}" in name_compact or f"revisao{rev_compact}" in name_compact or rev_compact in name_compact):
        score += 8
        reasons.append("revisão/edição compatível")

    parents = file_meta.get("parents") or []
    if target_parent_id and target_parent_id in parents:
        score += 4
        reasons.append("pasta esperada")

    score = int(max(0, min(100, round(score))))
    return score, reasons


def _confidence_label(score: int) -> tuple[str, str]:
    if score >= 90:
        return "Forte", "published"
    if score >= 75:
        return "Provável", "warning"
    if score >= 55:
        return "Revisar", "draft"
    return "Baixa", "obsolete"


def _save_drive_link(db: Session, user: User, doc: Document, file_meta: dict, source: str, note: str | None = None) -> DocumentFileLink:
    rev = _target_revision(doc)
    q = db.query(DocumentFileLink).filter_by(org_id=doc.org_id, document_id=doc.id, active=True)
    if rev:
        q = q.filter_by(revision_id=rev.id)
    else:
        q = q.filter(DocumentFileLink.revision_id == None)
    for old in q.all():
        old.active = False
    size = file_meta.get("size")
    try:
        size_int = int(size) if size not in (None, "") else None
    except Exception:
        size_int = None
    link = DocumentFileLink(
        org_id=doc.org_id,
        document_id=doc.id,
        revision_id=rev.id if rev else None,
        provider="google_drive",
        provider_file_id=file_meta["id"],
        file_name=file_meta.get("name") or doc.code,
        mime_type=file_meta.get("mimeType"),
        parent_id=(file_meta.get("parents") or [None])[0],
        web_view_link=file_meta.get("webViewLink"),
        md5_checksum=file_meta.get("md5Checksum"),
        size_bytes=size_int,
        source=source,
        linked_by_id=user.id,
        note=note,
        active=True,
    )
    db.add(link)
    return link


def _migration_docs(db: Session, user: User, batch_id: int | None = None) -> tuple[list[Document], DocumentImportBatch | None]:
    batch = None
    if batch_id:
        batch = _import_batch_for_user(db, batch_id, user)
        ids = [x.created_document_id for x in batch.items if x.created_document_id]
        docs = db.query(Document).filter(Document.org_id == user.org_id, Document.id.in_(ids or [-1])).order_by(Document.code).all()
    else:
        docs = db.query(Document).filter_by(org_id=user.org_id).order_by(Document.code).all()
    return docs, batch


def _pilot_four(docs: list[Document]) -> list[Document]:
    chosen: list[Document] = []
    def pick(pred):
        item = next((d for d in docs if d not in chosen and pred(d)), None)
        if item:
            chosen.append(item)
    pick(lambda d: d.code.upper() in {"MQ", "MQ001", "MQ 001"} or d.code.upper().startswith("MQ"))
    pick(lambda d: _compact_match_text(d.code) == "pq01")
    pick(lambda d: d.code.upper().startswith("FQ"))
    pick(lambda d: bool(d.external))
    return chosen


@app.get("/module/documents/migration", response_class=HTMLResponse)
def document_migration_home(
    request: Request,
    batch_id: int | None = None,
    pilot: int = 0,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    org = user.organization
    batches = db.query(DocumentImportBatch).filter_by(org_id=user.org_id).order_by(DocumentImportBatch.created_at.desc()).all()
    docs, batch = _migration_docs(db, user, batch_id)
    if pilot:
        docs = _pilot_four(docs)
    links = {
        d.id: _active_drive_link(db, d)
        for d in docs
    }
    linked = sum(1 for x in links.values() if x)
    drive_ready = bool(org.google_oauth_token and org.cloud_drive_id and _cloud_structure(org))
    drive_file_count = None
    drive_error = None
    if drive_ready:
        try:
            creds, service = google_service_for_org(org)
            drive_file_count = len(google_list_drive_files(service, org.cloud_drive_id))
            persist_google_credentials(org, creds)
            db.commit()
        except Exception as exc:
            drive_error = str(exc)
    return render("document_migration.html", ctx(
        request, db, batches=batches, selected_batch=batch, docs=docs, links=links,
        linked_count=linked, pending_count=max(0, len(docs)-linked),
        drive_ready=drive_ready, drive_file_count=drive_file_count, drive_error=drive_error,
        pilot=bool(pilot),
    ))


# =========================================================
# v0.9 · TRIAGEM EM LOTE (area de entrada isolada)
# =========================================================

def _stage_folder_id(org: Organization) -> str | None:
    structure = _cloud_structure(org)
    return (structure.get(f"99_SISTEMA/MIGRACAO/{STAGING_FOLDER}")
            or structure.get(f"99_SISTEMA/MIGRACAO/{LEGACY_STAGING_FOLDER}"))


def _stage_folder_name(org: Organization) -> str:
    """Nome efetivamente mapeado, inclusive se a ASSEAVI ja tiver pasta antiga."""
    structure = _cloud_structure(org)
    if structure.get(f"99_SISTEMA/MIGRACAO/{STAGING_FOLDER}"):
        return STAGING_FOLDER
    if structure.get(f"99_SISTEMA/MIGRACAO/{LEGACY_STAGING_FOLDER}"):
        return LEGACY_STAGING_FOLDER
    return STAGING_FOLDER


def _staging_inventory(org: Organization, service) -> list[dict]:
    stage_id = _stage_folder_id(org)
    if not stage_id:
        return []
    # A API lista o Drive de forma paginada. Somente a subarvore da entrada entra na triagem.
    return classify_files(google_list_drive_inventory(service, org.cloud_drive_id), stage_id)


def _staging_file(org: Organization, service, file_id: str) -> dict:
    if not _stage_folder_id(org):
        raise HTTPException(400, "Prepare primeiro a pasta de entrada")
    found = next((x for x in _staging_inventory(org, service) if x["id"] == file_id), None)
    if not found:
        raise HTTPException(404, "Arquivo fora da area de entrada deste cliente")
    return found


@app.get("/module/documents/migration/batch", response_class=HTMLResponse)
def migration_batch_home(
    request: Request, page: int = 1, q: str = "", state: str = "all",
    db: Session = Depends(get_db), user: User = Depends(require_user),
):
    document_management_only(db, user)
    org = user.organization
    structure = _cloud_structure(org)
    stage_id = _stage_folder_id(org)
    items: list[dict] = []
    error = None
    if stage_id and org.google_oauth_token and org.cloud_drive_id:
        try:
            creds, service = google_service_for_org(org)
            items = _staging_inventory(org, service)
            persist_google_credentials(org, creds)
            db.commit()
        except Exception as exc:
            error = str(exc)
    decisions = {r.source_file_id: r for r in db.query(StagedDriveReview).filter_by(org_id=org.id).all()}
    for f in items:
        f['review'] = decisions.get(f['id'])
    total = len(items)
    unreviewed = sum(not f['review'] for f in items)
    if q:
        text = q.casefold().strip()
        items = [x for x in items if text in x['relative_path'].casefold()]
    if state == 'pending':
        items = [x for x in items if not x['review']]
    elif state == 'linked':
        items = [x for x in items if x['review'] and x['review'].decision == 'linked']
    elif state == 'deferred':
        items = [x for x in items if x['review'] and x['review'].decision == 'deferred']
    page = max(1, page)
    per_page = 30
    pages = max(1, (len(items) + per_page - 1) // per_page)
    page = min(page, pages)
    shown = items[(page-1)*per_page:page*per_page]
    docs = db.query(Document).filter_by(org_id=org.id).all()
    for f in shown:
        ranked = sorted(((candidate_rank(f['name'], d)[0], d) for d in docs), key=lambda a: -a[0])
        f['suggestion'] = ranked[0][1] if ranked and ranked[0][0] >= 42 else None
        f['score'] = ranked[0][0] if ranked else 0
    return render('document_batch_migration.html', ctx(
        request, db, stage_id=stage_id, drive_ready=bool(org.google_oauth_token and org.cloud_drive_id),
        migration_parent=bool(structure.get('99_SISTEMA/MIGRACAO')),
        stage_name=_stage_folder_name(org), items=shown, total=total, unreviewed=unreviewed,
        page=page, pages=pages, q=q, state=state, error=error,
    ))


@app.post("/module/documents/migration/batch/prepare")
def migration_batch_prepare(
    request: Request, db: Session = Depends(get_db), user: User = Depends(require_user),
):
    document_management_only(db, user)
    org = user.organization
    structure = _cloud_structure(org)
    parent = structure.get('99_SISTEMA/MIGRACAO')
    if not (org.google_oauth_token and org.cloud_drive_id and parent):
        raise HTTPException(400, 'Configure o Drive compartilhado e sua estrutura antes de preparar a entrada')
    # Reaproveitar a pasta anterior evita duplicar o mesmo acervo na atualizacao.
    if _stage_folder_id(org):
        return RedirectResponse('/module/documents/migration/batch', status_code=303)
    try:
        creds, service = google_service_for_org(org)
        folder_id = google_ensure_folder(service, parent, STAGING_FOLDER, org.cloud_drive_id)
        structure[f'99_SISTEMA/MIGRACAO/{STAGING_FOLDER}'] = folder_id
        org.cloud_structure_json = json.dumps(structure)
        persist_google_credentials(org, creds)
        log(db, org.id, user.id, 'Area de entrada preparada no Drive', 'organization', org.id, STAGING_FOLDER)
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(502, f'Falha ao preparar entrada: {exc}')
    return RedirectResponse('/module/documents/migration/batch', status_code=303)


@app.get('/module/documents/migration/batch/file/{file_id}', response_class=HTMLResponse)
def migration_batch_review(
    file_id: str, request: Request, db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    org = user.organization
    try:
        creds, service = google_service_for_org(org)
        file = _staging_file(org, service, file_id)
        persist_google_credentials(org, creds)
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(502, f'Falha ao consultar a entrada: {exc}')
    docs = db.query(Document).filter_by(org_id=user.org_id).order_by(Document.code).all()
    matches = sorted(((candidate_rank(file['name'], d)[0], d) for d in docs), key=lambda x: -x[0])
    suggested = matches[0][1] if matches and matches[0][0] >= 42 else None
    review = db.query(StagedDriveReview).filter_by(org_id=org.id, source_file_id=file_id).first()
    return render('document_batch_review.html', ctx(
        request, db, file=file, docs=docs, suggested=suggested, matches=matches[:5],
        review=review, stage_name=_stage_folder_name(org),
    ))


@app.post('/module/documents/migration/batch/file/{file_id}/defer')
def migration_batch_defer(
    file_id: str, request: Request, db: Session = Depends(get_db),
    reason: str = Form('verify'),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    reasons = {
        'verify': 'Precisa de conferência',
        'obsolete': 'Possível revisão histórica / obsoleta',
        'record': 'Possível registro preenchido',
        'duplicate': 'Possível duplicata',
    }
    if reason not in reasons:
        raise HTTPException(400, 'Classificação de triagem inválida')
    org = user.organization
    try:
        creds, service = google_service_for_org(org)
        source = _staging_file(org, service, file_id)
        persist_google_credentials(org, creds)
        row = db.query(StagedDriveReview).filter_by(org_id=org.id, source_file_id=file_id).first()
        if row and row.decision == 'linked':
            raise HTTPException(409, 'Arquivo ja foi incorporado; nao e possivel adiar retrospectivamente')
        if not row:
            row = StagedDriveReview(org_id=org.id, source_file_id=file_id, source_file_name=source['name'],
                                    reviewed_by_id=user.id, decision='deferred',note=reasons[reason])
            db.add(row)
        else:
            row.reviewed_by_id = user.id
            row.reviewed_at = datetime.utcnow()
            row.note = reasons[reason]
        log(db, org.id, user.id, 'Arquivo de implantacao classificado sem publicacao', 'document', None,
            f'{source["name"]}: {reasons[reason]}')
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(502, f'Falha ao registrar triagem: {exc}')
    return RedirectResponse('/module/documents/migration/batch', status_code=303)


@app.post('/module/documents/migration/batch/file/{file_id}/incorporate')
def migration_batch_incorporate(
    file_id: str, request: Request,
    doc_id: int = Form(...),
    confirm_version: str = Form(''), replace_existing: str = Form(''),
    db: Session = Depends(get_db), user: User = Depends(require_user),
):
    document_management_only(db, user)
    if confirm_version != 'yes':
        raise HTTPException(400, 'Confira o codigo, a revisao e a aprovacao e marque a confirmacao antes de incorporar')
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404, 'Documento nao pertence a esta empresa')
    org = user.organization
    structure = _cloud_structure(org)
    target_key = _target_folder_key(doc)
    target_id = structure.get(target_key) or structure.get(target_key.split('/')[0])
    if not target_id:
        raise HTTPException(400, 'Pasta oficial nao esta mapeada; execute Criar/Verificar estrutura no Workspace')
    rev = db.get(DocumentRevision, doc.current_revision_id) if doc.current_revision_id else None
    if not doc.external and (not rev or rev.status != 'published'):
        raise HTTPException(409, 'Documento interno sem revisao oficialmente vigente. Conclua cadastro/aprovacao antes de incorporar')
    previous = db.query(StagedDriveReview).filter_by(org_id=org.id, source_file_id=file_id).first()
    if previous and previous.decision == 'linked':
        raise HTTPException(409, 'Este arquivo ja foi incorporado. Consulte o historico da triagem')
    existing_link = _active_drive_link(db, doc)
    if existing_link and replace_existing != 'yes':
        raise HTTPException(409, 'Ja existe arquivo oficial neste documento. Confirme expressamente a substituicao do vinculo')
    try:
        creds, service = google_service_for_org(org)
        source = _staging_file(org, service, file_id)
        expected = rev.revision if rev else (doc.external.edition if doc.external else None)
        compatibility = edition_matches(source['name'], expected)
        if compatibility == 'mismatch':
            raise HTTPException(409, 'O nome do arquivo informa revisao diferente da vigente. Nao e permitido incorporá-lo como vigente; revise o cadastro')
        if source.get('mimeType') == 'application/vnd.google-apps.shortcut':
            raise HTTPException(400, 'Atalho de Drive nao pode ser incorporado como arquivo oficial')
        # Copia ao destino: o original e subpastas de entrada ficam intocados.
        copied = google_copy_drive_file(service, file_id, target_id, source['name'])
        if not copied.get('id') or copied.get('id') == file_id:
            raise RuntimeError('Google nao retornou um novo ID de copia')
        _save_drive_link(db, user, doc, copied, 'staging_copy',
                         f'Incorporado da area de entrada; arquivo origem={file_id}; revisao conferida pelo Master')
        if previous:
            previous.decision = 'linked'
            previous.document_id = doc.id
            previous.destination_file_id = copied['id']
            previous.reviewed_by_id = user.id
            previous.reviewed_at = datetime.utcnow()
            previous.source_file_name = source['name']
            row = previous
        else:
            row = StagedDriveReview(org_id=org.id, source_file_id=file_id, source_file_name=source['name'],
                decision='linked', document_id=doc.id, destination_file_id=copied['id'], reviewed_by_id=user.id)
            db.add(row)
        persist_google_credentials(org, creds)
        log(db, org.id, user.id, 'Arquivo da entrada conferido e copiado ao repositório oficial',
            'document', doc.id, f'{doc.code} / {source["name"]}; origem {file_id}; copia {copied["id"]}')
        db.commit()
    except HTTPException:
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(502, f'Nao foi possivel incorporar arquivo. Nenhum original foi apagado: {exc}')
    return RedirectResponse(f'/module/documents/migration/batch/file/{file_id}', status_code=303)


@app.get("/module/documents/migration/document/{doc_id}", response_class=HTMLResponse)
def document_migration_detail(
    doc_id: int,
    request: Request,
    batch_id: int | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    org = user.organization
    if not org.google_oauth_token or not org.cloud_drive_id:
        raise HTTPException(400, "Google Workspace ainda não está conectado para este cliente")
    structure = _cloud_structure(org)
    target_key = _target_folder_key(doc)
    target_parent = structure.get(target_key) or structure.get(target_key.split("/")[0])
    try:
        creds, service = google_service_for_org(org)
        files = google_list_drive_files(service, org.cloud_drive_id)
        persist_google_credentials(org, creds)
        db.commit()
    except Exception as exc:
        raise HTTPException(400, f"Não foi possível consultar o Drive da organização: {exc}")
    candidates = []
    for f in files:
        score, reasons = _candidate_score(doc, f, target_parent)
        label, css = _confidence_label(score)
        candidates.append({"file": f, "score": score, "reasons": reasons, "label": label, "css": css})
    candidates.sort(key=lambda x: (-x["score"], (x["file"].get("name") or "").lower()))
    candidates = candidates[:12]
    link = _active_drive_link(db, doc)
    rev = _target_revision(doc)
    return render("document_migration_detail.html", ctx(
        request, db, doc=doc, revision=rev, link=link, candidates=candidates,
        target_key=target_key, target_parent=target_parent, batch_id=batch_id,
        drive_total=len(files),
    ))


@app.post("/module/documents/migration/document/{doc_id}/link")
def document_migration_link(
    doc_id: int,
    request: Request,
    file_id: str = Form(...),
    batch_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    org = user.organization
    try:
        creds, service = google_service_for_org(org)
        # Segurança: só aceita arquivo efetivamente pertencente ao Drive selecionado.
        all_files = google_list_drive_files(service, org.cloud_drive_id)
        file_meta = next((f for f in all_files if f.get("id") == file_id), None)
        if not file_meta:
            raise RuntimeError("Arquivo não encontrado no Drive compartilhado selecionado")
        score, reasons = _candidate_score(doc, file_meta, _cloud_structure(org).get(_target_folder_key(doc)))
        _save_drive_link(db, user, doc, file_meta, "existing", f"Vinculação assistida; similaridade {score}%. {'; '.join(reasons)}")
        persist_google_credentials(org, creds)
        log(db, user.org_id, user.id, "Arquivo oficial vinculado ao Google Drive", "document", doc.id, f"{doc.code} → {file_meta.get('name')} ({score}%)")
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(400, f"Não foi possível vincular o arquivo: {exc}")
    suffix = f"?batch_id={batch_id}" if batch_id else ""
    return RedirectResponse(f"/module/documents/migration/document/{doc.id}{suffix}", status_code=303)


@app.post("/module/documents/migration/document/{doc_id}/upload")
def document_migration_upload(
    doc_id: int,
    request: Request,
    file: UploadFile = File(...),
    batch_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    if not file.filename:
        raise HTTPException(400, "Selecione um arquivo")
    if Path(file.filename).suffix.lower() not in _REVISION_ALLOWED_EXT:
        raise HTTPException(400, "Extensao de arquivo nao permitida")
    file.file.seek(0, 2)
    size = file.file.tell()
    file.file.seek(0)
    if not (0 < size <= 40 * 1024 * 1024):
        raise HTTPException(413, "Arquivo vazio ou maior que 40 MB")
    org = user.organization
    structure = _cloud_structure(org)
    target_key = _target_folder_key(doc)
    parent_id = structure.get(target_key) or structure.get(target_key.split("/")[0])
    if not parent_id:
        raise HTTPException(400, f"Pasta de destino não mapeada: {target_key}. Execute Criar/Verificar estrutura na configuração do Google Workspace.")
    try:
        creds, service = google_service_for_org(org)
        mime = file.content_type or mimetypes.guess_type(file.filename)[0] or "application/octet-stream"
        file_meta = google_upload_drive_file(service, org.cloud_drive_id, parent_id, file.filename, file.file, mime)
        _save_drive_link(db, user, doc, file_meta, "upload", f"Arquivo enviado pelo Assistente de Migração para {target_key}")
        persist_google_credentials(org, creds)
        log(db, user.org_id, user.id, "Arquivo enviado e vinculado ao Google Drive", "document", doc.id, f"{doc.code} → {file_meta.get('name')}; pasta {target_key}")
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(400, f"Não foi possível enviar o arquivo: {exc}")
    suffix = f"?batch_id={batch_id}" if batch_id else ""
    return RedirectResponse(f"/module/documents/migration/document/{doc.id}{suffix}", status_code=303)


@app.post("/module/documents/migration/document/{doc_id}/unlink")
def document_migration_unlink(
    doc_id: int,
    request: Request,
    batch_id: int | None = Form(None),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    link = _active_drive_link(db, doc)
    if link:
        link.active = False
        log(db, user.org_id, user.id, "Vínculo com arquivo oficial removido", "document", doc.id, f"{doc.code} → {link.file_name}")
        db.commit()
    suffix = f"?batch_id={batch_id}" if batch_id else ""
    return RedirectResponse(f"/module/documents/migration/document/{doc.id}{suffix}", status_code=303)


# v1.0: acesso pela aplicação, distinguindo consulta PDF de download de modelo.
_TEMPLATE_SUFFIXES = {'.dotx', '.dotm', '.xltx', '.xltm', '.docx', '.xlsx', '.xlsm', '.odt', '.ods'}
_RESTRICTED_HEADERS = {
    'Cache-Control': 'private, no-store, max-age=0',
    'Pragma': 'no-cache',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
    'X-Frame-Options': 'SAMEORIGIN',
}


def _official_source(db: Session, user: User, doc_id: int):
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id or not user_can_access_document(db, user, doc):
        raise HTTPException(404)
    rev = db.get(DocumentRevision, doc.current_revision_id) if doc.current_revision_id else None
    if doc.status != 'active' or (rev is not None and rev.status != 'published'):
        raise HTTPException(404, 'Não existe versão vigente para consulta.')
    link = _active_drive_link(db, doc)
    if not link and not (rev and rev.file_path and Path(rev.file_path).is_file()):
        raise HTTPException(404, 'Arquivo oficial não disponível.')
    name = (link.file_name if link else Path(rev.file_path).name)
    mime = (link.mime_type if link else mimetypes.guess_type(name)[0]) or ''
    # Documentos Google Docs são exportados para PDF pela integração atual.
    is_pdf = name.lower().endswith('.pdf') or mime == 'application/pdf' or mime.startswith('application/vnd.google-apps.')
    is_model = (doc.doc_type.casefold() in ('formulário', 'formulario', 'planilha')
                or doc.code.upper().startswith(('FQ', 'FOP')))
    return doc, rev, link, name, mime, is_pdf, is_model


def _document_action(doc: Document, rev, link, user: User) -> str:
    name = link.file_name if link else (Path(rev.file_path).name if rev and rev.file_path else '')
    mime = (link.mime_type or '') if link else ''
    if not name:
        return 'none'
    if name.lower().endswith('.pdf') or mime == 'application/pdf' or mime.startswith('application/vnd.google-apps.'):
        return 'view'
    is_model = doc.doc_type.casefold() in ('formulário', 'formulario', 'planilha') or doc.code.upper().startswith(('FQ','FOP'))
    if is_model and Path(name).suffix.lower() in _TEMPLATE_SUFFIXES:
        return 'model'
    if user.role in ('master','manager'):
        return 'manager'
    return 'none'


def _official_bytes(db: Session, user: User, doc: Document, rev, link, *,
                    pdf_cache: bool = False, timing: dict | None = None) -> bytes:
    """Consulta bytes oficiais. A autorizacao acontece antes desta funcao.

    Cronometria sem dados pessoais e somente na consulta do visualizador.
    """
    if not link:
        started = perf_counter()
        data = Path(rev.file_path).read_bytes()
        if timing is not None:
            timing['local_read_ms'] = round((perf_counter() - started) * 1000)
            timing['cache'] = 'local'
        if len(data) > 40 * 1024 * 1024:
            raise HTTPException(413, 'Arquivo acima de 40 MB.')
        return data

    def load():
        try:
            started = perf_counter()
            creds, service = google_service_for_org(user.organization, timing=timing)
            if timing is not None:
                timing['auth_ms'] = round((perf_counter() - started) * 1000)
            started = perf_counter()
            content, _ = google_download_drive_file(service, link.provider_file_id, link.mime_type)
            if timing is not None:
                timing['drive_ms'] = round((perf_counter() - started) * 1000)
            started = perf_counter()
            persist_google_credentials(user.organization, creds)
            db.commit()
            if timing is not None:
                timing['persist_ms'] = round((perf_counter() - started) * 1000)
            return content
        except Exception as exc:
            db.rollback()
            raise HTTPException(502, 'Não foi possível consultar o repositório oficial. Tente novamente.') from exc

    if pdf_cache:
        # Identidade do cache: laboratorio + documento + revisao + arquivo Drive + MD5.
        # Controle de acesso e conferencia da revisao vigente ocorrem em _official_source
        # para CADA requisicao, inclusive quando a copia esta na memoria.
        key = (doc.org_id, doc.id, (rev.id if rev else None), link.provider_file_id,
               link.md5_checksum or '')
        def load_with_marker():
            if timing is not None:
                timing['cache'] = 'miss'
            return load()
        if timing is not None:
            timing['cache'] = 'hit'
        try:
            return get_cached_pdf(key, load_with_marker)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    return load()


def _log_document_performance(org_id: int, doc_id: int, times: dict) -> None:
    """Log tecnico local com rotacao; nenhuma informacao pessoal ou conteudo.

    Erro ao gravar metricas NUNCA pode impedir a consulta a um documento.
    """
    try:
        from logging import getLogger, Formatter, INFO
        from logging.handlers import RotatingFileHandler
        perf_log = getLogger('danken.document_performance')
        if not perf_log.handlers:
            dest = BASE_DIR.parent.parent / 'Logs'
            dest.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(str(dest / 'document-performance.log'),
                                          maxBytes=1024 * 1024, backupCount=2, encoding='utf-8')
            handler.setFormatter(Formatter('%(asctime)s %(message)s'))
            perf_log.addHandler(handler)
            perf_log.setLevel(INFO)
            perf_log.propagate = False
        allowed = ('cache', 'total_ms', 'auth_ms', 'oauth_import_ms', 'oauth_refresh_ms', 'oauth_refreshed', 'drive_ms', 'persist_ms',
                   'local_read_ms', 'bytes_ms', 'pages_ms', 'audit_ms')
        fields = ' '.join(f'{k}={times[k]}' for k in allowed if k in times)
        perf_log.info('org_id=%s doc_id=%s %s', org_id, doc_id, fields)
    except Exception:
        pass


@app.get('/documents/{doc_id}/official-file')
def document_official_file(doc_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    doc, rev, link, name, mime, is_pdf, is_model = _official_source(db, user, doc_id)
    if is_pdf:
        return RedirectResponse(f'/documents/{doc.id}/view', status_code=303, headers=_RESTRICTED_HEADERS)
    if not is_model and not user_has_module(db, user, 'documents', manage=True):
        raise HTTPException(403, 'Arquivo editável não disponível para consulta comum. Solicite PDF ao GQ.')
    if not is_model and user.role not in ('master', 'manager'):
        raise HTTPException(403, 'Arquivo restrito à gestão.')
    if is_model and Path(name).suffix.lower() not in _TEMPLATE_SUFFIXES and user.role not in ('master','manager'):
        raise HTTPException(403, 'Formato não autorizado como modelo de formulário.')
    data = _official_bytes(db, user, doc, rev, link)
    media = mime if mime and not mime.startswith('application/vnd.google-apps.') else 'application/octet-stream'
    headers = dict(_RESTRICTED_HEADERS)
    headers['Content-Disposition'] = f'attachment; filename="{safe_download_name(name)}"'
    log(db, user.org_id, user.id, 'Modelo oficial baixado' if is_model else 'Arquivo oficial baixado pela gestão',
        'document', doc.id, f'{doc.code} | {name}')
    db.commit()
    return StreamingResponse(io.BytesIO(data), media_type=media, headers=headers)


@app.get('/documents/{doc_id}/view', response_class=HTMLResponse)
def document_pdf_view(doc_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    t0 = perf_counter()
    doc, rev, link, name, mime, is_pdf, is_model = _official_source(db, user, doc_id)
    if not is_pdf:
        return RedirectResponse(f'/documents/{doc_id}/official-file', status_code=303)
    metrics: dict = {}
    t1 = perf_counter()
    data = _official_bytes(db, user, doc, rev, link, pdf_cache=bool(link), timing=metrics)
    metrics['bytes_ms'] = round((perf_counter() - t1) * 1000)
    t1 = perf_counter()
    try:
        count = pdf_page_count(data)
    except Exception as exc:
        raise HTTPException(422, f'PDF não pode ser exibido: {str(exc)[:160]}') from exc
    metrics['pages_ms'] = round((perf_counter() - t1) * 1000)
    t1 = perf_counter()
    log(db, user.org_id, user.id, 'Consulta online do documento vigente', 'document', doc.id,
        f'{doc.code} Rev.{rev.revision if rev else (doc.external.edition if doc.external else "—")} | {count} páginas')
    db.commit()
    metrics['audit_ms'] = round((perf_counter() - t1) * 1000)
    metrics['total_ms'] = round((perf_counter() - t0) * 1000)
    _log_document_performance(user.org_id, doc.id, metrics)
    return render('pdf_viewer.html', ctx(request, db, doc=doc, current_rev=rev, page_count=count,
             display_revision=(rev.revision if rev else (doc.external.edition if doc.external else 'Vigente'))))


@app.get('/documents/{doc_id}/view/page/{page_number}')
def document_pdf_page(doc_id: int, page_number: int, request: Request, q: str = '',
                      db: Session = Depends(get_db), user: User = Depends(require_user)):
    doc, rev, link, name, mime, is_pdf, _ = _official_source(db, user, doc_id)
    if not is_pdf: raise HTTPException(404)
    data = _official_bytes(db, user, doc, rev, link, pdf_cache=True) if link else _official_bytes(db, user, doc, rev, link)
    try:
        img = render_page(data, page_number, user.name, datetime.now().strftime('%d/%m/%Y %H:%M'), q[:80])
    except IndexError: raise HTTPException(404, 'Página não encontrada.')
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc
    return Response(img, media_type='image/png', headers=_RESTRICTED_HEADERS)


@app.get('/documents/{doc_id}/view/search')
def document_pdf_search(doc_id: int, request: Request, q: str = '',
                        db: Session = Depends(get_db), user: User = Depends(require_user)):
    doc, rev, link, name, mime, is_pdf, _ = _official_source(db, user, doc_id)
    if not is_pdf: raise HTTPException(404)
    if len(q) > 80: raise HTTPException(400, 'Busca longa demais.')
    data = _official_bytes(db, user, doc, rev, link, pdf_cache=True) if link else _official_bytes(db, user, doc, rev, link)
    return JSONResponse({'pages': search_pages(data, q)}, headers=_RESTRICTED_HEADERS)


@app.get('/copies/{copy_id}/print')
def download_controlled_print(copy_id: int, request: Request, db: Session = Depends(get_db),
                              user: User = Depends(require_user)):
    document_management_only(db, user)
    copy = db.get(ControlledCopy, copy_id)
    if not copy or copy.org_id != user.org_id: raise HTTPException(404)
    if copy.status != 'open': raise HTTPException(409, 'Cópia controlada já recolhida.')
    doc = copy.revision.document
    if doc.current_revision_id != copy.revision_id or doc.status != 'active':
        raise HTTPException(409, 'A revisão desta cópia não está mais vigente.')
    source = _official_source(db, user, doc.id)
    if not source[5]: raise HTTPException(409, 'Impressão controlada disponível somente para PDF.')
    data = _official_bytes(db, user, doc, source[1], source[2], pdf_cache=True) if source[2] else _official_bytes(db, user, doc, source[1], source[2])
    try: output = controlled_print_pdf(data, copy.copy_number, doc.code, copy.revision.revision, copy.recipient, copy.location or '')
    except ValueError as exc: raise HTTPException(422, str(exc)) from exc
    log(db, user.org_id, user.id, 'Arquivo para cópia física controlada gerado', 'controlled_copy', copy.id,
        f'{doc.code} Rev.{copy.revision.revision} | cópia {copy.copy_number}')
    db.commit()
    headers = dict(_RESTRICTED_HEADERS)
    headers['Content-Disposition'] = f'attachment; filename="{safe_download_name(doc.code)}_COPIA_{safe_download_name(copy.copy_number)}.pdf"'
    return Response(output, media_type='application/pdf', headers=headers)


def safe_download_name(name: str) -> str:
    # Cabeçalho HTTP compatível com browsers/Windows e sem caracteres de controle.
    raw = unicodedata.normalize("NFKD", name or "documento")
    raw = "".join(ch for ch in raw if not unicodedata.combining(ch))
    clean = re.sub(r"[^A-Za-z0-9._ ()-]+", "_", raw)
    return clean[:220] or "documento"


def _current_document_pending_acks(db: Session, org_id: int):
    """Pendencias operacionais: pessoas ativas e revisao atualmente publicada.

    Registros legados ou de revisoes obsoletas continuam no banco e na
    trilha documental, mas nao voltam a ser tarefas a executar.
    """
    return (db.query(Acknowledgement)
            .join(User, Acknowledgement.user_id == User.id)
            .join(DocumentRevision, Acknowledgement.revision_id == DocumentRevision.id)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(User.org_id == org_id, User.active.is_(True),
                    User.deleted_at.is_(None), Acknowledgement.status == "pending",
                    Document.org_id == org_id, Document.status == "active",
                    Document.current_revision_id == DocumentRevision.id,
                    DocumentRevision.status == "published",
                    DocumentRevision.requires_ack.is_(True)))


def _current_document_pending_trainings(db: Session, org_id: int):
    """Treinamentos aplicaveis a revisoes publicadas e pessoas ativas."""
    return (db.query(TrainingRequirement)
            .join(User, TrainingRequirement.user_id == User.id)
            .join(DocumentRevision, TrainingRequirement.revision_id == DocumentRevision.id)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(User.org_id == org_id, User.active.is_(True),
                    User.deleted_at.is_(None), TrainingRequirement.status == "pending",
                    Document.org_id == org_id, Document.status == "active",
                    Document.current_revision_id == DocumentRevision.id,
                    DocumentRevision.status == "published",
                    DocumentRevision.requires_training.is_(True)))


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """Central de trabalho por usuario e laboratorio.

    Diferencia acoes atribuídas à pessoa de acompanhamento da equipe e avisos
    informativos. Nunca usa contagens globais de outros laboratorios ou modulos
    aos quais o usuario nao tem acesso. Nenhuma acao ocorre sem abrir a rota
    original, que conserva suas validacoes de permissao e auditoria.
    """
    modules = visible_modules(db, user)
    my_tasks, team_tasks, notices = [], [], []
    today = date.today()
    due = today + timedelta(days=30)
    can_docs = user_has_module(db, user, "documents")
    manage_docs = user.role in ("master", "manager") and user_has_module(db, user, "documents", manage=True)
    manage_records = user.role in ("master", "manager") and user_has_module(db, user, "records", manage=True)

    def task(target, title, detail, href, module, count=1, urgent=False):
        target.append({"title": title, "detail": detail, "href": href,
                       "module": module, "count": count, "urgent": urgent})

    if can_docs:
        # Apenas ciencias da propria pessoa e ainda validas para revisoes
        # publicadas e vigentes; acoes de terceiros nunca sao pessoais.
        pending_acks = (db.query(Acknowledgement)
            .join(DocumentRevision, Acknowledgement.revision_id == DocumentRevision.id)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(Acknowledgement.user_id == user.id,
                    Acknowledgement.status == "pending",
                    Document.org_id == user.org_id,
                    Document.status == "active",
                    Document.current_revision_id == DocumentRevision.id,
                    DocumentRevision.status == "published",
                    DocumentRevision.requires_ack.is_(True))
            .order_by(Acknowledgement.assigned_at).all())
        valid_acks = [ack for ack in pending_acks if user_can_access_document(db, user, ack.revision.document)]
        actionable_acks = [ack for ack in valid_acks
                           if (_active_drive_link(db, ack.revision.document) or
                               (ack.revision.file_path and Path(ack.revision.file_path).is_file()))]
        if len(actionable_acks) < len(valid_acks):
            task(notices, "Ciência aguardando disponibilização do arquivo",
                 f"{len(valid_acks) - len(actionable_acks)} documento(s) ainda sem arquivo vigente acessível; a gestão deverá regularizar.",
                 "/my-documents?filter=ack", "Documentos", count=len(valid_acks)-len(actionable_acks))
        for ack in actionable_acks[:5]:
            d = ack.revision.document
            task(my_tasks, f"Confirmar ciência: {d.code}",
                 f"{d.title} · Revisão {ack.revision.revision}",
                 f"/my-documents?filter=ack#document-{d.id}", "Documentos", urgent=True)
        if len(actionable_acks) > 5:
            task(my_tasks, f"Mais {len(actionable_acks) - 5} ciência(s) pendente(s)",
                 "Abra a lista para concluir as demais confirmações",
                 "/my-documents?filter=ack", "Documentos", count=len(actionable_acks)-5, urgent=True)

        pending_training = _current_document_pending_trainings(db, user.org_id) \
            .filter(TrainingRequirement.user_id == user.id).all()
        pending_training = [t for t in pending_training
                            if user_can_access_document(db, user, t.revision.document)]
        if pending_training:
            task(notices, "Treinamento aguardando realização/registro",
                 f"{len(pending_training)} treinamento(s) que a gestão acompanha e registra. Não confirme por conta própria.",
                 "/my-documents?filter=training", "Documentos", count=len(pending_training))

    if manage_docs:
        personal_approvals = (db.query(DocumentRevision)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(Document.org_id == user.org_id, Document.status == "active",
                    DocumentRevision.status == "pending",
                    DocumentRevision.assigned_approver_id == user.id)
            .order_by(DocumentRevision.created_at).all())
        for rev in personal_approvals[:5]:
            task(my_tasks, f"Aprovar revisão: {rev.document.code}",
                 f"{rev.document.title} · Revisão {rev.revision}",
                 f"/documents/{rev.document_id}#document-actions", "Documentos", urgent=True)
        if len(personal_approvals)>5:
            task(my_tasks, f"Mais {len(personal_approvals)-5} aprovação(ões)",
                 "Consulte a lista de revisões em aprovação",
                 "/documents/revisions?tab=mine", "Documentos", count=len(personal_approvals)-5)

        drafts = (db.query(DocumentRevision)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(Document.org_id == user.org_id, Document.status == "active",
                    DocumentRevision.status == "draft",
                    DocumentRevision.created_by_id == user.id)
            .order_by(DocumentRevision.created_at).limit(4).all())
        for rev in drafts:
            task(my_tasks, f"Continuar elaboração: {rev.document.code}",
                 f"{rev.document.title} · Revisão {rev.revision}",
                 f"/documents/{rev.document_id}", "Documentos")

        reviews = (db.query(Document)
            .filter(Document.org_id == user.org_id, Document.analysis_due <= due)
            .order_by(Document.analysis_due).all())
        if reviews:
            task(team_tasks, "Analisar adequação e atualidade dos documentos",
                 f"{len(reviews)} documento(s) com análise prevista até {due.strftime('%d/%m/%Y')}",
                 "/documents?workflow=review", "Documentos", count=len(reviews),
                 urgent=any(d.analysis_due <= today for d in reviews))

        team_acks = (db.query(Acknowledgement)
            .join(User, Acknowledgement.user_id == User.id)
            .join(DocumentRevision, Acknowledgement.revision_id == DocumentRevision.id)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(User.org_id == user.org_id, User.active.is_(True),
                    User.deleted_at.is_(None), Acknowledgement.user_id != user.id,
                    Acknowledgement.status == "pending", Document.org_id == user.org_id,
                    Document.status == "active", Document.current_revision_id == DocumentRevision.id,
                    DocumentRevision.status == "published", DocumentRevision.requires_ack.is_(True)).count())
        if team_acks:
            task(team_tasks, "Acompanhar ciências da equipe",
                 f"{team_acks} confirmação(ões) ainda pendente(s) de outros colaboradores",
                 "/pending", "Documentos", count=team_acks)

        team_trainings = (db.query(TrainingRequirement)
            .join(User, TrainingRequirement.user_id == User.id)
            .join(DocumentRevision, TrainingRequirement.revision_id == DocumentRevision.id)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(User.org_id == user.org_id, User.active.is_(True),
                    User.deleted_at.is_(None), TrainingRequirement.status == "pending",
                    Document.org_id == user.org_id, Document.status == "active",
                    Document.current_revision_id == DocumentRevision.id,
                    DocumentRevision.status == "published", DocumentRevision.requires_training.is_(True)).count())
        if team_trainings:
            task(team_tasks, "Registrar treinamentos da equipe",
                 f"{team_trainings} registro(s) de treinamento aguardando conclusão",
                 "/trainings" if user_has_module(db,user,"personnel",manage=True) else "/pending",
                 "Documentos", count=team_trainings)

    # 8.3: alerta automatico e nao destrutivo; permanece ate registrar recolhimento.
    # Inclui revisoes superadas e documentos cancelados, sem criar tarefas duplicadas.
    if manage_docs:
        obsolete_physical_copies = (db.query(ControlledCopy.id)
            .join(DocumentRevision, ControlledCopy.revision_id == DocumentRevision.id)
            .join(Document, DocumentRevision.document_id == Document.id)
            .filter(ControlledCopy.org_id == user.org_id,
                    Document.org_id == user.org_id,
                    ControlledCopy.status == "open",
                    or_(Document.status != "active",
                        Document.current_revision_id.is_(None),
                        Document.current_revision_id != ControlledCopy.revision_id)).count())
        if obsolete_physical_copies:
            task(my_tasks if user.role == "master" else team_tasks,
                 "Recolher copias fisicas obsoletas",
                 f"{obsolete_physical_copies} copia(s) de revisoes superadas ou documentos cancelados ainda em circulacao",
                 "/module/documents/copies?view=pendentes", "Documentos",
                 count=obsolete_physical_copies, urgent=True)

    record_alerts = None
    if manage_records:
        record_alerts = retention_overview(db, user.org_id)
        if record_alerts['needs_review']:
            task(team_tasks, "Revisar prazos de registros",
                 f"{record_alerts['needs_review']} registro(s) com prazo de guarda atingido — sem descarte automático",
                 "/records?view=pendencias&retention_filter=needs_review", "Registros",
                 count=record_alerts['needs_review'], urgent=True)
        if record_alerts['awaiting_decision']:
            task(team_tasks, "Decidir análises de destinação",
                 f"{record_alerts['awaiting_decision']} solicitação(ões) aguardando decisão da gestão",
                 "/records?view=pendencias&retention_filter=awaiting_decision", "Registros",
                 count=record_alerts['awaiting_decision'], urgent=True)
        if record_alerts['upcoming']:
            task(notices, "Prazos de registros próximos",
                 f"{record_alerts['upcoming']} registro(s) chegam ao prazo em até 30 dias",
                 "/records?view=consultar&retention_filter=upcoming", "Registros",
                 count=record_alerts['upcoming'])

    # F3.2: atividades pendentes, com designacao por pessoa e sem autorizacao automatica.
    if user_has_module(db, user, "personnel"):
        from .personnel_workflow import personnel_dashboard_tasks
        personnel_dashboard_tasks(db, user, user_has_module, my_tasks, team_tasks)
        from .personnel_authorizations import personnel_authorization_dashboard_tasks
        personnel_authorization_dashboard_tasks(db, user, user_has_module, my_tasks, team_tasks)
        from .personnel_monitoring import dashboard_tasks as monitoring_dashboard_tasks
        monitoring_dashboard_tasks(db,user,user_has_module,my_tasks,team_tasks)
        from .competency_cycle import dashboard_cycle
        dashboard_cycle(db,user,user_has_module,my_tasks,team_tasks)

    from .corrective_module import dashboard_tasks as corrective_tasks
    corrective_tasks(db,user,task,my_tasks,team_tasks)
    from .risk_module import dashboard_tasks as risk_tasks
    risk_tasks(db,user,task,my_tasks,team_tasks)
    from .supplier_module import dashboard_tasks as supply_tasks
    supply_tasks(db,user,task,team_tasks,notices,user_has_module)

    # Apenas apresentacao: destacar ate duas acoes, preferindo urgentes
    # de modulos distintos. Todas as outras permanecem disponiveis na tela.
    ordered_pairs = sorted(enumerate(my_tasks),
                           key=lambda pair: not pair[1].get('urgent', False))
    featured_indices = []
    featured_modules = set()
    for task_index, entry in ordered_pairs:
        label = entry.get('module', '')
        if label not in featured_modules:
            featured_indices.append(task_index)
            featured_modules.add(label)
            if len(featured_indices) == 2:
                break
    if len(featured_indices) < 2:
        for task_index, entry in ordered_pairs:
            if task_index not in featured_indices:
                featured_indices.append(task_index)
                if len(featured_indices) == 2:
                    break
    featured_tasks = [my_tasks[i] for i in featured_indices]
    remaining_tasks = [entry for i, entry in ordered_pairs
                       if i not in featured_indices]

    summary = {"modules": len(modules),
               "my_tasks": sum(x['count'] for x in my_tasks),
               "team_tasks": sum(x['count'] for x in team_tasks),
               "notices": sum(x['count'] for x in notices)}
    # Preservar chaves legadas caso outros layouts consultem esse contexto.
    summary['pending'] = summary['my_tasks'] + summary['team_tasks']
    summary['attention'] = summary['notices']
    from .workspace_dashboard import workspace_metrics
    workspace = workspace_metrics(db, user, modules, my_tasks, team_tasks, notices, today)
    return render("workspace_09876.html", ctx(request, db, summary=summary, workspace=workspace,
                  modules=modules, my_tasks=my_tasks, featured_tasks=featured_tasks,
                  remaining_tasks=remaining_tasks, team_tasks=team_tasks,
                  notices=notices, record_alerts=record_alerts))


@app.get("/module/documents", response_class=HTMLResponse)
def document_module_dashboard(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not user_has_module(db,user,"documents"):
        raise HTTPException(403)
    org_id = user.org_id
    due_date = date.today() + timedelta(days=30)

    # O painel é intencionalmente diferente por perfil. Usuários comuns nunca
    # recebem eventos administrativos ou indicadores globais do SGQ.
    if user.role == "user":
        docs = db.query(Document).filter_by(org_id=org_id, status="active").order_by(Document.code).all()
        docs = [d for d in docs if user_can_access_document(db, user, d)]
        pending_acks = [a for a in _current_document_pending_acks(db, org_id)
                        .filter(Acknowledgement.user_id == user.id)
                        .order_by(Acknowledgement.assigned_at).all()
                        if user_can_access_document(db, user, a.revision.document)]
        pending_trainings = [t for t in _current_document_pending_trainings(db, org_id)
                             .filter(TrainingRequirement.user_id == user.id)
                             .order_by(TrainingRequirement.assigned_at).all()
                             if user_can_access_document(db, user, t.revision.document)]
        recent_docs = []
        for d in docs:
            rev = db.get(DocumentRevision, d.current_revision_id) if d.current_revision_id else None
            if rev:
                recent_docs.append((d, rev))
        recent_docs.sort(key=lambda x: x[1].approval_date or x[1].created_at, reverse=True)
        return render("document_dashboard.html", ctx(request, db, dashboard_mode="user", kpis={
            "assigned_docs": len(docs),
            "pending_ack": len(pending_acks),
            "pending_training": len(pending_trainings),
        }, pending_acks=pending_acks[:5], pending_trainings=pending_trainings[:5], recent_docs=recent_docs[:5]))

    active_docs = db.query(Document).filter_by(org_id=org_id, status="active").count()
    due_docs = db.query(Document).filter(Document.org_id==org_id, Document.analysis_due <= due_date)
    review_due = due_docs.filter(~Document.external.has()).count()
    ext_due = due_docs.filter(Document.external.has()).count()
    pending_ack = _current_document_pending_acks(db, org_id).count()
    pending_training = _current_document_pending_trainings(db, org_id).count()
    open_copies = db.query(ControlledCopy).filter_by(org_id=org_id, status="open").count()
    draft_revisions = db.query(DocumentRevision).join(Document, DocumentRevision.document_id==Document.id).filter(Document.org_id==org_id, Document.status=="active", DocumentRevision.status.in_(["draft","pending"])).count()

    # Usuários de nível consulta (inclusive gestores sem gestão neste módulo) não recebem ações administrativas.
    if user.role == "auditor" or not user_has_module(db, user, "documents", manage=True):
        return render("document_dashboard.html", ctx(request, db, dashboard_mode="auditor", kpis={
            "active_docs":active_docs, "review_due":review_due, "ext_due":ext_due, "open_copies":open_copies
        }))

    priorities = {
        "review_docs": due_docs.filter(~Document.external.has()).order_by(Document.analysis_due).limit(5).all(),
        "external_docs": due_docs.filter(Document.external.has()).order_by(Document.analysis_due).limit(5).all(),
    }
    priority_revisions = db.query(DocumentRevision).join(Document, DocumentRevision.document_id == Document.id).filter(Document.org_id==org_id, Document.status=="active", DocumentRevision.status.in_(["draft","pending"])).order_by(DocumentRevision.created_at.desc()).limit(8).all()
    revision_counts=dict(db.query(DocumentRevision.status,func.count(DocumentRevision.id)).join(Document,DocumentRevision.document_id==Document.id).filter(Document.org_id==org_id,Document.status=="active",DocumentRevision.status.in_(["draft","pending"])).group_by(DocumentRevision.status).all())
    return render("document_dashboard.html", ctx(request, db, dashboard_mode="management", revision_counts=revision_counts, kpis={
        "active_docs":active_docs,"review_due":review_due,"ext_due":ext_due,"pending_ack":pending_ack,
        "pending_training":pending_training,"open_copies":open_copies,"draft_revisions":draft_revisions
    }, priorities=priorities, priority_revisions=priority_revisions))

@app.get("/module/documents/advanced", response_class=HTMLResponse)
def document_advanced(request: Request, db: Session=Depends(get_db), user: User=Depends(require_user)):
    if user.role not in ("master", "manager", "auditor"):
        raise HTTPException(403, "Área administrativa")
    return render("document_advanced.html", ctx(request,db))

@app.get("/module/{module_key}", response_class=HTMLResponse)
def module_placeholder(module_key:str,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    meta=module_meta(module_key)
    if not meta: raise HTTPException(404)
    if module_key=="documents": return RedirectResponse("/module/documents",status_code=303)
    if module_key=="records": return RedirectResponse("/records",status_code=303)
    if module_key=="personnel": return RedirectResponse("/personnel",status_code=303)
    if module_key=="equipment": return RedirectResponse("/equipment",status_code=303)
    if module_key=="corrective": return RedirectResponse("/corrective",status_code=303)
    if module_key=="risks": return RedirectResponse("/risks",status_code=303)
    if module_key=="suppliers": return RedirectResponse("/suppliers",status_code=303)
    if not user_has_module(db,user,module_key): raise HTTPException(403)
    return render("module_placeholder.html",ctx(request,db,module=meta))

@app.get("/users", response_class=HTMLResponse)
def users_list(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    master_only(user)
    users = db.query(User).filter(User.org_id==user.org_id,User.deleted_at==None).order_by(User.name).all()
    deleted_users = db.query(User).filter(User.org_id==user.org_id,User.deleted_at!=None).order_by(User.name).all()
    groups = db.query(Group).filter_by(org_id=user.org_id).order_by(Group.name).all()
    org_modules=ensure_org_modules(db,user.org_id)
    enabled_modules=[m for m in MODULE_CATALOG if org_modules.get(m["key"]) and org_modules[m["key"]].enabled]
    access_rows=db.query(UserModuleAccess).join(User).filter(User.org_id==user.org_id).all()
    module_access={f"{r.user_id}:{r.module_key}":r.access_level for r in access_rows}
    selected_id = request.query_params.get("user", "")
    selected = next((u for u in users if str(u.id)==selected_id), None)
    counts = document_pending_counts(db,user.org_id,selected.id) if selected else None
    return render("users.html", ctx(request, db, users=users, deleted_users=deleted_users, groups=groups, enabled_modules=enabled_modules, module_access=module_access, document_counts=counts))

@app.post("/users/reconcile-distribution")
def users_reconcile_distribution(request: Request, db: Session=Depends(get_db), user: User=Depends(require_user)):
    master_only(user)
    before = document_pending_counts(db,user.org_id)
    repaired = 0
    for target in db.query(User).filter_by(org_id=user.org_id,deleted_at=None).all():
        repaired += int(ensure_all_membership(db,target))
    n = reconcile_document_distribution(db,user.org_id)
    after = document_pending_counts(db,user.org_id)
    log(db,user.org_id,user.id,"Distribuição documental reconciliada","organization",user.org_id,
        f"Revisões vigentes: {n}; vínculos Todos regularizados: {repaired}; pendências ciência/treinamento: {before} → {after}")
    db.commit()
    return RedirectResponse("/users?distribution=reconciled",status_code=303)

@app.post("/users")
def users_create(
    request: Request, name: str=Form(...), email: str=Form(...), password: str=Form(...), role: str=Form("user"),
    group_ids: list[int]=Form(default=[]), db: Session=Depends(get_db), user:User=Depends(require_user)
):
    master_only(user)
    existing=db.query(User).filter_by(org_id=user.org_id, email=email.strip().lower()).first()
    if existing:
        if existing.deleted_at is not None:
            raise HTTPException(400, "Existe um usuário excluído com esse e-mail. Restaure-o antes de reutilizar o cadastro.")
        raise HTTPException(400, "Já existe usuário com esse e-mail")
    if role not in ("user","manager","auditor","master"): raise HTTPException(400,"Perfil inválido")
    if not password_valid(password): raise HTTPException(400,"A senha deve ter entre 10 e 256 caracteres")
    new = User(org_id=user.org_id, name=name.strip(), email=email.strip().lower(), password_hash=hash_password(password), role=role,password_changed_at=datetime.utcnow())
    selected = db.query(Group).filter(Group.org_id==user.org_id, Group.id.in_(group_ids)).all() if group_ids else []
    all_group = ensure_all_group(db,user.org_id)
    if all_group and all_group not in selected: selected.append(all_group)
    new.groups = selected
    db.add(new); db.flush()
    ensure_user_module_defaults(db,new)
    reconcile_document_distribution(db,user.org_id)
    log(db,user.org_id,user.id,"Usuário criado","user",new.id,f"{new.name} ({new.role})")
    db.commit()
    return RedirectResponse(f"/users?user={new.id}&distribution=synced", status_code=303)

@app.post("/users/{uid}/edit")
def users_edit(
    uid:int,request:Request,name:str=Form(...),email:str=Form(...),role:str=Form(...),new_password:str=Form(""),
    db:Session=Depends(get_db),user:User=Depends(require_user)
):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.deleted_at is not None: raise HTTPException(404)
    if role not in ("user","manager","auditor","master"): raise HTTPException(400,"Perfil inválido")
    if target.id==user.id and role!="master": raise HTTPException(400,"O Master conectado não pode remover o próprio perfil Master")
    normalized=email.strip().lower()
    exists=db.query(User).filter(User.org_id==user.org_id,func.lower(User.email)==normalized,User.id!=target.id).first()
    if exists: raise HTTPException(400,"Já existe outro usuário com esse e-mail")
    changes=[]
    if target.name!=name.strip(): changes.append(f"nome: {target.name} → {name.strip()}")
    if target.email!=normalized: changes.append(f"e-mail: {target.email} → {normalized}")
    if target.role!=role: changes.append(f"perfil: {target.role} → {role}")
    target.name=name.strip(); target.email=normalized; target.role=role
    if new_password.strip():
        if not password_valid(new_password): raise HTTPException(400,"A nova senha deve ter entre 10 e 256 caracteres")
        target.password_hash=hash_password(new_password); target.password_changed_at=datetime.utcnow(); changes.append("senha redefinida")
    log(db,user.org_id,user.id,"Cadastro de usuário atualizado","user",target.id,"; ".join(changes) or "sem alterações")
    db.commit(); return RedirectResponse("/users",status_code=303)


@app.post("/users/{uid}/delete")
def users_delete(uid:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.id==user.id or target.deleted_at is not None: raise HTTPException(404)
    target.active=False; target.deleted_at=datetime.utcnow()
    log(db,user.org_id,user.id,"Usuário excluído logicamente","user",target.id,f"{target.name} ({target.email}); histórico preservado")
    reconcile_document_distribution(db,user.org_id)
    db.commit(); return RedirectResponse("/users",status_code=303)


@app.post("/users/{uid}/restore")
def users_restore(uid:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.deleted_at is None: raise HTTPException(404)
    target.deleted_at=None; target.active=True
    ensure_all_membership(db,target)
    reconcile_document_distribution(db,user.org_id)
    log(db,user.org_id,user.id,"Usuário restaurado","user",target.id,target.name)
    db.commit(); return RedirectResponse("/users",status_code=303)


@app.post("/users/{uid}/toggle")
def users_toggle(uid:int, request:Request, db:Session=Depends(get_db), user:User=Depends(require_user)):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.id==user.id or target.deleted_at is not None: raise HTTPException(404)
    target.active=not target.active
    ensure_all_membership(db,target)
    log(db,user.org_id,user.id,"Usuário ativado" if target.active else "Usuário desativado","user",target.id,target.name)
    reconcile_document_distribution(db,user.org_id)
    db.commit(); return RedirectResponse("/users",status_code=303)

@app.post("/users/{uid}/groups")
def users_groups(uid:int, request:Request, group_ids:list[int]=Form(default=[]), db:Session=Depends(get_db), user:User=Depends(require_user)):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.deleted_at is not None: raise HTTPException(404)
    selected=db.query(Group).filter(Group.org_id==user.org_id, Group.id.in_(group_ids)).all() if group_ids else []
    all_group=ensure_all_group(db,user.org_id)
    if all_group and all_group not in selected: selected.append(all_group)
    target.groups=selected
    log(db,user.org_id,user.id,"Grupos do usuário atualizados","user",target.id,", ".join(g.name for g in target.groups) or "sem grupos")
    reconcile_document_distribution(db,user.org_id)
    db.commit(); return RedirectResponse(f"/users?user={uid}&distribution=synced",status_code=303)

@app.post("/users/{uid}/modules")
async def users_modules_batch(uid:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.deleted_at is not None:raise HTTPException(404)
    if target.role=='master':raise HTTPException(400,'Master possui acesso integral aos módulos contratados.')
    form=await request.form()
    changes={}
    for k,v in form.multi_items():
        if k=='_csrf':continue
        if not k.startswith('module_') or k[7:] in changes:raise HTTPException(400,'Permissões inválidas ou duplicadas')
        key=k[7:]
        if v not in ('none','view','manage') or not organization_module_enabled(db,user.org_id,key):raise HTTPException(400,'Módulo ou nível inválido')
        if key=='records' and v=='manage' and target.role not in ('master','manager'):raise HTTPException(400,'Gestão de registros é restrita a Master e Gestor')
        changes[key]=v
    if not changes:raise HTTPException(400,'Nenhuma permissão informada')
    for key,level in changes.items():
        row=db.query(UserModuleAccess).filter_by(user_id=target.id,module_key=key).first()
        if row and row.access_level==level:continue
        before=row.access_level if row else 'none'
        if row:row.access_level=level
        else:db.add(UserModuleAccess(user_id=target.id,module_key=key,access_level=level))
        log(db,user.org_id,user.id,'Permissão de módulo atualizada','user',target.id,f'{key}: {before} -> {level}')
    db.commit()
    return RedirectResponse(f'/users?user={uid}&modules_saved=1',status_code=303)

@app.post("/users/{uid}/modules/{module_key}")
def users_module_set(uid:int,module_key:str,request:Request,access_level:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    target=db.get(User,uid)
    if not target or target.org_id!=user.org_id or target.deleted_at is not None: raise HTTPException(404)
    if access_level not in ("none","view","manage"): raise HTTPException(400,"Nível inválido")
    if module_key == "records" and access_level == "manage" and target.role not in ("master","manager"):
        raise HTTPException(400,"Gestão de registros é restrita aos perfis Master e Gestor")
    if not organization_module_enabled(db,user.org_id,module_key): raise HTTPException(400,"Módulo não habilitado para o cliente")
    row=db.query(UserModuleAccess).filter_by(user_id=target.id,module_key=module_key).first()
    if not row:
        row=UserModuleAccess(user_id=target.id,module_key=module_key,access_level=access_level); db.add(row)
    else: row.access_level=access_level
    log(db,user.org_id,user.id,"Permissão de módulo atualizada","user",target.id,f"{module_key}: {access_level}")
    db.commit(); return RedirectResponse("/users",status_code=303)

@app.get("/groups", response_class=HTMLResponse)
def groups_list(request:Request, db:Session=Depends(get_db), user:User=Depends(require_user)):
    master_only(user)
    groups=db.query(Group).filter_by(org_id=user.org_id).order_by(Group.name).all()
    return render("groups.html",ctx(request,db,groups=groups))

@app.post("/groups")
def groups_create(request:Request,name:str=Form(...),description:str=Form(""),db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    if name.strip().casefold() == "todos": raise HTTPException(400,"Todos é um grupo automático reservado.")
    g=Group(org_id=user.org_id,name=name.strip(),description=description.strip())
    db.add(g); db.flush(); log(db,user.org_id,user.id,"Grupo criado","group",g.id,g.name); db.commit()
    return RedirectResponse("/groups",status_code=303)

@app.get("/documents", response_class=HTMLResponse)
def documents_list(request:Request, q:str="", workflow:str="", doc_type:str="", db:Session=Depends(get_db), user:User=Depends(require_user)):
    # Uma unica consulta visual para gestores e usuarios comuns.
    # O perfil comum recebe SOMENTE documentos distribuidos, ativos e publicados,
    # sem revelar documentos/revisoes em elaboracao nem opcoes administrativas.
    if not user_has_module(db, user, "documents"):
        raise HTTPException(403, "Acesso ao controle documental não autorizado")
    q=q.strip()[:100]
    doc_type=doc_type.strip()[:50]
    is_common = (user.role == 'user')
    if is_common and workflow not in ('', 'pending', 'ack', 'training'):
        raise HTTPException(403, 'Filtro não disponível para este perfil')
    qry=db.query(Document).filter_by(org_id=user.org_id)
    if q:
        like=f"%{q}%"; qry=qry.filter((Document.code.ilike(like)) | (Document.title.ilike(like)))
    if is_common:
        qry=qry.join(DocumentRevision, Document.current_revision_id==DocumentRevision.id).filter(
            Document.status=='active', DocumentRevision.status=='published'
        )
    elif workflow == "working":
        if user.role not in ("master", "manager"):
            raise HTTPException(403)
        qry=qry.join(DocumentRevision, DocumentRevision.document_id==Document.id).filter(
            Document.status=="active", DocumentRevision.status.in_(["draft", "pending"])).distinct()
    elif workflow == "pending":
        if user.role not in ("master", "manager"):
            raise HTTPException(403)
        qry=qry.join(DocumentRevision, DocumentRevision.document_id==Document.id).filter(
            Document.status=="active", DocumentRevision.status=="pending").distinct()
    elif workflow == "draft":
        if user.role not in ("master", "manager"):
            raise HTTPException(403)
        qry=qry.join(DocumentRevision, DocumentRevision.document_id==Document.id).filter(
            Document.status=="active", DocumentRevision.status=="draft").distinct()
    elif workflow == "review":
        if user.role not in ("master", "manager", "auditor"):
            raise HTTPException(403)
        qry=qry.filter(Document.analysis_due <= date.today() + timedelta(days=30))
    docs=qry.order_by(Document.code).all()
    doc_statuses = {}
    if is_common:
        docs=[d for d in docs if user_can_access_document(db,user,d)]
    # Tipos gerados APOS verificar o acesso e ANTES do filtro por situacao.
    # Evita consultas extras e nao revela tipos de documentos restritos.
    document_types=sorted({d.doc_type for d in docs},key=str.casefold)
    if is_common:
        # Mesmas regras de pendencias vigentes usadas pelo painel do usuario,
        # incluindo revisao publicada, pessoa ativa e isolamento por laboratorio.
        ack_ids = {a.revision.document_id for a in _current_document_pending_acks(db,user.org_id)
                   .filter(Acknowledgement.user_id==user.id).all()}
        training_ids = {tr.revision.document_id for tr in _current_document_pending_trainings(db,user.org_id)
                        .filter(TrainingRequirement.user_id==user.id).all()}
        doc_statuses={d.id:{'ack':d.id in ack_ids, 'training':d.id in training_ids} for d in docs}
        if workflow == 'ack':
            docs=[d for d in docs if doc_statuses[d.id]['ack']]
        elif workflow == 'training':
            docs=[d for d in docs if doc_statuses[d.id]['training']]
        elif workflow == 'pending':
            docs=[d for d in docs if doc_statuses[d.id]['ack'] or doc_statuses[d.id]['training']]
    if doc_type:
        docs=[d for d in docs if d.doc_type==doc_type]
    return render("documents.html",ctx(request,db,documents=docs,q=q,workflow=workflow,
                                       doc_type=doc_type,document_types=document_types,
                                       doc_statuses=doc_statuses,
                                       document_row_ops={d.id:{'edit':_sgq60_can_edit_metadata(db,d),'discard':not _discard_blockers(db,d),'cancel':bool(d.external or (any(r.id==d.current_revision_id and r.status=='published' for r in d.revisions)))} for d in docs if d.status=='active'} if user.role in ('master','manager') and user_has_module(db,user,'documents',manage=True) else {},
                                       can_manage_documents=user_has_module(db,user,"documents",manage=True)))


# Painel unificado de revisoes (v0.9.8.33).
# A rota e somente de leitura: aprovar, distribuir e publicar permanecem nos
# endpoints originais, com autorizacao, CSRF e trilha de auditoria existentes.
@app.get("/documents/revisions", response_class=HTMLResponse)
def document_revisions_panel(request: Request, tab: str = "mine", q: str = "", page: int = 1,
                             db: Session = Depends(get_db), user: User = Depends(require_user)):
    document_management_only(db, user)
    tab = tab if tab in ("mine", "others", "draft", "history") else "mine"
    q = q.strip()[:100]

    # Condicoes mutuamente exclusivas: uma revisao aparece numa unica etapa.
    # Rascunhos proprios ou aprovacoes destinadas a pessoa sao acoes pessoais.
    # Revisoes pendentes sem aprovador podem ser regularizadas pelo elaborador
    # ou pelo Master (a autorizacao real continua no endpoint de alteracao).
    own_unassigned = (DocumentRevision.assigned_approver_id.is_(None) &
                      (True if user.role == "master" else (DocumentRevision.created_by_id == user.id)))
    my_action = (
        ((DocumentRevision.status == "draft") & (DocumentRevision.created_by_id == user.id)) |
        ((DocumentRevision.status == "pending") &
         ((func.coalesce(DocumentRevision.assigned_approver_id, -1) == user.id) | own_unassigned))
    )
    active = (Document.status == "active")
    stages = {
        "mine": active & my_action,
        "others": active & (DocumentRevision.status == "pending") & (~my_action),
        "draft": active & (DocumentRevision.status == "draft") & (DocumentRevision.created_by_id != user.id),
        "history": DocumentRevision.status.in_(("published", "obsolete", "withdrawn")),
    }
    base = (db.query(DocumentRevision)
              .join(Document, DocumentRevision.document_id == Document.id)
              .filter(Document.org_id == user.org_id))
    counts = {key: base.filter(condition).count() for key, condition in stages.items()}
    selected = base.filter(stages[tab])
    if q:
        pattern = f"%{q}%"
        selected = selected.filter(
            Document.code.ilike(pattern) | Document.title.ilike(pattern) |
            DocumentRevision.revision.ilike(pattern)
        )
    total = selected.count()
    per_page = 25
    last_page = max(1, (total + per_page - 1) // per_page)
    page = min(max(page, 1), last_page)
    revisions = (selected
                 .order_by(DocumentRevision.created_at.desc(), DocumentRevision.id.desc())
                 .offset((page - 1) * per_page).limit(per_page).all())
    return render("document_revisions.html", ctx(
        request, db, tab=tab, q=q, page=page, last_page=last_page,
        revisions=revisions, counts=counts, total=total,
    ))


@app.get("/documents/new", response_class=HTMLResponse)
def documents_new(request:Request, type:str="", db:Session=Depends(get_db),user:User=Depends(require_user)):
    management_only(user)
    selected_type = "Externo" if type.strip().lower() == "externo" else "Procedimento"
    return render("document_new.html",ctx(request,db,selected_type=selected_type))

@app.post("/documents/new")
def documents_create(
    request:Request,code:str=Form(...),title:str=Form(...),doc_type:str=Form(...),area:str=Form(""),review_interval_months:int=Form(12),requires_ack_default:bool=Form(False),
    issuing_body:str=Form(""),source_url:str=Form(""),edition:str=Form(""),last_verified:str=Form(""),next_verification:str=Form(""),
    db:Session=Depends(get_db),user:User=Depends(require_user)
):
    management_only(user)
    if db.query(Document).filter_by(org_id=user.org_id,code=code.strip()).first(): raise HTTPException(400,"Código já existente")
    if not 1 <= review_interval_months <= 120:
        raise HTTPException(422, 'Periodicidade de análise inválida (1 a 120 meses).')
    next_review=None
    verified=None
    if doc_type=="Externo":
        verified=parse_optional_date(last_verified)
        next_review=parse_optional_date(next_verification)
        if verified and verified > date.today():
            raise HTTPException(422, 'A última análise não pode estar no futuro.')
        if verified and next_review and next_review < verified:
            raise HTTPException(422, 'A próxima análise não pode preceder a última.')
        if verified and not next_review:
            next_review=add_months(verified, review_interval_months)
    d=Document(org_id=user.org_id,code=code.strip(),title=title.strip(),doc_type=doc_type,area=area.strip(),review_interval_months=review_interval_months or 12,next_review_date=next_review,requires_ack_default=requires_ack_default)
    db.add(d); db.flush()
    if doc_type=="Externo":
        if source_url.strip() and not valid_external_url(source_url):
            raise HTTPException(400, "URL externa deve comecar com https:// ou http:// e ser valida")
        ext=ExternalReference(document_id=d.id,issuing_body=issuing_body.strip(),source_url=source_url.strip(),edition=edition.strip(),last_verified=verified,next_verification=next_review)
        db.add(ext)
    log(db,user.org_id,user.id,"Documento cadastrado","document",d.id,f"{d.code} - {d.title}")
    db.commit(); return RedirectResponse(f"/documents/{d.id}?created=1",status_code=303)

def _discard_blockers(db: Session, doc: Document) -> list[str]:
    """Exclusão física apenas de cadastro não publicado e sem efeitos externos.

    A trilha de auditoria é independente do cadastro excluído. Qualquer cadastro
    utilizado no SGQ deve ser cancelado/obsoletado, e nunca eliminado.
    """
    reasons = []
    # Uma atribuição preparada antes da primeira publicação não corresponde a
    # distribuição efetiva de um documento vigente. Seu descarte é permitido e
    # a operação fica na trilha de auditoria. Não apagar qualquer aprovação.
    if doc.current_revision_id or any(
        r.status in ("published", "obsolete") or r.approved_by_id or r.approval_date
        for r in doc.revisions
    ):
        reasons.append("Há revisão publicada, aprovada ou já utilizada.")
    # Documentos externos podem ser distribuídos como referências aplicáveis
    # mesmo sem uma revisão interna. Exigir preservação se foram atribuídos.
    if doc.external and doc.assignments:
        reasons.append("Referência externa já disponibilizada a usuário ou grupo.")
    if db.query(DocumentFileLink.id).filter_by(org_id=doc.org_id, document_id=doc.id).first():
        reasons.append("Existe vínculo ou histórico de arquivo no repositório.")
    if db.query(DocumentReview.id).filter_by(document_id=doc.id).first():
        reasons.append("Há análise periódica registrada.")
    if db.query(ControlledCopy.id).join(DocumentRevision, ControlledCopy.revision_id==DocumentRevision.id).filter(DocumentRevision.document_id==doc.id).first():
        reasons.append("Há cópia controlada registrada.")
    if db.query(DocumentImportItem.id).filter(
        (DocumentImportItem.created_document_id == doc.id) | (DocumentImportItem.duplicate_document_id == doc.id)
    ).first():
        reasons.append("O documento integra uma importação registrada.")
    if db.query(StagedDriveReview.id).filter_by(org_id=doc.org_id, document_id=doc.id).first():
        reasons.append("O documento integra uma migração conferida.")
    for r in doc.revisions:
        if r.acknowledgements or r.trainings:
            reasons.append("Existem pendências ou evidências de ciência/treinamento.")
            break
    return reasons


@app.post("/documents/{doc_id}/discard")
def discard_unpublished_document(
    doc_id: int, request: Request, confirm_code: str = Form(...),
    db: Session = Depends(get_db), user: User = Depends(require_user)
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    if confirm_code.strip() != doc.code:
        raise HTTPException(400, "Digite o código exato do documento para confirmar o descarte.")
    blockers = _discard_blockers(db, doc)
    if blockers:
        raise HTTPException(409, "Não é permitido excluir: " + " ".join(blockers) + " Use o cancelamento documental para documentos utilizados.")
    old_code, old_title = doc.code, doc.title
    assignments_removed = len(doc.assignments)
    draft_revisions_removed = len(doc.revisions)
    folder = (STORAGE_ROOT / str(user.org_id) / 'documents' / str(doc.id)).resolve()
    safe_parent = (STORAGE_ROOT / str(user.org_id) / 'documents').resolve()
    db.delete(doc)
    log(db, user.org_id, user.id, "Cadastro sem publicação descartado", "document", doc_id,
        f"{old_code} — {old_title}; não publicado; "
        f"{assignments_removed} atribuição(ões) preparatórias e "
        f"{draft_revisions_removed} revisão(ões) não aprovada(s) descartadas; "
        "histórico de auditoria preservado")
    db.commit()
    if folder.parent == safe_parent and folder.is_dir():
        shutil.rmtree(folder)  # apenas anexos de rascunho deste cadastro excluído
    return RedirectResponse("/documents?discarded=1", status_code=303)



# =========================================================
# v0.9.4 · CANCELAMENTO DOCUMENTAL CONTROLADO
# =========================================================

def _related_document_hints(db: Session, doc: Document) -> list[Document]:
    """Busca INDÍCIOS em metadados; não inspeciona conteúdo de Word/PDF.

    Não substituir análise de impacto da gestão. Evita falso-positivo em
    códigos curtos e impede pesquisas em documentos de outra empresa.
    """
    code = (doc.code or "").strip()
    if len(code) < 4:
        return []
    pattern = re.compile(r"(?<![\w])" + re.escape(code) + r"(?![\w])", re.I)
    candidates = db.query(Document).filter(
        Document.org_id == doc.org_id, Document.id != doc.id,
        Document.status == "active"
    ).order_by(Document.code).all()
    matches = []
    for other in candidates:
        metadata = [other.title or "", other.area or ""]
        metadata += [r.change_summary or "" for r in other.revisions]
        if other.external:
            metadata.append(other.external.impact_assessment or "")
        if any(pattern.search(entry) for entry in metadata):
            matches.append(other)
    return matches[:25]


def _open_physical_copies(db: Session, doc: Document) -> list[ControlledCopy]:
    return db.query(ControlledCopy).join(DocumentRevision).filter(
        DocumentRevision.document_id == doc.id,
        ControlledCopy.org_id == doc.org_id,
        ControlledCopy.status == "open"
    ).all()


@app.post("/documents/{doc_id}/cancel")
def document_cancel(
    doc_id: int, request: Request, reason: str = Form(...), confirm_code: str = Form(...),
    impact_checked: bool = Form(False), db: Session = Depends(get_db),
    user: User = Depends(require_user)
):
    """Retirada imediata; dados e arquivos antigos são preservados.

    A operação no Drive ocorre ANTES de retirar a vigência no banco. Se a API
    falhar, o cadastro permanece ativo. O histórico não é destruído.
    """
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    if doc.status == "cancelled" or db.query(DocumentCancellation.id).filter_by(document_id=doc.id).first():
        raise HTTPException(409, "O documento já foi cancelado.")
    if doc.status != "active" or (not doc.current_revision_id and not doc.external):
        raise HTTPException(409, "Somente documentos em uso ou referências externas aplicáveis podem ser cancelados. Para testes, use Descartar cadastro.")
    latest = db.get(DocumentRevision, doc.current_revision_id) if doc.current_revision_id else None
    if latest and latest.status != "published":
        raise HTTPException(409, "Não foi identificada uma revisão publicada vigente.")
    if confirm_code.strip() != doc.code:
        raise HTTPException(400, "Digite o código exato para confirmar o cancelamento.")
    reason = reason.strip()
    if len(reason) < 12 or len(reason) > 2500:
        raise HTTPException(400, "Descreva uma justificativa de 12 a 2500 caracteres.")
    if not impact_checked:
        raise HTTPException(400, "Confirme que avaliou os impactos e referências cruzadas antes de cancelar.")

    open_copies = _open_physical_copies(db, doc)
    related = _related_document_hints(db, doc)
    link = _active_drive_link(db, doc)
    org = user.organization
    disposition = "arquivo local preservado" if not link else "vínculo histórico preservado"
    moved = None
    service = None
    creds = None
    if link and link.provider == "google_drive":
        if not (org.google_oauth_token and org.cloud_drive_id):
            raise HTTPException(409, "Repositório desconectado. Reconecte o Google Drive antes de cancelar o documento.")
        folders = _cloud_structure(org)
        archive_root = folders.get("04_OBSOLETOS")
        if not archive_root:
            raise HTTPException(409, "Pasta 04_OBSOLETOS não configurada. Verifique a estrutura do Drive.")
        try:
            creds, service = google_service_for_org(org)
            metadata = google_get_drive_file(service, link.provider_file_id)
            parents = metadata.get("parents") or []
            if len(parents) != 1:
                raise ValueError("Pasta de origem incerta; conferência manual necessária.")
            # Não mover um arquivo caso outros cadastros ainda dependam dele.
            used_elsewhere = db.query(DocumentFileLink.id).filter(
                DocumentFileLink.org_id == doc.org_id,
                DocumentFileLink.document_id != doc.id,
                DocumentFileLink.provider_file_id == link.provider_file_id,
                DocumentFileLink.active == True,
            ).first()
            if used_elsewhere:
                disposition = "arquivo compartilhado mantido na origem; vínculo encerrado"
            else:
                source_folder_id = parents[0]
                # Só mover documentos encontrados efetivamente numa pasta OFICIAL.
                # Uma referência vinculada a MIGRACAO ou ao Drive de trabalho
                # pode existir, mas nunca deve ser deslocada sem autorização.
                expected_folder = folders.get(_target_folder_key(doc)) or folders.get(
                    "02_DOCUMENTOS_EXTERNOS" if doc.external else "01_DOCUMENTOS_VIGENTES"
                )
                official_folder_ids = {
                    value for key, value in folders.items()
                    if key.startswith("01_DOCUMENTOS_VIGENTES") or key.startswith("02_DOCUMENTOS_EXTERNOS")
                }
                if source_folder_id not in official_folder_ids and source_folder_id != expected_folder:
                    disposition = "arquivo vinculado fora das pastas oficiais; mantido na origem"
                else:
                    archive_doc_folder = google_ensure_folder(
                        service, archive_root, safe_name(doc.code), org.cloud_drive_id
                    )
                    if source_folder_id != archive_doc_folder:
                        google_move_drive_file(service, link.provider_file_id, source_folder_id, archive_doc_folder)
                        moved = (link.provider_file_id, archive_doc_folder, source_folder_id)
                    disposition = "arquivo preservado em 04_OBSOLETOS"
        except Exception as exc:
            raise HTTPException(502, "Não foi possível arquivar o arquivo no Drive. O documento continua vigente. "
                                    + str(exc)[:260]) from exc
    try:
        now = datetime.utcnow()
        db.add(DocumentCancellation(
            org_id=doc.org_id, document_id=doc.id, last_revision_id=(latest.id if latest else None),
            authorized_by_id=user.id, cancelled_at=now, reason=reason,
            open_copies_on_cancellation=len(open_copies), drive_disposition=disposition,
            related_documents_note=", ".join(d.code for d in related) or "Sem indícios nos metadados; conteúdo deve ser avaliado pela gestão."
        ))
        doc.status = "cancelled"
        doc.next_review_date = None
        if latest:
            latest.status = "obsolete"
        # Pendências abertas deixam de ser exigíveis; concluídas ficam como histórico.
        for rev in doc.revisions:
            if rev.status in ("draft", "pending"):
                rev.status = "withdrawn"  # nunca foi uma revisão publicada
            for ack in rev.acknowledgements:
                if ack.status == "pending": ack.status = "cancelled"
            for training in rev.trainings:
                if training.status == "pending": training.status = "cancelled"
        if link:
            link.active = False
            if moved: link.parent_id = moved[1]
            link.note = (link.note or "") + f" | Cancelado em {now.strftime('%Y-%m-%d')} por {user.name}."
        if creds:
            persist_google_credentials(org, creds)
        log(db, doc.org_id, user.id, "Documento cancelado", "document", doc.id,
            f"{doc.code} Rev./ed. {(latest.revision if latest else (doc.external.edition if doc.external else 'não informada'))}; motivo: {reason}; cópias em circulação: {len(open_copies)}; "
            f"Drive: {disposition}; conferir referências: {', '.join(d.code for d in related) or 'manualmente'}")
        db.commit()
    except Exception as exc:
        db.rollback()
        messages = []
        if moved and service:
            try:
                google_move_drive_file(service, *moved)
            except Exception as rollback_error:
                messages.append(f"Não foi possível devolver o arquivo à pasta original: {rollback_error}")
        detail = "O cancelamento não foi confirmado no banco. " + str(exc)[:240]
        if messages: detail += " Conferência manual do Drive obrigatória: " + "; ".join(messages)
        raise HTTPException(500, detail) from exc
    return RedirectResponse(f"/documents/{doc.id}?cancelled=1", status_code=303)


# SGQIA_ONDA4_DRAFT_METADATA_09860

def _sgq60_can_edit_metadata(db: Session, doc: Document) -> bool:
    """Externos: retificação auditável a qualquer momento. Internos: antes da primeira publicação."""
    if doc.status != "active":
        return False
    if doc.external:
        return True
    if doc.current_revision_id is not None:
        return False
    if any(r.status in ("published", "obsolete") or r.approved_by_id is not None
           or r.approval_date is not None for r in doc.revisions):
        return False
    if db.query(DocumentFileLink.id).filter_by(
        org_id=doc.org_id, document_id=doc.id).first():
        return False
    if db.query(DocumentReview.id).filter_by(document_id=doc.id).first():
        return False
    # Uma distribuição preparatória não caracteriza, sozinha, publicação externa.
    # Publicações anteriores, revisões aprovadas e arquivos oficiais seguem bloqueados.
    return True


@app.post("/documents/{doc_id}/edit-metadata")
def document_edit_metadata_before_first_publication(
    doc_id: int, request: Request,
    code: str = Form(...), title: str = Form(...), area: str = Form(""),
    issuing_body: str = Form(""), source_url: str = Form(""),
    edition: str = Form(""),
    edition_rectification: bool = Form(False),
    reason: str = Form(...),
    db: Session = Depends(get_db), user: User = Depends(require_user),
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id:
        raise HTTPException(404)
    if not _sgq60_can_edit_metadata(db, doc):
        raise HTTPException(409, "Identificacao bloqueada: documento ja publicado, analisado ou com arquivo oficial vinculado.")

    new_code = " ".join((code or "").strip().split())
    new_title = " ".join((title or "").strip().split())
    new_area = " ".join((area or "").strip().split())
    new_body = " ".join((issuing_body or "").strip().split())
    new_url = (source_url or "").strip()
    new_edition = " ".join((edition or "").strip().split())
    why = " ".join((reason or "").strip().split())
    if (len(new_code) < 2 or len(new_code) > 80 or len(new_title) < 3 or
        len(new_title) > 300 or len(new_area) > 120 or len(new_body) > 200 or
        len(new_url) > 1000 or len(new_edition) > 30 or len(why) < 8 or len(why) > 500):
        raise HTTPException(422, "Verifique codigo (2-80), titulo (3-300), area (ate 120) e motivo (8-500 caracteres).")
    if any(ord(x) < 32 or ord(x) == 127 for x in (new_code + new_title + new_area + new_body + new_url + new_edition + why)):
        raise HTTPException(422, "Caracteres de controle nao sao permitidos.")
    if doc.external and not new_edition:
        raise HTTPException(422,"Informe a edição adotada.")
    if doc.external and not new_url and (doc.external.source_url or "") and doc.current_revision_id and not _active_drive_link(db, doc):
        raise HTTPException(422, "O documento publicado precisa manter uma fonte oficial ou um PDF disponível.")
    if doc.external and new_url and not valid_external_url(new_url):
        raise HTTPException(422, "A fonte oficial precisa ter uma URL valida http:// ou https://.")
    duplicate = db.query(Document.id).filter(
        Document.org_id == user.org_id, Document.id != doc.id,
        func.lower(Document.code) == new_code.lower(),
    ).first()
    if duplicate:
        raise HTTPException(409, "Ja existe outro documento com este codigo no laboratorio.")

    changes = []
    for field, value in (("code",new_code),("title",new_title),("area",new_area)):
        old = getattr(doc, field) or ""
        if old != value:
            changes.append(f"{field}: {old!r} -> {value!r}")
            setattr(doc, field, value)
    if doc.external:
        if new_edition != (doc.external.edition or ""):
            current = db.get(DocumentRevision, doc.current_revision_id) if doc.current_revision_id else None
            if current:
                if current.status != "published" or not edition_rectification:
                    raise HTTPException(409, "Para corrigir a edição publicada, marque a declaração de retificação de erro material. Para nova edição real, prepare uma proposta.")
                if db.query(external_workflow_09866.ExternalEditionProposal.id).filter(
                    external_workflow_09866.ExternalEditionProposal.document_id == doc.id,
                    external_workflow_09866.ExternalEditionProposal.status.in_(("draft", "pending"))).first():
                    raise HTTPException(409, "Conclua primeiro a proposta de nova edição em andamento.")
                if db.query(DocumentRevision.id).filter(
                    DocumentRevision.document_id == doc.id,
                    DocumentRevision.id != current.id,
                    func.lower(DocumentRevision.revision) == new_edition.lower()).first():
                    raise HTTPException(409, "A edição informada já consta do histórico. Não é permitido reutilizá-la.")
                changes.append(f"retificação da edição vigente: {current.revision!r} -> {new_edition!r}")
                current.revision = new_edition
            elif not new_edition:
                raise HTTPException(422, "A edição não pode ficar vazia.")
        for field, value in (("issuing_body",new_body),("source_url",new_url),("edition",new_edition)):
            old = getattr(doc.external, field) or ""
            if old != value:
                changes.append(f"external.{field}: {old!r} -> {value!r}")
                setattr(doc.external, field, value)
    if not changes:
        return RedirectResponse(f"/documents/{doc.id}?metadata=nochange#document-metadata", status_code=303)
    log(db,user.org_id,user.id,"Retificacao cadastral de documento externo" if doc.external else "Identificacao documental corrigida antes da publicacao",
        "document",doc.id,"; ".join(changes)[:3000] + "; motivo: " + why[:500])
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        if "unique" in str(exc).lower():
            raise HTTPException(409, "Codigo ja utilizado neste laboratorio.") from exc
        raise
    return RedirectResponse(f"/documents/{doc.id}?metadata=updated#document-metadata",status_code=303)


@app.get("/documents/{doc_id}", response_class=HTMLResponse)
def document_detail(doc_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    doc=db.get(Document,doc_id)
    if not doc or doc.org_id!=user.org_id: raise HTTPException(404)
    if not user_can_access_document(db,user,doc): raise HTTPException(403)
    groups=db.query(Group).filter_by(org_id=user.org_id).order_by(Group.name).all()
    users=db.query(User).filter(User.org_id==user.org_id,User.active==True,User.deleted_at==None).order_by(User.name).all()
    revisions=sorted(doc.revisions,key=lambda r:r.created_at,reverse=True)
    if user.role == "user": revisions=[r for r in revisions if r.id==doc.current_revision_id]
    copies=db.query(ControlledCopy).join(DocumentRevision).filter(DocumentRevision.document_id==doc.id).order_by(ControlledCopy.issued_at.desc()).all() if user.role in ("master","manager","auditor") else []
    reviews=db.query(DocumentReview).filter_by(document_id=doc.id).order_by(DocumentReview.reviewed_at.desc()).limit(10).all()
    assigned_count = len(assigned_user_ids(db, doc))
    official_link = _active_drive_link(db, doc)
    historical_links = {
        x.revision_id: x for x in db.query(DocumentFileLink).filter_by(
            org_id=user.org_id, document_id=doc.id, provider="google_drive"
        ).order_by(DocumentFileLink.linked_at).all() if x.revision_id
    }
    current_rev = db.get(DocumentRevision, doc.current_revision_id) if doc.current_revision_id else None
    can_manage_documents = (user.role in ("master", "manager") and
                            user_has_module(db, user, "documents", manage=True))
    external_proposal = None
    external_approvers = []
    if doc.external and can_manage_documents:
        external_proposal = external_workflow_09866._live(db, doc)
        if external_proposal:
            external_approvers = external_workflow_09866._approvers(db, user, external_proposal.created_by_id)
    eligible_approvers = {
        r.id: _eligible_revision_approvers(db, r)
        for r in revisions if r.status in ("draft", "pending")
    } if can_manage_documents else {}
    cancellation = db.query(DocumentCancellation).filter_by(document_id=doc.id).first()
    related_hints = _related_document_hints(db, doc) if doc.status == "active" and current_rev else []
    open_copies_for_cancel = _open_physical_copies(db, doc) if current_rev else []
    official_action = (_document_action(doc, current_rev, official_link, user)
                       if doc.status == "active" else "none")
    ack_pending = ack_done = training_pending = training_done = 0
    if current_rev:
        ack_pending = db.query(Acknowledgement).filter_by(revision_id=current_rev.id,status="pending").count()
        ack_done = db.query(Acknowledgement).filter_by(revision_id=current_rev.id,status="done").count()
        training_pending = db.query(TrainingRequirement).filter_by(revision_id=current_rev.id,status="pending").count()
        training_done = db.query(TrainingRequirement).filter_by(revision_id=current_rev.id,status="done").count()
    distribution_rules = []
    for item in sorted(doc.assignments, key=lambda x: x.id):
        if item.user_id:
            who = item.user
            if not who: continue
            kind, ident, name = 'user', item.user_id, who.name
        elif item.group_id:
            who = item.group
            if not who: continue
            kind, ident, name = 'group', item.group_id, who.name
        else:
            continue
        flags = (
            current_rev.requires_ack if current_rev else doc.requires_ack_default,
            current_rev.requires_training if current_rev else False,
        )
        ack = flags[0] if item.require_ack_override is None else item.require_ack_override
        training = flags[1] if item.require_training_override is None else item.require_training_override
        mode = 'both' if ack and training else ('ack' if ack else ('training' if training else 'none'))
        distribution_rules.append(dict(kind=kind, id=ident, name=name, mode=mode))
    cycle_pending=0
    if can_manage_documents and current_rev and user_has_module(db,user,"personnel",manage=True):
        from .competency_cycle_models import RevisionImpact
        cycle_pending=db.query(RevisionImpact).filter_by(org_id=user.org_id,revision_id=current_rev.id,state="pending").count()
    return render("document_detail.html",ctx(
        request,db,doc=doc,revisions=revisions,groups=groups,users=users,copies=copies,reviews=reviews,

        assigned_count=assigned_count,distribution_rules=distribution_rules,individual_distribution=has_individual_distribution(doc),official_link=official_link,current_rev=current_rev,official_action=official_action,
        external_proposal=external_proposal,external_approvers=external_approvers,
        historical_links=historical_links,eligible_approvers=eligible_approvers,discard_blockers=_discard_blockers(db,doc),
        drive_connected=bool(user.organization.google_oauth_token and user.organization.cloud_drive_id),
        cancellation=cancellation,related_hints=related_hints,open_copies_for_cancel=open_copies_for_cancel,
        ack_pending=ack_pending,ack_done=ack_done,training_pending=training_pending,training_done=training_done,
        cycle_pending=cycle_pending,can_manage_documents=can_manage_documents,metadata_editable=(can_manage_documents and _sgq60_can_edit_metadata(db,doc))
    ))

@app.post("/documents/{doc_id}/assign")
def document_assign(doc_id:int,request:Request,user_id:int=Form(0),group_id:int=Form(0),db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db, user); doc=db.get(Document,doc_id)
    if not doc or doc.org_id!=user.org_id: raise HTTPException(404)
    if doc.status != "active": raise HTTPException(409, "Documento cancelado: a distribuição está encerrada.")
    if bool(user_id) == bool(group_id): raise HTTPException(400,"Selecione somente um usuario ou grupo")
    if user_id:
        target_user = db.get(User, user_id)
        if not target_user or target_user.org_id != user.org_id or not target_user.active or target_user.deleted_at is not None:
            raise HTTPException(404, "Usuario indisponivel neste cliente")
    if group_id:
        target_group = db.get(Group, group_id)
        if not target_group or target_group.org_id != user.org_id:
            raise HTTPException(404, "Grupo indisponivel neste cliente")
    exists=db.query(DocumentAssignment).filter_by(document_id=doc.id,user_id=user_id or None,group_id=group_id or None).first()
    if not exists:
        a=DocumentAssignment(document_id=doc.id,user_id=user_id or None,group_id=group_id or None); db.add(a)
        db.flush()  # Garantir que a atribuicao exista antes de gerar a ciencia.
        who=db.get(User,user_id).name if user_id else db.get(Group,group_id).name
        log(db,user.org_id,user.id,"Documento distribuído","document",doc.id,f"{doc.code} atribuído a {who}")
        if doc.current_revision_id:
            sync_revision_requirements(db,db.get(DocumentRevision,doc.current_revision_id))
        db.commit()
    return RedirectResponse(f"/documents/{doc.id}",status_code=303)

@app.post("/documents/{doc_id}/requirements")
def document_requirements_update(
    doc_id:int, request:Request, requires_ack:bool=Form(False), requires_training:bool=Form(False), requirements_mode:str=Form(""),
    db:Session=Depends(get_db), user:User=Depends(require_user)
):
    """Ajusta ciência/treinamento da versão vigente e gera/cancela pendências.

    É especialmente útil na migração de documentos legados já vigentes, em que a
    revisão foi importada sem criar ciência retroativa automaticamente.
    """
    management_only(user)
    doc=db.get(Document,doc_id)
    if not doc or doc.org_id!=user.org_id: raise HTTPException(404)
    if doc.status != "active": raise HTTPException(409, "Documento cancelado: não é possível criar novas pendências.")

    # A rota antiga de exigência global não deve alterar exigências individualizadas.
    if any(a.require_ack_override is not None or a.require_training_override is not None for a in doc.assignments):
        raise HTTPException(409, "Use Distribuição e ações obrigatórias para regras individuais.")
    if requirements_mode:
        modes={"none":(False,False),"ack":(True,False),"training":(False,True),"both":(True,True)}
        if requirements_mode not in modes:
            raise HTTPException(400, "Ação de ciência/treinamento inválida")
        requires_ack, requires_training = modes[requirements_mode]
    rev = db.get(DocumentRevision, doc.current_revision_id) if doc.current_revision_id else None
    if not rev:
        # A distribuição pode ser preparada antes da publicação, mas NÃO publica
        # referências externas implicitamente (proteção contra auto-publicação).
        raise HTTPException(409, "Publique explicitamente a edição externa antes de gerar pendências. A distribuição em lote pode ser preparada previamente.")
    else:
        old_ack, old_training = bool(rev.requires_ack), bool(rev.requires_training)
        rev.requires_ack=requires_ack
        rev.requires_training=requires_training
        if (old_ack,old_training)!=(requires_ack,requires_training):
            log(db,user.org_id,user.id,"Requisitos da revisão vigente alterados","revision",rev.id,
                f"{doc.code} Rev.{rev.revision}; ciência {old_ack}->{requires_ack}; treinamento {old_training}->{requires_training}")

    doc.requires_ack_default=requires_ack
    sync_revision_requirements(db,rev)
    db.flush()
    pending_ack=db.query(Acknowledgement).filter_by(revision_id=rev.id,status="pending").count()
    pending_training=db.query(TrainingRequirement).filter_by(revision_id=rev.id,status="pending").count()
    log(db,user.org_id,user.id,"Pendências da revisão sincronizadas","revision",rev.id,
        f"{doc.code} Rev.{rev.revision}; ciência pendente={pending_ack}; treinamento pendente={pending_training}")
    db.commit()
    return RedirectResponse(f"/documents/{doc.id}?requirements=updated",status_code=303)


@app.post("/assignments/{assignment_id}/delete")
def assignment_delete(assignment_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db, user); a=db.get(DocumentAssignment,assignment_id)
    if not a or a.document.org_id!=user.org_id: raise HTTPException(404)
    if a.document.status != "active": raise HTTPException(409, "Distribuição histórica de documento cancelado não pode ser alterada.")
    doc_id=a.document_id; doc=a.document; log(db,user.org_id,user.id,"Distribuição removida","document",doc_id); db.delete(a); db.flush()
    if doc.current_revision_id: sync_revision_requirements(db,db.get(DocumentRevision,doc.current_revision_id))
    db.commit(); return RedirectResponse(f"/documents/{doc_id}",status_code=303)

# =========================================================
# v0.9.1 · PUBLICAÇÃO DE REVISÕES NO DRIVE
# =========================================================

_REVISION_ALLOWED_EXT = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".odt", ".ods", ".dotx", ".dotm", ".xltx", ".xltm"}


def _valid_revision_file(path: str | None) -> Path:
    if not path:
        raise HTTPException(400, "Anexe o arquivo final da revisão antes de encaminhar para aprovação.")
    candidate = Path(path)
    if not candidate.is_file() or candidate.stat().st_size == 0:
        raise HTTPException(400, "Arquivo da revisão ausente ou vazio. Envie novamente antes de aprovar.")
    if candidate.suffix.lower() not in _REVISION_ALLOWED_EXT:
        raise HTTPException(400, "Formato de arquivo não permitido para documento oficial.")
    if candidate.stat().st_size > 40 * 1024 * 1024:
        raise HTTPException(400, "O arquivo excede o limite de 40 MB do piloto. Contate o Super Master.")
    return candidate


def _save_published_drive_link(db: Session, doc: Document, rev: DocumentRevision, user: User, file_meta: dict):
    for link in db.query(DocumentFileLink).filter_by(org_id=doc.org_id, document_id=doc.id, active=True).all():
        link.active = False
    size = file_meta.get("size")
    db.add(DocumentFileLink(
        org_id=doc.org_id, document_id=doc.id, revision_id=rev.id,
        provider="google_drive", provider_file_id=file_meta["id"],
        file_name=file_meta.get("name") or doc.code,
        mime_type=file_meta.get("mimeType"),
        parent_id=(file_meta.get("parents") or [None])[0],
        web_view_link=file_meta.get("webViewLink"),
        md5_checksum=file_meta.get("md5Checksum"),
        size_bytes=int(size) if size not in (None, "") else None,
        source="revision_publish", linked_by_id=user.id, active=True,
        note=f"Publicação controlada de {doc.code} Rev.{rev.revision}; aprovação por {user.name}",
    ))


def _publish_with_drive(db: Session, rev: DocumentRevision, approver: User) -> None:
    """Upload antes da troca de vigência. Em caso de falha a revisão fica pendente.

    Não há API distribuída transacional entre Drive e SQLite. Por isso, cada etapa
    verifica o resultado, registra a mudança e tenta compensar uploads novos em
    falhas subsequentes, sem nunca apagar o acervo legado.
    """
    doc = rev.document
    org = approver.organization
    if pending_drive.is_pending_ref(rev.file_path):
        return pending_drive.publish_pending(db, rev, approver)
    file_path = _valid_revision_file(rev.file_path)
    if not (org.google_oauth_token and org.cloud_drive_id):
        # Clientes sem repositório conectado continuam com publicação local.
        publish_revision(db, rev, approver)
        log(db, org.id, approver.id, "Revisão publicada em armazenamento local", "revision", rev.id,
            f"{doc.code} Rev.{rev.revision} (sem Google Drive configurado)")
        return

    structure = _cloud_structure(org)
    target_key = _target_folder_key(doc)
    folder_id = structure.get(target_key) or structure.get("01_DOCUMENTOS_VIGENTES")
    archive_root = structure.get("04_OBSOLETOS")
    if not folder_id or not archive_root:
        raise HTTPException(409, "O mapeamento de pastas do Google Drive está incompleto. Use 'Criar / Verificar estrutura' antes de publicar.")

    prev_link = _active_drive_link(db, doc)
    if prev_link and prev_link.revision_id not in (None, doc.current_revision_id):
        raise HTTPException(409, "O arquivo vigente está associado a outra revisão. Corrija o vínculo antes de publicar.")

    new_file_id = None
    previous_moved = None
    service = None
    try:
        creds, service = google_service_for_org(org)
        official_name = f"{safe_name(doc.code)}_Rev{safe_name(rev.revision)}_{safe_name(file_path.name)}"
        mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        with file_path.open("rb") as file_stream:
            uploaded = google_upload_drive_file(service, org.cloud_drive_id, folder_id, official_name, file_stream, mime)
        new_file_id = uploaded["id"]
        if not new_file_id or folder_id not in (uploaded.get("parents") or []):
            raise RuntimeError("O Google Drive não confirmou o arquivo dentro da pasta oficial esperada.")

        # Só arquiva o objeto físico antigo quando ele está de fato na pasta
        # oficial deste cadastro, sem ser usado como arquivo vigente de outro.
        if prev_link and prev_link.provider == "google_drive" and prev_link.provider_file_id != new_file_id:
            shared = db.query(DocumentFileLink).filter(
                DocumentFileLink.org_id == doc.org_id,
                DocumentFileLink.provider_file_id == prev_link.provider_file_id,
                DocumentFileLink.document_id != doc.id,
                DocumentFileLink.active == True,
            ).first()
            old_meta = google_get_drive_file(service, prev_link.provider_file_id)
            old_parents = old_meta.get("parents") or []
            if not shared and folder_id in old_parents:
                archive_id = google_ensure_folder(service, archive_root, safe_name(doc.code), org.cloud_drive_id)
                google_move_drive_file(service, prev_link.provider_file_id, folder_id, archive_id)
                previous_moved = (prev_link.provider_file_id, archive_id, folder_id)
                prev_link.parent_id = archive_id
                log(db, org.id, approver.id, "Versão anterior arquivada no Drive", "document", doc.id,
                    f"{doc.code} | {prev_link.file_name} → 04_OBSOLETOS")
            else:
                log(db, org.id, approver.id, "Versão anterior preservada sem mover", "document", doc.id,
                    "Arquivo em pasta distinta ou utilizado por outro cadastro; preservado no local original.")

        _save_published_drive_link(db, doc, rev, approver, uploaded)
        publish_revision(db, rev, approver)
        persist_google_credentials(org, creds)
        log(db, org.id, approver.id, "Arquivo oficial publicado no Google Drive", "revision", rev.id,
            f"{doc.code} Rev.{rev.revision}; arquivo Drive {new_file_id}")
        db.commit()
    except Exception as exc:
        db.rollback()
        # Compensação segura: somente a cópia recém-criada; nunca um documento
        # original da empresa. Um erro na compensação é reportado explicitamente.
        problems = []
        if service is not None and previous_moved:
            try:
                google_move_drive_file(service, *previous_moved)
            except Exception as rollback_exc:
                problems.append(f"Não foi possível devolver o arquivo anterior à pasta vigente: {rollback_exc}")
        if service is not None and new_file_id:
            try:
                google_trash_drive_file(service, new_file_id)
            except Exception as rollback_exc:
                problems.append(f"Cópia nova {new_file_id} permaneceu no Drive: {rollback_exc}")
        description = f"Não foi possível concluir a publicação no Google Drive: {exc}. A revisão permanece pendente."
        if problems:
            description += " Verificação manual necessária: " + "; ".join(problems)
        raise HTTPException(status_code=502, detail=description) from exc


@app.post("/documents/{doc_id}/revision")
def revision_create(
    doc_id:int,request:Request,revision:str=Form(...),change_summary:str=Form(""),requires_ack:bool=Form(False),requires_training:bool=Form(False),requirements_mode:str=Form(""),effective_date:str=Form(""),file:UploadFile|None=File(None),
    db:Session=Depends(get_db),user:User=Depends(require_user)
):
    document_management_only(db, user); doc=db.get(Document,doc_id)
    if not doc or doc.org_id!=user.org_id: raise HTTPException(404)
    if doc.status != "active": raise HTTPException(409, "Documento cancelado não admite novas revisões. Mantenha o cadastro e seu histórico.")
    if doc.external: raise HTTPException(400, "Documentos externos seguem fluxo próprio de edição/verificação.")
    revision=revision.strip()
    if not revision or len(revision) > 30: raise HTTPException(400, "Identificação de revisão inválida.")
    if any(r.revision.casefold() == revision.casefold() for r in doc.revisions):
        raise HTTPException(409, "Esta revisão já está cadastrada neste documento.")
    if any(r.status in ("draft", "pending") for r in doc.revisions):
        raise HTTPException(409, "Existe uma revisão em andamento. Conclua-a antes de criar outra.")
    if requirements_mode:
        modes={"none":(False,False),"ack":(True,False),"training":(False,True),"both":(True,True)}
        if requirements_mode not in modes:
            raise HTTPException(400, "Ação de ciência/treinamento inválida")
        requires_ack,requires_training=modes[requirements_mode]
    if has_individual_distribution(doc):
        current = db.get(DocumentRevision,doc.current_revision_id) if doc.current_revision_id else None
        requires_ack,requires_training = inherited_distribution_flags(doc,current)
    rev=DocumentRevision(document_id=doc.id,revision=revision.strip(),change_summary=change_summary.strip(),created_by_id=user.id,requires_ack=requires_ack,requires_training=requires_training,effective_date=date.fromisoformat(effective_date) if effective_date else None,status="draft")
    db.add(rev); db.flush()
    if file and file.filename:
        try:
            pending_drive.upload_revision(db, rev, user, file)
        except HTTPException:
            db.rollback()
            raise
        except Exception as exc:
            db.rollback()
            raise HTTPException(502, "Não foi possível armazenar a revisão no Drive; nenhum rascunho foi registrado.") from exc
    log(db,user.org_id,user.id,"Revisão criada como rascunho","revision",rev.id,f"{doc.code} Rev.{rev.revision}")
    db.commit(); return RedirectResponse(f"/documents/{doc.id}",status_code=303)

@app.post("/revisions/{rev_id}/file")
def revision_attach_file(rev_id: int, request: Request, file: UploadFile = File(...),
                         db: Session = Depends(get_db), user: User = Depends(require_user)):
    document_management_only(db, user)
    rev = db.get(DocumentRevision, rev_id)
    if not rev or rev.document.org_id != user.org_id: raise HTTPException(404)
    if rev.document.status != "active": raise HTTPException(409, "Documento cancelado.")
    if rev.status != "draft": raise HTTPException(409, "Arquivo de revisão só pode ser substituído enquanto o documento está em rascunho.")
    if rev.created_by_id != user.id and user.role != "master":
        raise HTTPException(403, "Somente o elaborador ou Master pode substituir o arquivo do rascunho.")
    if not file.filename or Path(file.filename).suffix.lower() not in _REVISION_ALLOWED_EXT:
        raise HTTPException(400, "Escolha um PDF ou arquivo Word/Excel/LibreOffice válido.")
    try:
        pending_drive.upload_revision(db, rev, user, file)
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(502, "Não foi possível atualizar o arquivo no Drive; o rascunho anterior foi preservado.") from exc
    db.commit()
    return RedirectResponse(f"/documents/{rev.document_id}", status_code=303)


def _eligible_revision_approvers(db: Session, rev: DocumentRevision) -> list[User]:
    """Gestores ativos da mesma organização com permissão efetiva de gestão.

    Não inclui o elaborador, usuários inativos ou removidos.
    """
    peers = db.query(User).filter(
        User.org_id == rev.document.org_id,
        User.role.in_(("master", "manager")),
        User.active == True,
        User.deleted_at == None,
        User.id != rev.created_by_id,
    ).order_by(User.name).all()
    return [u for u in peers if user_has_module(db, u, "documents", manage=True)]


def _choose_revision_approver(db: Session, rev: DocumentRevision, approver_id: int) -> User:
    eligible = {u.id: u for u in _eligible_revision_approvers(db, rev)}
    if not eligible:
        raise HTTPException(409, "Não há outro aprovador autorizado na empresa. Cadastre ou habilite um Master/Gestor diferente do elaborador.")
    approver = eligible.get(approver_id)
    if not approver:
        raise HTTPException(400, "Escolha um aprovador ativo da própria empresa, distinto do elaborador e com acesso de gestão.")
    return approver


@app.post("/revisions/{rev_id}/submit")
def revision_submit(rev_id:int,request:Request,approver_id:int=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db, user); rev=db.get(DocumentRevision,rev_id)
    if not rev or rev.document.org_id!=user.org_id: raise HTTPException(404)
    if rev.document.status != "active": raise HTTPException(409, "Documento cancelado.")
    if rev.status != "draft": raise HTTPException(400,"Somente revisões em rascunho podem ser enviadas para aprovação.")
    if rev.created_by_id != user.id and user.role != "master":
        raise HTTPException(403, "Somente o elaborador ou Master pode encaminhar o rascunho para aprovação.")
    pending_drive.ensure_revision_ready(db, rev, user)
    approver = _choose_revision_approver(db, rev, approver_id)
    rev.assigned_approver_id = approver.id
    rev.status = "pending"
    log(db,user.org_id,user.id,"Revisão enviada para aprovação","revision",rev.id,
        f"{rev.document.code} Rev.{rev.revision} → {approver.name} ({approver.email})")
    db.commit(); return RedirectResponse(f"/documents/{rev.document_id}?sent=1",status_code=303)

@app.post("/revisions/{rev_id}/assign-approver")
def revision_assign_approver(rev_id:int,request:Request,approver_id:int=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
    """Recuperação de pendentes legados e eventual redistribuição auditável."""
    document_management_only(db,user)
    rev=db.get(DocumentRevision,rev_id)
    if not rev or rev.document.org_id != user.org_id: raise HTTPException(404)
    if rev.document.status != "active" or rev.status != "pending":
        raise HTTPException(409,"Somente revisões aguardando aprovação podem ter o aprovador alterado.")
    if user.role != "master" and rev.created_by_id != user.id:
        raise HTTPException(403,"A designação é permitida ao elaborador ou Master da empresa.")
    approver = _choose_revision_approver(db, rev, approver_id)
    old = rev.assigned_approver.name if rev.assigned_approver else "não designado"
    rev.assigned_approver_id=approver.id
    log(db,user.org_id,user.id,"Aprovador designado/alterado","revision",rev.id,
        f"{rev.document.code} Rev.{rev.revision}: {old} → {approver.name} ({approver.email})")
    db.commit()
    return RedirectResponse(f"/documents/{rev.document_id}?assigned=1",status_code=303)

@app.post("/revisions/{rev_id}/publish")
def revision_publish(rev_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db, user); rev=db.get(DocumentRevision,rev_id)
    if not rev or rev.document.org_id!=user.org_id: raise HTTPException(404)
    if rev.document.status != "active": raise HTTPException(409, "Documento cancelado.")
    if rev.status != "pending": raise HTTPException(400,"A revisão deve estar em aprovação antes de ser publicada.")
    if rev.created_by_id == user.id:
        raise HTTPException(403, "O responsável pela elaboração não pode aprovar a própria revisão. Encaminhe a outro aprovador autorizado.")
    if rev.assigned_approver_id is None:
        raise HTTPException(409, "Esta revisão ainda não possui um aprovador designado. Solicite ao elaborador ou Master que indique o responsável.")
    if rev.assigned_approver_id != user.id:
        raise HTTPException(403, "A aprovação foi atribuída a outro responsável. Consulte o documento para identificar o destinatário.")
    if rev.effective_date and rev.effective_date > date.today():
        raise HTTPException(409, "A vigência informada é futura. Aguarde a data prevista ou corrija o planejamento antes de publicar.")
    pending_drive.ensure_revision_ready(db, rev, user)
    _publish_with_drive(db, rev, user)
    log(db,user.org_id,user.id,"Revisão aprovada e publicada","revision",rev.id,f"{rev.document.code} Rev.{rev.revision}")
    db.commit(); return RedirectResponse(f"/documents/{rev.document_id}?published=1",status_code=303)

@app.get("/revisions/{rev_id}/archive-file")
def revision_archived_drive_file(rev_id: int, request: Request, db: Session = Depends(get_db),
                                 user: User = Depends(require_user)):
    """Consulta auditável do arquivo histórico; nunca disponibiliza obsoletos ao técnico."""
    rev = db.get(DocumentRevision, rev_id)
    if not rev or rev.document.org_id != user.org_id: raise HTTPException(404)
    if user.role not in ("master", "manager", "auditor") or not user_has_module(db, user, "documents"):
        raise HTTPException(403, "Histórico documental reservado à gestão e auditoria.")
    link = db.query(DocumentFileLink).filter_by(
        org_id=user.org_id, document_id=rev.document_id, revision_id=rev.id, provider="google_drive"
    ).order_by(DocumentFileLink.linked_at.desc()).first()
    if not link: raise HTTPException(404, "Não há cópia do arquivo desta revisão no Google Drive.")
    try:
        creds, service = google_service_for_org(user.organization)
        content, content_type = google_download_drive_file(service, link.provider_file_id, link.mime_type)
        persist_google_credentials(user.organization, creds)
        log(db, user.org_id, user.id, "Arquivo histórico consultado", "revision", rev.id,
            f"{rev.document.code} Rev.{rev.revision}")
        db.commit()
    except Exception as exc:
        db.rollback()
        raise HTTPException(502, f"Não foi possível consultar o arquivo histórico: {exc}") from exc
    headers = {"Content-Disposition": f'attachment; filename="{safe_download_name(link.file_name)}"'}
    return StreamingResponse(io.BytesIO(content), media_type=content_type, headers=headers)


@app.get("/revisions/{rev_id}/file")
def revision_file(rev_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    rev=db.get(DocumentRevision,rev_id)
    if not rev or rev.document.org_id != user.org_id or not user_can_access_document(db,user,rev.document):
        raise HTTPException(404)
    if not user_has_module(db, user, 'documents', manage=True) or user.role not in ('master','manager'):
        if rev.document.status != 'active' or rev.document.current_revision_id != rev.id or rev.status != 'published':
            raise HTTPException(403, 'Somente a revisão vigente está disponível.')
        return RedirectResponse(f'/documents/{rev.document_id}/official-file', status_code=303)
    if pending_drive.is_pending_ref(rev.file_path):
        if rev.status in ('draft','pending') or user.role in ('master','manager','auditor'):
            return pending_drive.deliver(db, rev, user, preview_pdf=(request.query_params.get("preview") == "1"))
    if not rev.file_path or not Path(rev.file_path).is_file(): raise HTTPException(404,'Arquivo não disponível')
    return FileResponse(rev.file_path,filename=Path(rev.file_path).name,
                        headers=_RESTRICTED_HEADERS)

@app.get("/my-documents", response_class=HTMLResponse)
def my_documents(request:Request,q:str="",filter:str="",db:Session=Depends(get_db),user:User=Depends(require_user)):
    # As tarefas da pessoa são distintas: ciência pode ser confirmada por ela;
    # treinamento depende de registro da gestão. A consulta preserva os grupos,
    # o vínculo da pessoa e o isolamento por laboratório.
    if filter not in ("", "pending", "ack", "training"):
        filter = ""
    docs=db.query(Document).filter_by(org_id=user.org_id,status="active").order_by(Document.code).all()
    docs=[d for d in docs if user_can_access_document(db,user,d)]
    if q.strip():
        term=q.strip().casefold()
        docs=[d for d in docs if term in d.code.casefold() or term in d.title.casefold()]
    rows=[]
    pending_ack_count = pending_training_count = ack_waiting_file_count = 0
    for d in docs:
        rev=db.get(DocumentRevision,d.current_revision_id) if d.current_revision_id else None
        ack=None; training=None
        if rev:
            ack=db.query(Acknowledgement).filter_by(revision_id=rev.id,user_id=user.id).first()
            training=db.query(TrainingRequirement).filter_by(revision_id=rev.id,user_id=user.id).first()
        official_link = _active_drive_link(db, d)
        action = _document_action(d, rev, official_link, user)
        file_available = (action != 'none') and bool(official_link or (rev and rev.file_path and Path(rev.file_path).is_file()))
        published = bool(rev and rev.status == 'published')
        ack_pending = bool(published and rev.requires_ack and ack and ack.status == 'pending')
        training_pending = bool(published and rev.requires_training and training and training.status == 'pending')
        if ack_pending:
            pending_ack_count += 1
            if not file_available:
                ack_waiting_file_count += 1
        if training_pending:
            pending_training_count += 1
        if filter == 'pending' and not (ack_pending or training_pending):
            continue
        if filter == 'ack' and not ack_pending:
            continue
        if filter == 'training' and not training_pending:
            continue
        rows.append((d,rev,ack,training,file_available,action))
    return render('my_documents.html',ctx(request,db,rows=rows,q=q,filter=filter,
        pending_ack_count=pending_ack_count,
        pending_training_count=pending_training_count,
        ack_waiting_file_count=ack_waiting_file_count))


def _validate_personal_ack(db, user, ack_id):
    ack = db.get(Acknowledgement, ack_id)
    if not ack or ack.user_id != user.id or ack.revision.document.org_id != user.org_id:
        raise HTTPException(404, "Ciência não encontrada")
    rev = ack.revision; doc = rev.document
    if (ack.status != "pending" or rev.status != "published" or not rev.requires_ack
            or doc.status != "active" or doc.current_revision_id != rev.id
            or not user_can_access_document(db, user, doc)):
        raise HTTPException(409, "Há ciência que não está mais pendente para revisão vigente e aplicável. Atualize a lista.")
    link = _active_drive_link(db, doc)
    if (_document_action(doc, rev, link, user) == 'none' or
            not (link or (rev.file_path and Path(rev.file_path).is_file()))):
        raise HTTPException(409, "O arquivo oficial precisa estar disponível antes de registrar ciência")
    return ack


def _register_personal_acks(db, user, ids):
    # Validar o lote inteiro antes da primeira escrita. Cada ciência continua individual.
    rows = [_validate_personal_ack(db, user, aid) for aid in ids]
    stamp = datetime.utcnow()
    try:
        for ack in rows:
            changed = db.query(Acknowledgement).filter_by(id=ack.id,user_id=user.id,status='pending').update(
                {'status':'done','acknowledged_at':stamp}, synchronize_session=False)
            if changed != 1:
                raise HTTPException(409, 'Ciência alterada durante a operação. Nenhuma confirmação do lote foi salva.')
            log(db,user.org_id,user.id,'Ciência registrada','acknowledgement',ack.id,
                f'{ack.revision.document.code} Rev.{ack.revision.revision}')
        db.commit()
    except Exception:
        db.rollback()
        raise


@app.post('/ack/batch')
def acknowledge_batch(request:Request,ack_ids:list[int]=Form([]),confirmed:bool=Form(False),
                      db:Session=Depends(get_db),user:User=Depends(require_user)):
    if not user_has_module(db,user,'documents') or request.session.get('impersonating'):
        raise HTTPException(403,'Somente o próprio usuário pode confirmar ciência.')
    if not confirmed or not 1 <= len(ack_ids) <= 500 or len(set(ack_ids)) != len(ack_ids):
        raise HTTPException(400,'Selecione de 1 a 500 documentos distintos e confirme a ciência das revisões selecionadas.')
    _register_personal_acks(db,user,ack_ids)
    return RedirectResponse(f'/my-documents?filter=ack&ack=ok&batch={len(ack_ids)}',status_code=303)


@app.post("/ack/{ack_id}")
def acknowledge(ack_id:int,request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    if not user_has_module(db,user,'documents') or request.session.get('impersonating'):
        raise HTTPException(403,'Somente o próprio usuário pode confirmar ciência.')
    _register_personal_acks(db,user,[ack_id])
    return RedirectResponse("/my-documents?filter=pending&ack=ok",status_code=303)

@app.get("/pending", response_class=HTMLResponse)
def pending(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db,user)
    acks=_current_document_pending_acks(db,user.org_id).order_by(Acknowledgement.assigned_at).all()
    trainings=_current_document_pending_trainings(db,user.org_id).order_by(TrainingRequirement.assigned_at).all()
    can_manage_trainings = (user.role in ('master','manager') and
                            user_has_module(db,user,'personnel',manage=True))
    return render("pending.html",ctx(request,db,acks=acks,trainings=trainings,
                                     can_manage_trainings=can_manage_trainings))

@app.post("/training/{tid}/complete")
def training_complete(tid:int,request:Request,evidence:str=Form(""),
    db:Session=Depends(get_db),user:User=Depends(require_user)):
    # Rota legada: nao realiza mais baixa de treinamentos fora da Central.
    management_only(user)
    if not user_has_module(db,user,'documents',manage=True):raise HTTPException(403)
    row=(db.query(TrainingRequirement).join(DocumentRevision,TrainingRequirement.revision_id==DocumentRevision.id)
         .join(Document,DocumentRevision.document_id==Document.id).filter(
             TrainingRequirement.id==tid,Document.org_id==user.org_id,
             TrainingRequirement.status=='pending').first())
    if not row:raise HTTPException(404)
    return RedirectResponse(f'/trainings/new?requirement_id={tid}',status_code=303)

@app.get('/module/documents/copies', response_class=HTMLResponse)
def controlled_copies_center(
    request: Request, doc_id: int = 0, view: str = 'inicio',
    db: Session = Depends(get_db), user: User = Depends(require_user)
):
    document_management_only(db, user)
    if view not in ('inicio', 'emitir', 'pendentes', 'ativas', 'historico'):
        view = 'inicio'
    if request.query_params.get('issued') and view == 'inicio':
        view = 'emitir'
    documents = db.query(Document).filter_by(org_id=user.org_id, status='active').order_by(Document.code).all()
    eligible = []
    for d in documents:
        if not d.current_revision_id: continue
        rev = db.get(DocumentRevision, d.current_revision_id)
        if not rev or rev.status != 'published': continue
        link = _active_drive_link(db, d)
        name = link.file_name if link else (Path(rev.file_path).name if rev.file_path else '')
        if name.lower().endswith('.pdf') and (link or (rev.file_path and Path(rev.file_path).is_file())):
            eligible.append(d)
    all_copies = (db.query(ControlledCopy).join(DocumentRevision,
        ControlledCopy.revision_id == DocumentRevision.id)
        .join(Document, DocumentRevision.document_id == Document.id)
        .filter(ControlledCopy.org_id == user.org_id, Document.org_id == user.org_id)
        .order_by(ControlledCopy.issued_at.desc()).all())
    pending = [c for c in all_copies if c.status == 'open' and
               (c.revision.document.status != 'active' or
                c.revision.document.current_revision_id != c.revision_id)]
    current = [c for c in all_copies if c.status == 'open' and
               c.revision.document.status == 'active' and
               c.revision.document.current_revision_id == c.revision_id]
    closed = [c for c in all_copies if c.status != 'open']
    displayed = (pending if view == 'pendentes' else
                 current if view == 'ativas' else
                 all_copies if view == 'historico' else [])
    return render('controlled_copies.html', ctx(
        request, db, documents=eligible, copies=displayed,
        all_count=len(all_copies), pending_count=len(pending), current_count=len(current),
        closed_count=len(closed), view=view, selected_doc_id=doc_id,
        issued=request.query_params.get('issued'),
        returned=request.query_params.get('returned') == '1'
    ))


@app.post('/module/documents/copies')
def controlled_copies_issue(
    request: Request, doc_id: int = Form(...), recipient: str = Form(...), location: str = Form(''),
    db: Session = Depends(get_db), user: User = Depends(require_user)
):
    document_management_only(db, user)
    doc = db.get(Document, doc_id)
    if not doc or doc.org_id != user.org_id or not doc.current_revision_id or doc.status != 'active':
        raise HTTPException(404)
    rev = db.get(DocumentRevision, doc.current_revision_id)
    if not rev or rev.status != 'published':
        raise HTTPException(409, 'Não existe revisão publicada para emissão da cópia.')
    if not _official_source(db, user, doc.id)[5]:
        raise HTTPException(409, 'Cópia física controlada disponível somente para PDF oficial.')
    name = recipient.strip()[:200]
    if not name: raise HTTPException(400, 'Informe o destinatário ou responsável pela cópia.')
    count = db.query(ControlledCopy).join(DocumentRevision).filter(DocumentRevision.document_id == doc.id).count() + 1
    copy = ControlledCopy(org_id=user.org_id, revision_id=doc.current_revision_id,
                          copy_number=f'{count:03d}', recipient=name, location=location.strip()[:300])
    db.add(copy); db.flush()
    log(db, user.org_id, user.id, 'Cópia física controlada registrada', 'controlled_copy', copy.id,
        f'{doc.code} Rev.{rev.revision}; cópia {copy.copy_number}; destinatário {name}')
    db.commit()
    return RedirectResponse(f'/module/documents/copies?view=emitir&issued={copy.id}', status_code=303)


@app.post("/documents/{doc_id}/copy")
def controlled_copy(doc_id:int,request:Request,recipient:str=Form(...),location:str=Form(""),db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db,user); doc=db.get(Document,doc_id)
    if not doc or doc.org_id!=user.org_id or not doc.current_revision_id: raise HTTPException(404)
    if not _official_source(db, user, doc.id)[5]: raise HTTPException(409, 'Cópia impressa somente para documento oficial PDF.')
    count=db.query(ControlledCopy).join(DocumentRevision).filter(DocumentRevision.document_id==doc.id).count()+1
    copy=ControlledCopy(org_id=user.org_id,revision_id=doc.current_revision_id,copy_number=f"{count:03d}",recipient=recipient.strip(),location=location.strip())
    db.add(copy); db.flush(); log(db,user.org_id,user.id,"Cópia controlada emitida","controlled_copy",copy.id,f"{doc.code} cópia {copy.copy_number} para {copy.recipient}"); db.commit()
    return RedirectResponse(f"/documents/{doc.id}",status_code=303)

@app.post("/copies/{copy_id}/return")
def controlled_copy_return(copy_id:int,request:Request,disposition:str=Form("Destruída"),db:Session=Depends(get_db),user:User=Depends(require_user)):
    document_management_only(db,user); c=db.get(ControlledCopy,copy_id)
    if not c or c.org_id!=user.org_id: raise HTTPException(404)
    if c.status != 'open': raise HTTPException(409, 'Esta copia ja teve seu recolhimento registrado.')
    if disposition not in ('Destruída', 'Arquivada sob controle', 'Substituída'):
        raise HTTPException(400, 'Destino da copia invalido.')
    c.status="closed"; c.returned_at=datetime.utcnow(); c.disposition=disposition
    log(db,user.org_id,user.id,"Cópia controlada recolhida","controlled_copy",c.id,f"{c.copy_number} - {c.disposition}"); db.commit()
    return RedirectResponse("/module/documents/copies?view=pendentes&returned=1",status_code=303)

@app.get("/external")
def external_list(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    # Link historico preservado: referencias externas agora usam a lista unificada.
    return RedirectResponse("/documents?doc_type=Externo", status_code=303)

@app.post("/external/{doc_id}/verify")
def external_verify(
    doc_id:int,request:Request,edition:str=Form(""),next_verification:str=Form(""),
    impact_assessment:str=Form(""),source_url:str|None=Form(None),
    db:Session=Depends(get_db),user:User=Depends(require_user)
):
    return process_external_verify(doc_id, request, edition, next_verification,
                                   impact_assessment, source_url, db, user)

# SGQIA_EXTERNAL_DOCS_09859: registro isolado de upload externo (sem novas tabelas)
register_external_routes(app)
external_workflow_09866.register_external_workflow_routes(app)

@app.get("/audit",response_class=HTMLResponse)
def audit(request:Request,entity_type:str="",entity_id:int|None=None,db:Session=Depends(get_db),user:User=Depends(require_user)):
    if user.role not in ("master","manager","auditor"): raise HTTPException(403)
    query=db.query(AuditLog).filter_by(org_id=user.org_id)
    if entity_type:query=query.filter_by(entity_type=entity_type)
    if entity_id is not None:query=query.filter_by(entity_id=entity_id)
    logs=query.order_by(AuditLog.created_at.desc(),AuditLog.id.desc()).limit(300).all()
    return render("audit.html",ctx(request,db,logs=logs,entity_type=entity_type,entity_id=entity_id))

@app.get("/settings",response_class=HTMLResponse)
def settings_get(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    org_modules=ensure_org_modules(db,user.org_id)
    # O Master do cliente vê somente módulos disponíveis para operação.
    # Roadmap e recursos ainda não implementados pertencem ao Super Master.
    available_modules = [m for m in MODULE_CATALOG if m["implemented"]]
    return render("settings.html",ctx(request,db,org_modules=org_modules,module_catalog=available_modules))

@app.post("/settings")
def settings_post(request:Request,name:str=Form(...),db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    org=user.organization; org.name=name.strip()
    log(db,user.org_id,user.id,"Nome do cliente atualizado","organization",org.id,org.name)
    db.commit(); return RedirectResponse("/settings",status_code=303)

@app.post("/settings/modules")
async def settings_modules_batch(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user);admin=current_platform_admin(request,db)
    if not admin:raise HTTPException(403,'A habilitação comercial é reservada ao Super Master')
    changes=await parse_commercial_modules(request);rows=ensure_org_modules(db,user.org_id)
    for key,enabled in changes.items():
        row=rows[key]
        if row.enabled==enabled:continue
        row.enabled=enabled
        detail=f'{key}: {"habilitado" if enabled else "desabilitado"}'
        log(db,user.org_id,None,'Módulo do cliente atualizado pelo SGQIA','organization_module',row.id,detail)
        platform_log(db,admin,'Módulo comercial atualizado',user.org_id,details=detail)
    db.commit()
    return RedirectResponse('/settings?modules_saved=1#modules',303)

@app.post("/settings/modules/{module_key}")
def settings_module_toggle(module_key:str,request:Request,enabled:bool=Form(False),db:Session=Depends(get_db),user:User=Depends(require_user)):
    master_only(user)
    admin=current_platform_admin(request,db)
    if not admin:
        raise HTTPException(403,"A habilitação comercial de módulos é controlada pelo Super Master do SGQIA")
    meta=module_meta(module_key)
    if not meta: raise HTTPException(404)
    if not meta["implemented"] and enabled:
        raise HTTPException(400,"Este módulo ainda está em desenvolvimento")
    rows=ensure_org_modules(db,user.org_id); row=rows[module_key]; row.enabled=bool(enabled)
    log(db,user.org_id,None,"Módulo do cliente atualizado pelo SGQIA","organization_module",row.id,f"{module_key}: {'habilitado' if row.enabled else 'desabilitado'}")
    platform_log(db,admin,"Módulo comercial atualizado",user.org_id,details=f"{module_key}: {'habilitado' if row.enabled else 'desabilitado'}")
    db.commit(); return RedirectResponse("/settings#modules",status_code=303)

@app.get("/branding/logo")
def branding_logo(request:Request,db:Session=Depends(get_db),user:User=Depends(require_user)):
    p=brand_file(user.org_id,user.organization.logo_path)
    if not p: raise HTTPException(404)
    return FileResponse(str(p),media_type='image/png' if p.suffix.lower()=='.png' else None)



@app.post("/documents/{doc_id}/review")
def document_review(doc_id:int, request:Request, outcome:str=Form(...), next_review_date:str=Form(""), notes:str=Form(""), db:Session=Depends(get_db), user:User=Depends(require_user)):
    document_management_only(db, user); doc=db.get(Document,doc_id)
    if not doc or doc.org_id!=user.org_id: raise HTTPException(404)
    register_analysis(db, doc, user, outcome, parse_optional_date(next_review_date), notes)
    db.commit(); return RedirectResponse(f"/documents/{doc.id}#document-actions",status_code=303)

@app.get("/export/documents.csv")
def export_documents_csv(request:Request, db:Session=Depends(get_db), user:User=Depends(require_user)):
    if user.role not in ("master","manager","auditor"): raise HTTPException(403)
    output=io.StringIO(); w=csv.writer(output,delimiter=';')
    w.writerow(["Código","Título","Tipo","Área","Situação","Revisão vigente","Data de vigência","Próxima análise","Distribuição"])
    docs=db.query(Document).filter_by(org_id=user.org_id).order_by(Document.code).all()
    for d in docs:
        rev=db.get(DocumentRevision,d.current_revision_id) if d.current_revision_id else None
        dist=[]
        for a in d.assignments:
            dist.append(("Grupo: "+a.group.name) if a.group else ("Usuário: "+a.user.name))
        w.writerow([d.code,d.title,d.doc_type,d.area or "",d.status,rev.revision if rev else "",rev.effective_date.isoformat() if rev and rev.effective_date else "",d.analysis_due.isoformat() if d.analysis_due else ""," | ".join(dist)])
    log(db,user.org_id,user.id,"Lista mestra exportada","report",None,"CSV de documentos")
    db.commit()
    data='\ufeff'+output.getvalue()
    return StreamingResponse(iter([data.encode('utf-8')]),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename="lista_mestra_documentos.csv"'})

@app.get("/export/audit.csv")
def export_audit_csv(request:Request, db:Session=Depends(get_db), user:User=Depends(require_user)):
    if user.role not in ("master","manager","auditor"): raise HTTPException(403)
    output=io.StringIO(); w=csv.writer(output,delimiter=';')
    w.writerow(["Data/hora","Usuário","Ação","Entidade","ID","Detalhes"])
    logs=db.query(AuditLog).filter_by(org_id=user.org_id).order_by(AuditLog.created_at.desc()).all()
    for l in logs:
        w.writerow([l.created_at.isoformat(sep=' ',timespec='seconds'),l.user.name if l.user else 'Sistema',l.action,l.entity_type or '',l.entity_id or '',l.details or ''])
    data='\ufeff'+output.getvalue()
    return StreamingResponse(iter([data.encode('utf-8')]),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':'attachment; filename="historico_auditoria.csv"'})

@app.get("/backup")
def backup_download(request:Request, db:Session=Depends(get_db), user:User=Depends(require_user)):
    """Exportação de contingência limitada ao cliente conectado.

    Não entrega o SQLite bruto porque o banco é multiempresa e contém dados de
    outros clientes e da administração global.
    """
    master_only(user)
    org=user.organization
    tempdir=Path(tempfile.mkdtemp(prefix='sgq_client_backup_'))
    zip_path=tempdir/f"backup_cliente_{org.slug}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"

    users=db.query(User).filter(User.org_id==org.id).all()
    docs=db.query(Document).filter(Document.org_id==org.id).all()
    logs=db.query(AuditLog).filter(AuditLog.org_id==org.id).order_by(AuditLog.created_at).all()
    modules=ensure_org_modules(db,org.id)
    payload={
        "format":"DankeN SGQ client contingency export",
        "version":"0.6.2",  # versão do formato legado
        "app_version":app.version,
        "export_scope":"partial_client_contingency",
        "generated_at":datetime.utcnow().isoformat(),
        "organization":{"id":org.id,"name":org.name,"slug":org.slug},
        "modules":{k:{"enabled":bool(v.enabled)} for k,v in modules.items()},
        "users":[{
            "id":u.id,"name":u.name,"email":u.email,"role":u.role,"active":u.active,
            "deleted_at":u.deleted_at.isoformat() if u.deleted_at else None,
            "groups":[g.name for g in u.groups],
        } for u in users],
        "documents":[],
        "audit":[{
            "created_at":l.created_at.isoformat(),"user_id":l.user_id,"action":l.action,
            "entity_type":l.entity_type,"entity_id":l.entity_id,"details":l.details,
        } for l in logs],
    }
    for d in docs:
        payload["documents"].append({
            "id":d.id,"code":d.code,"title":d.title,"doc_type":d.doc_type,"area":d.area,
            "status":d.status,"review_interval_months":d.review_interval_months,
            "next_review_date":d.next_review_date.isoformat() if d.next_review_date else None,
            "analysis_due":d.analysis_due.isoformat() if d.analysis_due else None,
            "current_revision_id":d.current_revision_id,
            "assignments":[{
                "user":a.user.email if a.user else None,"group":a.group.name if a.group else None,
                "access_level":a.access_level,
            } for a in d.assignments],
            "revisions":[{
                "id":r.id,"revision":r.revision,"status":r.status,"file_path":r.file_path,
                "change_summary":r.change_summary,"created_by_id":r.created_by_id,"approved_by_id":r.approved_by_id,
                "created_at":r.created_at.isoformat(),"approval_date":r.approval_date.isoformat() if r.approval_date else None,
                "effective_date":r.effective_date.isoformat() if r.effective_date else None,
                "requires_ack":r.requires_ack,"requires_training":r.requires_training,
            } for r in d.revisions],
            "external":({
                "issuing_body":d.external.issuing_body,"source_url":d.external.source_url,"edition":d.external.edition,
                "last_verified":d.external.last_verified.isoformat() if d.external.last_verified else None,
                "next_verification":d.external.next_verification.isoformat() if d.external.next_verification else None,
                "impact_assessment":d.external.impact_assessment,
            } if d.external else None),
        })
    with zipfile.ZipFile(zip_path,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('manifest.json',json.dumps(payload,ensure_ascii=False,indent=2))
        org_storage=Path(os.getenv('STORAGE_ROOT','./storage')).resolve()/str(org.id)
        if org_storage.exists():
            for fp in org_storage.rglob('*'):
                if fp.is_file(): z.write(fp,arcname=str(Path('storage')/str(org.id)/fp.relative_to(org_storage)))
        z.writestr('LEIA-ME.txt','Exportação de contingência do cliente. Não contém senhas, hashes, tokens OAuth, credenciais globais nem dados de outros clientes. Exportação parcial: inclui cadastros de usuários, documentos, histórico documental e arquivos locais do cliente. Não contém todas as tabelas dos módulos nem garante a inclusão de arquivos no Google Drive. Não é um backup integral restaurável.')
    log(db,user.org_id,user.id,"Pacote de contingência do cliente gerado","backup",None,zip_path.name); db.commit()
    return FileResponse(zip_path,filename=zip_path.name,media_type='application/zip',
                        background=BackgroundTask(shutil.rmtree, tempdir, ignore_errors=True))


@app.get("/platform/backup")
def platform_backup_download(request:Request,db:Session=Depends(get_db),admin:PlatformAdmin=Depends(require_platform_admin)):
    """Backup técnico integral do piloto, acessível somente ao Super Master."""
    from .database import DATABASE_URL
    if not DATABASE_URL.startswith('sqlite:///'):
        raise HTTPException(400,"O backup técnico integral desta fase está disponível somente para SQLite.")
    db.commit()
    source_db=DATABASE_URL.replace('sqlite:///','',1)
    if not os.path.isabs(source_db): source_db=str((Path.cwd()/source_db).resolve())
    tempdir=Path(tempfile.mkdtemp(prefix='sgq_platform_backup_'))
    safe_db=tempdir/'sgq.db'
    src=sqlite3.connect(source_db); dst=sqlite3.connect(safe_db); src.backup(dst); dst.close(); src.close()
    zip_path=tempdir/f"backup_plataforma_sgqia_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    storage_root=Path(os.getenv('STORAGE_ROOT','./storage')).resolve()
    with zipfile.ZipFile(zip_path,'w',zipfile.ZIP_DEFLATED) as z:
        z.write(safe_db,arcname='sgq.db')
        if storage_root.exists():
            for fp in storage_root.rglob('*'):
                if fp.is_file(): z.write(fp,arcname=str(Path('storage')/fp.relative_to(storage_root)))
        z.writestr('LEIA-ME-RESTAURACAO.txt','BACKUP SENSIVEL DO SUPER MASTER. Contém o banco multiempresa e pode conter o client_secret OAuth na pasta storage/_platform. O arquivo .env não é incluído: preserve-o separadamente, pois SECRET_KEY/TOKEN_ENCRYPTION_KEY são necessários para descriptografar autorizações OAuth existentes.')
    platform_log(db,admin,"Backup técnico integral da plataforma gerado",details=zip_path.name); db.commit()
    return FileResponse(zip_path,filename=zip_path.name,media_type='application/zip',
                        background=BackgroundTask(shutil.rmtree, tempdir, ignore_errors=True))


# F2.1: rotas do módulo de registros são isoladas para facilitar evolução e testes.
from .records_module import register_records_routes, retention_overview
# SGQIA_FORM_RECORD_V1: registra URLs de formularios ANTES de /records/{record_id}
from .record_form_links import register_form_record_routes
register_form_record_routes(app, require_user, ctx, render, user_has_module, log)
register_records_routes(app, require_user, ctx, render, user_has_module, log)

# F3.1: pessoas, atividades e requisitos — sem autorizacao automatica.
from .personnel_module import register_personnel_routes
register_personnel_routes(app, require_user, ctx, render, user_has_module, log)
from .personnel_qualifications import register_qualification_routes
register_qualification_routes(app, require_user, ctx, render, user_has_module, log)

# F3.2: supervisao, treinamentos, avaliacoes e evidencias no fluxo da pessoa
from .personnel_workflow import register_personnel_workflow_routes
register_personnel_workflow_routes(app, require_user, user_has_module, log)

# F3.2.1: evidencias PDF/imagem em paginas rasterizadas e ACL por requisicao
from .evidence_secure_view import register_secure_evidence_routes
register_secure_evidence_routes(app, require_user, ctx, render, user_has_module, log)

# F3.3: autoridade por atividade, emissão e retirada de autorização técnica.
from .personnel_authorizations import register_personnel_authorization_routes
register_personnel_authorization_routes(app, require_user, ctx, render, user_has_module, log)

# Central unica, com modelo proprio de evento e participacao.
from .training_center_module import register_training_center_routes
register_training_center_routes(app, require_user, ctx, render, user_has_module, log)
from .personnel_monitoring import register_monitoring_routes
register_monitoring_routes(app,require_user,ctx,render,user_has_module,log)
from .competency_cycle import register_cycle_routes
register_cycle_routes(app,require_user,ctx,render,user_has_module,log)

# F4.1: inventario e historico metrologico, com liberacao para uso independente dos certificados.
from .equipment_module import register_equipment_routes
register_equipment_routes(app, require_user, ctx, render, user_has_module, log)

# SGQIA_FQ_RECORD_V2_09862: vinculo entre formularios, perfis e registros


# SGQIA_PENDING_DRIVE_09863 - pré-visualizador autenticado para elaboração e aprovação.
@app.get("/revisions/{rev_id}/preview", response_class=HTMLResponse)
def sgqia_pending_revision_preview(rev_id: int, request: Request,
                                   db: Session=Depends(get_db), user: User=Depends(require_user)):
    rev = db.get(DocumentRevision, rev_id)
    if not rev or rev.document.org_id != user.org_id:
        raise HTTPException(404)
    return pending_drive.preview(db, rev, user)


# SGQIA_BATCH_DISTRIBUTION_09865
from .distribution_batch_09865 import register_distribution_batch_routes
register_distribution_batch_routes(app)

from .corrective_module import register_corrective_routes
register_corrective_routes(app, require_user, ctx, render, user_has_module, log)

from .supplier_module import register_supplier_routes
register_supplier_routes(app,require_user,ctx,render,user_has_module,log)

from .risk_module import register_risk_routes
register_risk_routes(app,require_user,ctx,render,user_has_module,log)

from .ai_module import register_ai_routes
register_ai_routes(app,require_user,require_platform_admin,ctx,platform_ctx,render,user_has_module,log,platform_log)

# Local knowledge and private, explicitly authorized documentary consultation.
knowledge_09925.register_knowledge(app,require_user,ctx,render,_official_source,google_service_for_org,google_get_drive_file,google_download_drive_file,persist_google_credentials,current_user)
