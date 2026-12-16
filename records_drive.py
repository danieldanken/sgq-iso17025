"""F2.5 - guarda oficial no Drive do laboratorio, com copia local verificavel.

Nao move, apaga ou troca arquivos existentes. As operacoes de rede sao sempre
feitas depois que a evidencia foi gravada localmente e referenciada no SQLite.
"""
from __future__ import annotations

from hashlib import md5, sha256
from pathlib import Path
import re

from .models import EvidenceDriveCopy, EvidenceEvent
from .google_drive import (
    credentials_from_encrypted, drive_service, credentials_json, encrypt_token,
    ensure_folder, upload_drive_file, download_drive_file, get_drive_file,
    find_identical_uploaded_file,
)
from .storage import safe_name


def drive_ready(org) -> bool:
    return bool(org.cloud_provider == 'google_drive' and org.cloud_status == 'connected'
                and org.google_oauth_token and org.cloud_drive_id)


def expected_local(org_id: int, att) -> Path:
    """Nunca aceitar caminho de anexos apontando fora do storage da organizacao."""
    from .storage import ROOT
    origin = ROOT.resolve()
    filename = Path(att.relative_path or '').name
    exact = f'{org_id}/records/{att.record_id}/{filename}'
    if att.org_id != org_id or att.relative_path != exact or not filename or filename.startswith('.'):
        raise ValueError('Caminho de evidencia invalido')
    target = (origin / exact).resolve()
    if not target.is_relative_to(origin):
        raise ValueError('Caminho de evidencia fora do armazenamento autorizado')
    return target


def sync_one(db, org, record, attachment, by_user_id: int):
    """Copia e verifica bytes remotos ANTES de vincular na BD. Sem exclusao remota/local.

    Em falha, nao grava marcacao falsa de sincronizacao; pode ser repetido pelo Master.
    """
    if not drive_ready(org):
        raise RuntimeError('O Drive compartilhado do laboratorio ainda nao esta conectado')
    if record.org_id != org.id or attachment.org_id != org.id or attachment.record_id != record.id:
        raise ValueError('Anexo nao pertence ao laboratorio e registro informados')
    linked = db.query(EvidenceDriveCopy).filter_by(org_id=org.id,attachment_id=attachment.id).first()
    if linked:
        return linked
    local = expected_local(org.id, attachment)
    if not local.is_file():
        raise FileNotFoundError('Copia local nao localizada; migracao interrompida')
    blob = local.read_bytes()
    if not blob or len(blob) != attachment.size_bytes or sha256(blob).hexdigest() != attachment.sha256:
        raise ValueError('Evidencia local nao passou no teste de integridade SHA-256')
    creds = credentials_from_encrypted(org.google_oauth_token)
    # Salvar a renovacao do access token separadamente da publicacao da copia.
    # Uma falha de rede ou de integridade nao pode descartar credenciais ja renovadas.
    org.google_oauth_token = encrypt_token(credentials_json(creds))
    db.commit()
    service = drive_service(creds)
    drive_id = org.cloud_drive_id
    root_folder = ensure_folder(service, drive_id, '03_REGISTROS', drive_id)
    category_folder = ensure_folder(service, root_folder, record.category.upper(), drive_id)
    record_folder = ensure_folder(service, category_folder, f'REG_{record.id}_{safe_name(record.code)}', drive_id)
    filename = f'ANEXO_{attachment.id}_{safe_name(attachment.original_name)}'
    digest_md5 = md5(blob).hexdigest()
    # Se a transferencia anterior terminou mas o SQLite nao registrou o vinculo,
    # localizar a copia exata antes de fazer novo upload para evitar duplicatas.
    uploaded = find_identical_uploaded_file(
        service, drive_id, record_folder, filename, len(blob), digest_md5
    )
    if uploaded is None:
        with local.open('rb') as stream:
            uploaded = upload_drive_file(service, drive_id, record_folder, filename, stream, attachment.mime_type)
    file_id = uploaded.get('id')
    if not file_id or record_folder not in (uploaded.get('parents') or []):
        raise RuntimeError('Google Drive nao confirmou a pasta de destino')
    # Get do proprio objeto impede confiar apenas na resposta de upload.
    meta = get_drive_file(service, file_id)
    if meta.get('trashed') or record_folder not in (meta.get('parents') or []):
        raise RuntimeError('Arquivo remoto nao esta na pasta esperada')
    if str(meta.get('size', '')) != str(len(blob)):
        raise RuntimeError('Tamanho da copia remota diverge da evidencia original')
    if meta.get('md5Checksum') and meta['md5Checksum'].lower() != digest_md5:
        raise RuntimeError('MD5 do Drive diverge do arquivo original')
    remote, _ = download_drive_file(service, file_id, attachment.mime_type)
    if sha256(remote).hexdigest() != attachment.sha256:
        raise RuntimeError('SHA-256 do arquivo recebido do Drive nao confere')
    link = EvidenceDriveCopy(org_id=org.id, attachment_id=attachment.id,
          drive_id=drive_id, parent_id=record_folder, file_id=file_id,
          md5=digest_md5,verified_sha256=attachment.sha256,synced_by_id=by_user_id)
    db.add(link)
    db.add(EvidenceEvent(org_id=org.id,record_id=record.id,user_id=by_user_id,
        action='drive_copy_verified', details=f'Anexo #{attachment.id} sincronizado e conferido no Drive do laboratorio. SHA-256: {attachment.sha256}'))
    # Persistir eventual renovacao de token apenas apos a confirmacao de integridade.
    org.google_oauth_token = encrypt_token(credentials_json(creds))
    db.commit()
    return link


