"""v0.9.7: sessão, CSRF, limitação de autenticação e parâmetros de implantação."""
from __future__ import annotations
import hmac
import hashlib
import os
import secrets
import threading
import time
from collections import defaultdict
from urllib.parse import urlsplit
from fastapi import HTTPException, Request
from dotenv import load_dotenv
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

load_dotenv()
PUBLIC_HTTPS = os.getenv("SGQ_PUBLIC_HTTPS", "0").lower() in ("1", "true", "yes")
MIN_PASSWORD_LENGTH = 10


def validate_secrets():
    secret = os.getenv("SECRET_KEY", "")
    if len(secret) < 32 or secret in ("dev-change-me", "change-me"):
        raise RuntimeError("SECRET_KEY ausente ou fraca. Preserve a chave original do .env e nao publique o SGQ.")
    token_key = os.getenv("TOKEN_ENCRYPTION_KEY", "")
    if token_key and (len(token_key) < 32 or token_key in ("dev-change-me", "change-me")):
        raise RuntimeError("TOKEN_ENCRYPTION_KEY deve ter pelo menos 32 caracteres.")
    if PUBLIC_HTTPS and not token_key:
        raise RuntimeError("Antes de usar HTTPS publico, configure TOKEN_ENCRYPTION_KEY e migre os tokens Google antigos.")
    if PUBLIC_HTTPS and not os.getenv("SGQ_PUBLIC_BASE_URL", "").startswith("https://"):
        raise RuntimeError("SGQ_PUBLIC_BASE_URL deve apontar para a URL HTTPS publica.")
    return secret


def csrf_token(request: Request) -> str:
    value = request.session.get("_csrf")
    if not value:
        value = secrets.token_urlsafe(32)
        request.session["_csrf"] = value
    return value


async def csrf_guard(request: Request):
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # Falha antecipada para requisicoes com tamanho manifestamente excessivo.
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > 45 * 1024 * 1024:
                raise HTTPException(413, "Requisicao maior que o limite permitido")
        except ValueError:
            raise HTTPException(400, "Content-Length invalido")
    # O token CSRF e exigido para QUALQUER operacao com alteracao de estado,
    # inclusive login, administracao, formularios multipart e upload.
    expected = request.session.get("_csrf")
    provided = request.headers.get("x-csrf-token", "")
    if not provided and request.headers.get("content-type", "").split(";", 1)[0].lower() in (
        "application/x-www-form-urlencoded", "multipart/form-data"
    ):
        form = await request.form()
        provided = str(form.get("_csrf", ""))
    if not expected or not hmac.compare_digest(str(expected), str(provided)):
        raise HTTPException(403, "Sessao de formulario expirada. Atualize a pagina e tente novamente (CSRF).")


def valid_external_url(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    if len(value) > 2048 or any(c in value for c in "\r\n\t\\"):
        return ""
    try:
        parts = urlsplit(value)
        if (parts.scheme.lower() not in ("https", "http") or not parts.hostname or
                parts.username or parts.password):
            return ""
    except ValueError:
        return ""
    return value


def password_valid(password: str) -> bool:
    return MIN_PASSWORD_LENGTH <= len(password) <= 256


# Contador por IP + conta. Protecao complementar: em homologacao utilizar Cloudflare Access.
_failed: dict[tuple[str, str], list[float]] = defaultdict(list)
_lock = threading.Lock()
WINDOW = 15 * 60
MAX_ATTEMPTS = 8


def _login_key(request: Request, email: str) -> tuple[str, str]:
    return (request.client.host if request.client else "unknown", email.strip().lower()[:255])


def login_blocked(request: Request, email: str) -> bool:
    now = time.monotonic()
    with _lock:
        key = _login_key(request, email)
        _failed[key] = [t for t in _failed[key] if now - t < WINDOW]
        return len(_failed[key]) >= MAX_ATTEMPTS


def login_failed(request: Request, email: str):
    now = time.monotonic()
    with _lock:
        if len(_failed) > 5000:
            _failed.clear()
        key = _login_key(request, email)
        _failed[key] = [t for t in _failed[key] if now - t < WINDOW] + [now]


def login_succeeded(request: Request, email: str):
    with _lock:
        _failed.pop(_login_key(request, email), None)


# v0.9.8.53: O retorno do Google pode ocorrer sem o cookie de sessao do navegador.
# O estado OAuth e emitido SOMENTE pela rota autenticada do administrador.
# A assinatura/expiracao vincula o callback ao administrador/cliente originais.
GOOGLE_OAUTH_STATE_MAX_AGE = 20 * 60


def make_google_oauth_state(org_id: int, admin_id: int, password_version: str) -> str:
    signer = URLSafeTimedSerializer(
        validate_secrets(), salt='sgqia-google-oauth-state-v1',
        signer_kwargs={'digest_method': hashlib.sha256}
    )
    return signer.dumps({
        'org': int(org_id), 'admin': int(admin_id),
        'pwdv': str(password_version), 'nonce': secrets.token_urlsafe(24),
    })


def read_google_oauth_state(raw: str | None) -> dict:
    if not raw or len(raw) > 2048:
        raise ValueError('Estado OAuth ausente. Inicie uma nova autorizacao pelo SGQIA.')
    signer = URLSafeTimedSerializer(
        validate_secrets(), salt='sgqia-google-oauth-state-v1',
        signer_kwargs={'digest_method': hashlib.sha256}
    )
    try:
        info = signer.loads(raw, max_age=GOOGLE_OAUTH_STATE_MAX_AGE)
        if not isinstance(info, dict) or not all(k in info for k in ('org', 'admin', 'pwdv', 'nonce')):
            raise ValueError('Estado OAuth incompleto')
        org_id, admin_id = int(info['org']), int(info['admin'])
        if org_id < 1 or admin_id < 1 or not isinstance(info['nonce'], str) or len(info['nonce']) < 20:
            raise ValueError('Estado OAuth invalido')
        return {'org': org_id, 'admin': admin_id, 'pwdv': str(info['pwdv'])}
    except SignatureExpired as exc:
        raise ValueError('Autorizacao Google demorou mais de 20 minutos. Inicie novamente pelo SGQIA.') from exc
    except (BadSignature, ValueError, TypeError) as exc:
        raise ValueError('Estado OAuth invalido. Inicie novamente pelo SGQIA.') from exc
