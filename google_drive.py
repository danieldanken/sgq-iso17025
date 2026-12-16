from __future__ import annotations

"""Integração Google Drive para o piloto.

As credenciais OAuth do aplicativo são configuradas uma única vez pela DankeN.
Cada cliente autoriza sua própria conta Google Workspace. Tokens são armazenados
criptografados no banco usando uma chave derivada de TOKEN_ENCRYPTION_KEY ou
SECRET_KEY.
"""

from pathlib import Path
from typing import Any
from urllib.parse import urlparse, quote
import base64
import hashlib
import json
import os
import shutil
import socket
import requests
from contextlib import contextmanager

from cryptography.fernet import Fernet, InvalidToken
from .storage import ROOT, safe_name

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"
SCOPES = [DRIVE_SCOPE]
PLATFORM_GOOGLE_DIR = ROOT / "_platform" / "google"
CLIENT_SECRET_PATH = PLATFORM_GOOGLE_DIR / "client_secret.json"


def _fernet() -> Fernet:
    secret = os.getenv("TOKEN_ENCRYPTION_KEY") or os.getenv("SECRET_KEY") or ""
    if len(secret) < 32:
        raise RuntimeError("Chave de criptografia Google ausente ou insuficiente")
    raw = hashlib.sha256(secret.encode("utf-8")).digest()
    key = base64.urlsafe_b64encode(raw)
    return Fernet(key)


def encrypt_token(raw_json: str) -> str:
    return _fernet().encrypt(raw_json.encode("utf-8")).decode("ascii")


