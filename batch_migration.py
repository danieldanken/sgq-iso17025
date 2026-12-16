"""Triagem segura de um acervo em lote no Drive compartilhado.

A area de entrada nunca e usada como documento oficial: o arquivo escolhido
sera copiado para uma pasta de publicacao depois de conferencia humana.
"""
from __future__ import annotations
from dataclasses import dataclass
import re
import unicodedata
from difflib import SequenceMatcher

FOLDER_MIME = 'application/vnd.google-apps.folder'
# Nome neutro: a mesma funcionalidade servira para qualquer laboratorio.
# Pastas criadas em pilotos anteriores serao reconhecidas sem mover arquivos.
STAGING_FOLDER = 'ENTRADA_ORIGINAL'
LEGACY_STAGING_FOLDER = 'ENTRADA_ORIGINAL_ASSEAVI'
MAX_ITEMS = 8000


def normalize(text: str | None) -> str:
    text = unicodedata.normalize('NFKD', text or '')
    text = ''.join(c for c in text if not unicodedata.combining(c)).lower()
    return ' '.join(re.findall(r'[a-z0-9]+', text))


def compact(text: str | None) -> str:
    return ''.join(normalize(text).split())


def extracted_revision(filename: str) -> str | None:
    """Extrai revisao explicitamente indicada; jamais supoe revisao por numeros soltos."""
    stem = filename.rsplit('.', 1)[0]
    found = re.search(r'(?<![a-z0-9])(?:rev(?:is[aã]o)?)[ ._\-]*0*([0-9]{1,3})(?![0-9])', stem, re.I)
    return str(int(found.group(1))) if found else None


def edition_matches(filename: str, revision: str | None) -> str:
    """compatible / mismatch / unknown: nenhum destes estados aprova o arquivo."""
    got = extracted_revision(filename)
    if got is None:
        return 'unknown'
    expected = (revision or '').strip()
    if expected.isdigit():
        return 'compatible' if int(expected) == int(got) else 'mismatch'
    return 'unknown'


def classify_files(items: list[dict], staging_id: str) -> list[dict]:
    """Retorna arquivos SOMENTE da subarvore da area de entrada, sem incluir outras pastas.

    O inventario completo precisa ser obtido da Drive API com paginacao; erros/cotas
    devem interromper a triagem, nunca ser interpretados como acervo vazio.
    """
    by_id = {x['id']: x for x in items if x.get('id')}
    if staging_id not in by_id:
        by_id[staging_id] = {'id': staging_id, 'name': STAGING_FOLDER,
                             'mimeType': FOLDER_MIME, 'parents': []}
    cache: dict[str, str | None] = {staging_id: ''}
    def folder_path(fid: str, visiting: set[str] | None = None) -> str | None:
        if fid in cache:
            return cache[fid]
        if visiting is None:
            visiting = set()
        if fid in visiting:
            return None
        visiting.add(fid)
        f = by_id.get(fid)
        if not f or f.get('mimeType') != FOLDER_MIME:
            return None
        parents = f.get('parents') or []
        for pid in parents:
            result = folder_path(pid, visiting)
            if result is not None:
                path = (result + '/' if result else '') + f.get('name', '')
                cache[fid] = path
                return path
        cache[fid] = None
        return None
    results = []
    for f in items:
        if f.get('mimeType') == FOLDER_MIME or not f.get('id'):
            continue
        paths = [folder_path(x) for x in f.get('parents', [])]
        paths = [x for x in paths if x is not None]
        if not paths:
            continue
        result = dict(f)
        result['relative_path'] = paths[0] + ('/' if paths[0] else '') + f.get('name', '')
        results.append(result)
    return sorted(results, key=lambda x: x['relative_path'].casefold())


def candidate_rank(filename: str, doc) -> tuple[int, list[str]]:
    """Sugere cadastros, mas nunca seleciona automaticamente documento vigente."""
    name = normalize(filename.rsplit('.', 1)[0])
    code = compact(doc.code)
    if not code or len(code) < 2:
        return 0, []
    reasons: list[str] = []
    score = 0
    # Aceita separadores dentro de codigo, evitando codigo achado no titulo aleatoriamente.
    start = compact(name[: max(22, len(doc.code) + 8)])
    if start.startswith(code):
        score += 70
        reasons.append('código no início')
    elif code in compact(name):
        score += 43
        reasons.append('código presente')
    title = normalize(doc.title)
    tokens = {t for t in title.split() if len(t) >= 4}
    if tokens:
        score += round(18 * (len(tokens & set(name.split())) / len(tokens)))
    # document types are not used to infer approval.
    rev = next((r for r in doc.revisions if r.id == doc.current_revision_id), None)
    expected = rev.revision if rev else (doc.external.edition if doc.external else None)
    match = edition_matches(filename, expected)
    if match == 'compatible':
        score += 12
        reasons.append('revisão compatível')
    elif match == 'mismatch':
        score = min(score, 35)
        reasons.append('REVISÃO DIVERGENTE')
    return min(100, score), reasons
