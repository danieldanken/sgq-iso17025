from pathlib import Path
import os
from dotenv import load_dotenv
load_dotenv()
import re
import shutil
import uuid

ROOT = Path(os.getenv("STORAGE_ROOT", "./storage"))
ROOT.mkdir(parents=True, exist_ok=True)

def safe_name(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name or "arquivo")
    return name[:180]

def save_upload(upload, org_id: int, document_id: int, revision: str) -> str:
    """Arquivo da revisão em área privada: limite de tamanho e gravação atômica.

    Uma tentativa inválida não sobrescreve um arquivo anterior do rascunho.
    """
    target = ROOT / str(org_id) / "documents" / str(document_id) / safe_name(revision)
    target.mkdir(parents=True, exist_ok=True)
    filename = safe_name(upload.filename)
    if not filename or filename.startswith('.'):
        raise ValueError("Nome de arquivo inválido")
    path = target / filename
    tmp = target / (".upload_" + uuid.uuid4().hex + ".part")
    copied = 0
    try:
        with tmp.open("wb") as dst:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                copied += len(chunk)
                if copied > 40 * 1024 * 1024:
                    raise ValueError("O arquivo excede o limite de 40 MB do piloto")
                dst.write(chunk)
        if copied == 0:
            raise ValueError("Arquivo vazio")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return str(path.resolve())

def _write_limited(upload, path: Path, limit: int) -> None:
    """Salva atomico, em blocos, sem permitir sobreescrita em arquivo invalido."""
    temp = path.parent / (".upload_" + uuid.uuid4().hex + ".part")
    total = 0
    try:
        with temp.open("wb") as dst:
            while True:
                chunk = upload.file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError(f"Arquivo excede limite de {limit // (1024 * 1024)} MB")
                dst.write(chunk)
        if not total:
            raise ValueError("Arquivo vazio")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _validate_office_zip(path: Path) -> None:
    """Verificacao defensiva de estrutura/zip-bomb, nao garante arquivo livre de malware."""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            if (len(infos) > 3000 or sum(i.file_size for i in infos) > 100 * 1024 * 1024 or
                any(i.file_size > 30 * 1024 * 1024 for i in infos) or
                "[Content_Types].xml" not in z.namelist()):
                raise ValueError("Planilha com estrutura compactada nao permitida")
    except zipfile.BadZipFile as exc:
        raise ValueError("Planilha XLSX/XLSM invalida") from exc


def save_logo(upload, org_id: int) -> str:
    target = ROOT / str(org_id) / "branding"
    target.mkdir(parents=True, exist_ok=True)
    filename = safe_name(upload.filename)
    ext = Path(filename).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
        raise ValueError("Logo deve ser PNG, JPG, GIF ou WEBP (SVG nao permitido)")
    signature = upload.file.read(16)
    upload.file.seek(0)
    allowed = (signature.startswith(b"\x89PNG\r\n\x1a\n") or
               signature.startswith(b"\xff\xd8\xff") or
               signature.startswith((b"GIF87a", b"GIF89a")) or
               (signature.startswith(b"RIFF") and signature[8:12] == b"WEBP"))
    if not allowed:
        raise ValueError("Conteudo da imagem nao corresponde a um formato permitido")
    path = target / filename
    _write_limited(upload, path, 2 * 1024 * 1024)
    return str(path.resolve())


def save_import_upload(upload, org_id: int, token: str) -> str:
    target = ROOT / str(org_id) / "imports"
    target.mkdir(parents=True, exist_ok=True)
    suffix = Path(upload.filename or "").suffix.lower()
    if suffix not in {".xlsx", ".xlsm"}:
        raise ValueError("Apenas XLSX ou XLSM permitido")
    path = target / f"{safe_name(token)}{suffix}"
    try:
        _write_limited(upload, path, 12 * 1024 * 1024)
        _validate_office_zip(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return str(path.resolve())