def decrypt_token(enc: str | None) -> str | None:
    if not enc:
        return None
    try:
        return _fernet().decrypt(enc.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("Não foi possível descriptografar o token Google. Verifique SECRET_KEY/TOKEN_ENCRYPTION_KEY.") from exc


def save_client_secret(upload) -> dict[str, Any]:
    PLATFORM_GOOGLE_DIR.mkdir(parents=True, exist_ok=True)
    raw = upload.file.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Arquivo de credenciais maior que o esperado")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("JSON de credenciais inválido") from exc
    block = data.get("web") or data.get("installed")
    if not block or not block.get("client_id") or not block.get("client_secret"):
        raise ValueError("O arquivo não contém um cliente OAuth válido do Google")
    # Para este aplicativo web, recomendamos credencial do tipo Web.
    temp = CLIENT_SECRET_PATH.with_suffix(".tmp")
    temp.write_bytes(raw)
    temp.replace(CLIENT_SECRET_PATH)
    return client_secret_summary()


def delete_client_secret() -> None:
    if CLIENT_SECRET_PATH.exists():
        CLIENT_SECRET_PATH.unlink()


def client_secret_summary() -> dict[str, Any]:
    if not CLIENT_SECRET_PATH.exists():
        return {"configured": False}
    try:
        data = json.loads(CLIENT_SECRET_PATH.read_text(encoding="utf-8"))
        kind = "web" if data.get("web") else "installed" if data.get("installed") else "unknown"
        block = data.get(kind, {}) if kind in {"web", "installed"} else {}
        cid = block.get("client_id", "")
        masked = (cid[:12] + "…" + cid[-8:]) if len(cid) > 24 else cid
        return {
            "configured": True,
            "kind": kind,
            "client_id": masked,
            "project_id": block.get("project_id") or data.get("project_id"),
        }
    except Exception:
        return {"configured": True, "kind": "invalid", "client_id": "arquivo inválido"}


def redirect_uri(request=None) -> str:
    configured = (os.getenv("GOOGLE_OAUTH_REDIRECT_URI") or "").strip()
    if configured:
        return configured
    # Fallback estável para o piloto local. O mesmo URI deve estar cadastrado no Google Cloud.
    return "http://127.0.0.1:8000/platform/google/callback"


def _google_modules():
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request as GoogleRequest
        from google_auth_oauthlib.flow import Flow
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError("Bibliotecas Google não instaladas. Execute novamente INICIAR_WINDOWS.bat para instalar os requisitos da v0.6.") from exc
    return Credentials, GoogleRequest, Flow, build


def _configure_oauthlib_transport(uri: str) -> None:
    """Permite HTTP somente no loopback usado pela homologação local.

    oauthlib bloqueia HTTP por padrão, inclusive no callback local. O Google aceita
    URIs de loopback para clientes OAuth em desenvolvimento. Em qualquer outro host,
    o sistema volta a exigir HTTPS.
    """
    parsed = urlparse(uri)
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "http" and parsed.hostname in loopback_hosts:
        os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
    else:
        os.environ.pop("OAUTHLIB_INSECURE_TRANSPORT", None)


def build_flow(state: str | None = None, request=None):
    if not CLIENT_SECRET_PATH.exists():
        raise RuntimeError("Credenciais OAuth do Google ainda não foram configuradas no painel Integrações")
    _, _, Flow, _ = _google_modules()
    uri = redirect_uri(request)
    _configure_oauthlib_transport(uri)
    flow = Flow.from_client_secrets_file(str(CLIENT_SECRET_PATH), scopes=SCOPES, state=state)
    flow.redirect_uri = uri
    return flow



@contextmanager
def _requests_ipv4_only():
    """Força IPv4 apenas durante chamadas requests/urllib3 ao Google.

    Alguns ambientes Windows resolvem o endpoint OAuth primeiro por IPv6 e
    podem sofrer timeout mesmo quando a rota IPv4 funciona normalmente.
    A alteração é temporária e restaurada imediatamente após a chamada.
    """
    try:
        import urllib3.util.connection as urllib3_connection
    except Exception:
        yield
        return
    previous = urllib3_connection.allowed_gai_family
    urllib3_connection.allowed_gai_family = lambda: socket.AF_INET
    try:
        yield
    finally:
        urllib3_connection.allowed_gai_family = previous


def fetch_token_robust(flow, authorization_response: str):
    """Conclui a troca do código OAuth com timeout explícito e IPv4 no piloto local.

    Não desativa TLS/HTTPS. Apenas evita uma rota IPv6 problemática no Windows
    durante a chamada ao endpoint de token do Google.
    """
    try:
        with _requests_ipv4_only():
            return flow.fetch_token(
                authorization_response=authorization_response,
                timeout=(10, 30),
            )
    except Exception as exc:
        msg = str(exc)
        raise RuntimeError(
            "Falha na troca do código OAuth pelo token do Google. "
            "A conexão HTTPS geral foi validada; tente iniciar a autorização novamente. "
            f"Detalhe técnico: {msg}"
        ) from exc

def credentials_from_encrypted(enc: str | None, timing: dict | None = None):
    """Descriptografa credenciais; mede importacao/refresh sem expor tokens.

    Evita importar Flow/googleapiclient durante consultas rotineiras.
    Usa o mesmo fallback IPv4 ja aplicado as chamadas do Drive.
    """
    raw = decrypt_token(enc)
    if not raw:
        raise RuntimeError("Cliente ainda não autorizou o Google Workspace")
    from time import perf_counter
    t0 = perf_counter()
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request as GoogleRequest
    if timing is not None:
        timing['oauth_import_ms'] = round((perf_counter() - t0) * 1000)
    info = json.loads(raw)
    creds = Credentials.from_authorized_user_info(info, SCOPES)
    # Renovar antes de qualquer leitura ou escrita remota. Tokens de acesso
    # inválidos podem não conter um campo expiry confiável em instalações antigas.
    needs_refresh = bool(not creds.valid or creds.expired)
    if timing is not None:
        timing['oauth_refreshed'] = int(needs_refresh and bool(creds.refresh_token))
    if needs_refresh:
        if not creds.refresh_token:
            raise RuntimeError("Autorização Google sem refresh token. É necessária uma nova autorização da conta do laboratório.")
        t0 = perf_counter()
        with _requests_ipv4_only():
            creds.refresh(GoogleRequest())
        if timing is not None:
            timing['oauth_refresh_ms'] = round((perf_counter() - t0) * 1000)
    return creds


def credentials_json(creds) -> str:
    return creds.to_json()


class DriveRESTService:
    """Cliente mínimo da Drive API usando requests.

    A biblioteca google-api-python-client usa httplib2 para descoberta/chamadas.
    No ambiente Windows do piloto, essa pilha apresentou timeout enquanto
    requests/curl funcionaram normalmente. Para as operações atuais do SGQ,
    usar a API REST diretamente é mais simples e previsível.
    """

    BASE_URL = "https://www.googleapis.com/drive/v3"

    def __init__(self, creds):
        self.creds = creds
        self.session = requests.Session()

    def _ensure_token(self) -> str:
        Credentials, GoogleRequest, _, _ = _google_modules()
        if (not self.creds.valid or self.creds.expired) and self.creds.refresh_token:
            with _requests_ipv4_only():
                self.creds.refresh(GoogleRequest())
        token = getattr(self.creds, "token", None)
        if not token:
            raise RuntimeError("Token Google ausente. Reconecte o Google Workspace.")
        return token

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = self._ensure_token()
        url = f"{self.BASE_URL}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        try:
            with _requests_ipv4_only():
                response = self.session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=(10, 30),
                )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Falha de conexão com Google Drive API ({method} {path}): {exc}"
            ) from exc

        if response.status_code >= 400:
            detail = ""
            try:
                payload = response.json()
                err = payload.get("error", payload)
                if isinstance(err, dict):
                    detail = err.get("message") or json.dumps(err, ensure_ascii=False)
                else:
                    detail = str(err)
            except Exception:
                detail = response.text[:500]
            raise RuntimeError(
                f"Google Drive API retornou HTTP {response.status_code}"
                + (f": {detail}" if detail else "")
            )

        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise RuntimeError("Resposta inválida recebida da Google Drive API") from exc