def retrieve_remote_verified(org, attachment, link):
    """Contingencia para copia local ausente; usuario ja passou pela ACL do SGQ."""
    if not drive_ready(org) or link.org_id != org.id or link.drive_id != org.cloud_drive_id:
        raise ValueError('Copia remota nao pertence ao Drive atual do laboratorio')
    if link.attachment_id != attachment.id or link.verified_sha256 != attachment.sha256:
        raise ValueError('Vinculo remoto inconsistente')
    creds = credentials_from_encrypted(org.google_oauth_token)
    service = drive_service(creds)
    meta = get_drive_file(service,link.file_id)
    if meta.get('trashed') or link.parent_id not in (meta.get('parents') or []):
        raise ValueError('Evidencia no Drive foi movida ou removida')
    content,_=download_drive_file(service,link.file_id,attachment.mime_type)
    if len(content)!=attachment.size_bytes or sha256(content).hexdigest()!=attachment.sha256:
        raise ValueError('Integridade da copia remota nao confirmada')
    return content


# v0.9.8.51 - diagnostico seguro: nunca devolver excecoes brutas, URLs OAuth ou tokens.
DRIVE_PUBLIC_FAILURES = {
    'authorization': 'A autorização Google está inválida ou expirou. Solicite ao responsável a reconexão da conta do laboratório.',
    'permission': 'O Google Drive recusou a operação por falta de permissão. Confira o acesso da conta vinculada e a permissão para criar arquivos na pasta oficial.',
    'not_found': 'Uma pasta ou arquivo esperado não foi encontrado no Drive. Confira o repositório oficial configurado.',
    'rate_limit': 'O Google limitou temporariamente as operações. Aguarde alguns minutos antes de tentar novamente.',
    'service': 'O serviço Google Drive apresentou instabilidade. Aguarde e tente novamente.',
    'network': 'Falha de comunicação com o Google Drive. Verifique a conexão de rede do servidor.',
    'encryption': 'O token da integração não pôde ser lido. Não altere SECRET_KEY ou TOKEN_ENCRYPTION_KEY; verifique a configuração com o administrador.',
    'integrity': 'A verificação de integridade do arquivo falhou. Preserve o original e solicite análise técnica antes de reenviar.',
    'remote_verify': 'A cópia remota ainda não passou por todas as verificações. O SGQIA não a marcou como sincronizada.',
    'configuration': 'A integração do Drive não está totalmente configurada para este laboratório.',
    'unknown': 'Não foi possível identificar a causa automaticamente. Solicite ao administrador a consulta do log do servidor pelo registro e horário da tentativa.',
}

def public_drive_failure(code):
    return DRIVE_PUBLIC_FAILURES.get(code or 'unknown',DRIVE_PUBLIC_FAILURES['unknown'])

def drive_failure_code(exc):
    name=type(exc).__name__.lower()
    msg=str(exc).lower()
    resp=getattr(exc,'resp',None)
    status=getattr(resp,'status',None)
    try:status=int(status)
    except (TypeError,ValueError): status=0
    if not status:
        match = re.search(r'\bHTTP\s+([1-5][0-9]{2})\b', str(exc), re.IGNORECASE)
        if match:
            status = int(match.group(1))
    if status==401 or 'refresherror' in name or 'invalid_grant' in msg or 'token expired' in msg: return 'authorization'
    if status==403: return 'rate_limit' if 'quota' in msg or 'ratelimit' in msg else 'permission'
    if status==404: return 'not_found'
    if status==429: return 'rate_limit'
    if status>=500: return 'service'
    if 'invalidtoken' in name or 'descriptograf' in msg or 'criptografia' in msg: return 'encryption'
    if 'sha-256' in msg or 'integridade' in msg or 'md5' in msg: return 'integrity'
    if 'nao confirmou' in msg or 'não confirmou' in msg or 'copia remota' in msg or 'cópia remota' in msg or 'pasta esperada' in msg: return 'remote_verify'
    if any(k in name for k in ('connectionerror','connecttimeout','readtimeout','socket')) or 'connection' in name: return 'network'
    if 'nao esta conectado' in msg or 'não está conectado' in msg: return 'configuration'
    return 'unknown'