def drive_service(creds):
    """Cria o cliente REST do Drive sem buscar documento de descoberta online."""
    return DriveRESTService(creds)


def account_info(service: DriveRESTService) -> dict[str, Any]:
    about = service.request(
        "GET",
        "about",
        params={"fields": "user(displayName,emailAddress,permissionId)"},
    )
    return about.get("user", {})


def list_shared_drives(service: DriveRESTService) -> list[dict[str, Any]]:
    drives: list[dict[str, Any]] = []
    token = None
    while True:
        params: dict[str, Any] = {
            "pageSize": 100,
            "fields": "nextPageToken,drives(id,name,createdTime,capabilities)",
        }
        if token:
            params["pageToken"] = token
        resp = service.request("GET", "drives", params=params)
        drives.extend(resp.get("drives", []))
        token = resp.get("nextPageToken")
        if not token:
            break
    return drives


def test_shared_drive(service: DriveRESTService, drive_id: str) -> dict[str, Any]:
    drive = service.request(
        "GET",
        f"drives/{quote(drive_id, safe='')}",
        params={"fields": "id,name,capabilities"},
    )
    children = service.request(
        "GET",
        "files",
        params={
            "q": f"'{drive_id}' in parents and trashed = false",
            "corpora": "drive",
            "driveId": drive_id,
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "pageSize": 10,
            "fields": "files(id,name,mimeType),nextPageToken",
        },
    ).get("files", [])
    return {"drive": drive, "sample": children}


def _find_folder(service: DriveRESTService, parent_id: str, name: str, drive_id: str) -> str | None:
    escaped = name.replace("\\", "\\\\").replace("'", "\\'")
    resp = service.request(
        "GET",
        "files",
        params={
            "q": (
                f"'{parent_id}' in parents and trashed = false "
                f"and mimeType = 'application/vnd.google-apps.folder' "
                f"and name = '{escaped}'"
            ),
            "corpora": "drive",
            "driveId": drive_id,
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "pageSize": 20,
            "fields": "files(id,name)",
        },
    )
    files = resp.get("files", [])
    return files[0]["id"] if files else None


def ensure_folder(service: DriveRESTService, parent_id: str, name: str, drive_id: str) -> str:
    existing = _find_folder(service, parent_id, name, drive_id)
    if existing:
        return existing
    meta = {
        "name": name,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [parent_id],
    }
    created = service.request(
        "POST",
        "files",
        params={"supportsAllDrives": "true", "fields": "id,name"},
        json_body=meta,
    )
    return created["id"]



def list_direct_subfolders(service: DriveRESTService, drive_id: str, parent_id: str) -> list[dict[str, str]]:
    """Read-only: list immediate folders of a Drive parent. Never creates/moves data."""
    if not drive_id or not parent_id:
        return []
    items: list[dict[str, str]] = []
    page_token = None
    while True:
        params = {
            "q": (f"'{parent_id}' in parents and trashed = false "
                  "and mimeType = 'application/vnd.google-apps.folder'"),
            "corpora": "drive", "driveId": drive_id,
            "includeItemsFromAllDrives": "true", "supportsAllDrives": "true",
            "fields": "nextPageToken,files(id,name)", "pageSize": 100,
        }
        if page_token:
            params["pageToken"] = page_token
        response = service.request("GET", "files", params=params)
        for item in response.get("files", []):
            if item.get("id") and item.get("name"):
                items.append({"id": str(item["id"]), "name": str(item["name"])})
        if len(items) > 500:
            raise RuntimeError("Quantidade inesperada de subpastas; consulta interrompida")
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return sorted(items, key=lambda item: item["name"].casefold())


def ensure_sgq_structure(service: DriveRESTService, drive_id: str) -> dict[str, str]:
    folders = [
        "01_DOCUMENTOS_VIGENTES",
        "02_DOCUMENTOS_EXTERNOS",
        "03_REGISTROS",
        "04_OBSOLETOS",
        "99_SISTEMA",
    ]
    result: dict[str, str] = {}
    for name in folders:
        result[name] = ensure_folder(service, drive_id, name, drive_id)
    # subpastas essenciais do piloto
    for name in ("MQ", "PQ", "MT", "FQ_MODELOS"):
        result[f"01_DOCUMENTOS_VIGENTES/{name}"] = ensure_folder(
            service, result["01_DOCUMENTOS_VIGENTES"], name, drive_id
        )
    for name in ("ABNT", "CGCRE", "CETESB", "IAT", "OUTROS"):
        result[f"02_DOCUMENTOS_EXTERNOS/{name}"] = ensure_folder(
            service, result["02_DOCUMENTOS_EXTERNOS"], name, drive_id
        )
    result["99_SISTEMA/MIGRACAO"] = ensure_folder(
        service, result["99_SISTEMA"], "MIGRACAO", drive_id
    )
    result["99_SISTEMA/BACKUPS_EXPORTADOS"] = ensure_folder(
        service, result["99_SISTEMA"], "BACKUPS_EXPORTADOS", drive_id
    )
    return result

# =========================================================
# v0.7 · Assistente de migração documental
# =========================================================

def list_drive_files(service: DriveRESTService, drive_id: str) -> list[dict[str, Any]]:
    """Lista arquivos não excluídos do Drive compartilhado para a etapa de migração.

    A listagem é paginada e inclui metadados suficientes para comparação,
    rastreabilidade e abertura posterior pelo SGQIA.
    """
    files: list[dict[str, Any]] = []
    token = None
    while True:
        params: dict[str, Any] = {
            "q": "trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "corpora": "drive",
            "driveId": drive_id,
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "pageSize": 1000,
            "fields": "nextPageToken,files(id,name,mimeType,parents,modifiedTime,size,md5Checksum,webViewLink)",
        }
        if token:
            params["pageToken"] = token
        resp = service.request("GET", "files", params=params)
        files.extend(resp.get("files", []))
        token = resp.get("nextPageToken")
        if not token:
            break
    return files


def get_drive_file(service: DriveRESTService, file_id: str) -> dict[str, Any]:
    return service.request(
        "GET",
        f"files/{quote(file_id, safe='')}",
        params={
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,parents,modifiedTime,size,md5Checksum,webViewLink,trashed",
        },
    )


def upload_drive_file(
    service: DriveRESTService,
    drive_id: str,
    parent_id: str,
    filename: str,
    fileobj,
    mime_type: str | None = None,
) -> dict[str, Any]:
    """Envia um arquivo para uma pasta do Drive compartilhado e retorna seus metadados."""
    token = service._ensure_token()
    url = "https://www.googleapis.com/upload/drive/v3/files"
    params = {
        "uploadType": "multipart",
        "supportsAllDrives": "true",
        "fields": "id,name,mimeType,parents,modifiedTime,size,md5Checksum,webViewLink",
    }
    metadata = {"name": filename, "parents": [parent_id]}
    files = {
        "metadata": (None, json.dumps(metadata, ensure_ascii=False), "application/json; charset=UTF-8"),
        "file": (filename, fileobj, mime_type or "application/octet-stream"),
    }
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        with _requests_ipv4_only():
            response = service.session.post(url, params=params, headers=headers, files=files, timeout=(15, 120))
    except requests.RequestException as exc:
        raise RuntimeError(f"Falha ao enviar arquivo ao Google Drive: {exc}") from exc
    if response.status_code >= 400:
        try:
            payload = response.json()
            detail = payload.get("error", {}).get("message") or response.text[:500]
        except Exception:
            detail = response.text[:500]
        raise RuntimeError(f"Google Drive API retornou HTTP {response.status_code} no upload: {detail}")
    return response.json()


def find_identical_uploaded_file(
    service: DriveRESTService,
    drive_id: str,
    parent_id: str,
    filename: str,
    size_bytes: int,
    md5_digest: str,
) -> dict[str, Any] | None:
    """Reaproveita upload anterior quando o vinculo SQLite nao foi confirmado.

    Busca apenas nome/PASTA/Drive exatos e compara tamanho e MD5. Quem decide
    pela vinculacao ainda verifica bytes remotos por SHA-256. Nao altera arquivos.
    """
    escaped = filename.replace("\\", "\\\\").replace("'", "\\'")
    page_token = None
    while True:
        params: dict[str, Any] = {
            "q": (
                f"'{parent_id}' in parents and trashed = false "
                f"and name = '{escaped}'"
            ),
            "corpora": "drive",
            "driveId": drive_id,
            "includeItemsFromAllDrives": "true",
            "supportsAllDrives": "true",
            "pageSize": 100,
            "fields": "nextPageToken,files(id,name,mimeType,parents,size,md5Checksum,trashed)",
        }
        if page_token:
            params["pageToken"] = page_token
        data = service.request("GET", "files", params=params)
        for item in data.get("files", []):
            if (
                item.get("id")
                and item.get("name") == filename
                and parent_id in (item.get("parents") or [])
                and not item.get("trashed")
                and str(item.get("size", "")) == str(size_bytes)
                and (item.get("md5Checksum") or "").lower() == md5_digest.lower()
            ):
                return item
        page_token = data.get("nextPageToken")
        if not page_token:
            return None


def download_drive_file(service: DriveRESTService, file_id: str, mime_type: str | None = None) -> tuple[bytes, str]:
    """Baixa o arquivo oficial pelo backend para que o usuário não precise ser membro do Drive.

    Para arquivos binários usa alt=media. Para formatos nativos Google, exporta
    para PDF no piloto, preservando a experiência de consulta do SGQ.
    """
    token = service._ensure_token()
    headers = {"Authorization": f"Bearer {token}", "Accept": "*/*"}
    native_prefix = "application/vnd.google-apps."
    if mime_type and mime_type.startswith(native_prefix):
        export_mime = "application/pdf"
        url = f"{service.BASE_URL}/files/{quote(file_id, safe='')}/export"
        params = {"mimeType": export_mime}
        response_mime = export_mime
    else:
        url = f"{service.BASE_URL}/files/{quote(file_id, safe='')}"
        params = {"alt": "media", "supportsAllDrives": "true"}
        response_mime = mime_type or "application/octet-stream"
    try:
        with _requests_ipv4_only():
            response = service.session.get(url, params=params, headers=headers, timeout=(15, 120))
    except requests.RequestException as exc:
        raise RuntimeError(f"Falha ao baixar arquivo do Google Drive: {exc}") from exc
    if response.status_code >= 400:
        try:
            payload = response.json()
            detail = payload.get("error", {}).get("message") or response.text[:500]
        except Exception:
            detail = response.text[:500]
        raise RuntimeError(f"Google Drive API retornou HTTP {response.status_code} no download: {detail}")
    return response.content, response.headers.get("Content-Type") or response_mime

# =========================================================
# v0.9 · area de entrada e inventario documental por lote
# =========================================================

def list_drive_inventory(service: DriveRESTService, drive_id: str, max_items: int = 8000) -> list[dict[str, Any]]:
    """Inventario incluindo subpastas; nao altera nenhum arquivo.

    Falha de paginacao e limite sao erros, e nao listas parciais.
    """
    entries: list[dict[str, Any]] = []
    token = None
    while True:
        params: dict[str, Any] = {
            'q': 'trashed = false', 'corpora': 'drive', 'driveId': drive_id,
            'includeItemsFromAllDrives': 'true', 'supportsAllDrives': 'true',
            'pageSize': 1000,
            'fields': 'nextPageToken,files(id,name,mimeType,parents,modifiedTime,size,md5Checksum,webViewLink)',
        }
        if token:
            params['pageToken'] = token
        page = service.request('GET', 'files', params=params)
        entries.extend(page.get('files', []))
        if len(entries) > max_items:
            raise RuntimeError(f'O Drive tem mais de {max_items} itens. Divida o acervo ou solicite inventario ampliado; nenhum arquivo foi importado.')
        token = page.get('nextPageToken')
        if not token:
            return entries


def copy_drive_file(service: DriveRESTService, source_file_id: str, parent_id: str, filename: str) -> dict[str, Any]:
    """Copia arquivo para destino oficial; NAO remove original da area de entrada."""
    if not parent_id:
        raise ValueError('Destino do Drive nao definido')
    return service.request(
        'POST', f"files/{quote(source_file_id, safe='')}/copy",
        params={'supportsAllDrives': 'true', 'fields': 'id,name,mimeType,parents,modifiedTime,size,md5Checksum,webViewLink'},
        json_body={'name': filename, 'parents': [parent_id]},
    )


# v0.9.1 - Alteração de localização de um arquivo entre pastas do mesmo Drive.
def move_drive_file(service: DriveRESTService, file_id: str, source_parent: str, dest_parent: str) -> dict[str, Any]:
    """Move o arquivo preservando seu ID/histórico; não substitui nem exclui bytes."""
    if not (file_id and source_parent and dest_parent):
        raise ValueError("Origem/destino do arquivo não foram informados")
    return service.request("PATCH", f"files/{quote(file_id, safe='')}", params={
        "addParents": dest_parent,
        "removeParents": source_parent,
        "supportsAllDrives": "true",
        "fields": "id,name,parents,mimeType,modifiedTime",
    }, json_body={})


def trash_drive_file(service: DriveRESTService, file_id: str) -> dict[str, Any]:
    """Compensação apenas para novo upload ainda não publicado; move para lixeira."""
    return service.request("PATCH", f"files/{quote(file_id, safe='')}", params={
        "supportsAllDrives": "true", "fields": "id,trashed"
    }, json_body={"trashed": True})
