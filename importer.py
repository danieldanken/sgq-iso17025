from __future__ import annotations

"""Importação assistida do FQ01-00 legado da ASSEAVI.

A rotina preserva o conteúdo do cadastro original e evita 'corrigir' silenciosamente
códigos, títulos ou edições. Pontos que precisam de decisão humana são registrados
como alertas para revisão antes da aplicação.
"""

from datetime import date, datetime
from pathlib import Path
from typing import Any
import json
import re

from openpyxl import load_workbook


INTERNAL_SHEETS = (
    "DOC- SGQ -INT - PROCEDIMENTOS",
    "DOC- SGQ -INT - FORMULARIOS",
)
EXTERNAL_SHEET = "DOC -SGQ -EXTERNO"

# Colunas de distribuição da planilha histórica (índices 1-based do Excel)
ACCESS_COLUMNS = {
    7: "Diretoria",
    8: "Gerência Geral",
    9: "Qualidade",
    10: "Gerência Técnica",
    11: "Processamento",
    12: "Laboratório",
    13: "Campo",
    14: "Campo",
    15: "Licenciamento",
}
SUPPORTED_GROUPS = {"Qualidade", "Gerência Técnica", "Laboratório", "Campo"}


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _as_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    # openpyxl normalmente já converte datas; fallback apenas para ISO/dia-mês-ano
    text = _text(value)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def _revision(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    if re.fullmatch(r"\d+", text):
        return text.zfill(2)
    return text


def _doc_type(code: str) -> str:
    upper = (code or "").upper().strip()
    if upper == "MQ" or upper.startswith("MQ-"):
        return "Manual da Qualidade"
    if upper.startswith("MT"):
        return "Manual de Treinamento"
    if upper.startswith("FQ"):
        return "Formulário"
    if upper.startswith("PQ"):
        return "Procedimento"
    if upper.startswith("RI"):
        return "Regulamento"
    return "Documento interno"


def _is_cancelled(title: str, notes: str, storage: str) -> bool:
    hay = " ".join([title or "", notes or "", storage or ""]).lower()
    return any(token in hay for token in ("cancelad", "obsoleto", "obsoletos"))


def _legacy_access(ws, row: int) -> tuple[list[str], list[str], str]:
    all_roles: list[str] = []
    for col, label in ACCESS_COLUMNS.items():
        raw = _text(ws.cell(row=row, column=col).value).lower()
        if raw in {"x", "sim", "s", "1"}:
            if label not in all_roles:
                all_roles.append(label)
    # Se a matriz original marcava praticamente todos os setores, sugerimos Todos.
    # Isso é apenas uma sugestão visível na prévia; o usuário pode desmarcar o item.
    if len(all_roles) >= 7:
        return all_roles, ["Todos"], "Acesso legado amplo — sugerido grupo Todos"
    supported = [g for g in all_roles if g in SUPPORTED_GROUPS]
    unsupported = [g for g in all_roles if g not in SUPPORTED_GROUPS]
    note = ""
    if unsupported:
        note = "Acessos legados não migrados automaticamente: " + ", ".join(unsupported)
    return all_roles, supported, note


def parse_fq01(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    wb = load_workbook(path, read_only=False, data_only=True)
    missing = [s for s in (*INTERNAL_SHEETS, EXTERNAL_SHEET) if s not in wb.sheetnames]
    if missing:
        raise ValueError("Planilha incompatível. Abas não encontradas: " + ", ".join(missing))

    items: list[dict[str, Any]] = []
    warnings: list[str] = [
        "A lista legada não possui data de aprovação/vigência por documento; esses dados devem ser conferidos nos arquivos originais.",
        "A próxima verificação dos documentos externos não é calculada automaticamente nesta importação; a nova periodicidade deve ser definida pelo SGQ.",
    ]

    for sheet_name in INTERNAL_SHEETS:
        ws = wb[sheet_name]
        # Cabeçalho histórico está na linha 5; dados começam na linha 6.
        for row in range(6, ws.max_row + 1):
            title = _text(ws.cell(row=row, column=2).value)
            code = _text(ws.cell(row=row, column=3).value)
            if not code or not title:
                continue
            # Linhas de seção não possuem código; esta verificação mantém apenas documentos.
            revision = _revision(ws.cell(row=row, column=4).value)
            review_date = _as_date(ws.cell(row=row, column=5).value)
            notes = _text(ws.cell(row=row, column=6).value)
            # A aba histórica de formulários contém cinco PQs obsoletos (linhas 6-10)
            # com as colunas deslocadas: D=data, E=observação/cancelamento, F=revisão.
            # Preservamos essa estrutura explicitamente em vez de interpretar a data como revisão.
            if sheet_name == "DOC- SGQ -INT - FORMULARIOS" and code.upper().startswith("PQ"):
                col4_date = _as_date(ws.cell(row=row, column=4).value)
                col5_text = _text(ws.cell(row=row, column=5).value)
                if col4_date and "cancel" in col5_text.lower():
                    review_date = col4_date
                    notes = col5_text
                    revision = _revision(ws.cell(row=row, column=6).value)
            copy_count_raw = ws.cell(row=row, column=16).value
            try:
                copy_count = int(copy_count_raw or 0)
            except Exception:
                copy_count = 0
            indexation = _text(ws.cell(row=row, column=18).value)
            fmt = _text(ws.cell(row=row, column=19).value)
            storage_sector = _text(ws.cell(row=row, column=20).value)
            storage_location = _text(ws.cell(row=row, column=21).value)
            retention = _text(ws.cell(row=row, column=22).value)
            disposition = _text(ws.cell(row=row, column=23).value)
            legacy_roles, suggested_groups, access_note = _legacy_access(ws, row)
            cancelled = _is_cancelled(title, notes, storage_location)
            issues: list[str] = []
            if not revision:
                issues.append("Revisão não informada no cadastro original")
            if not review_date and not cancelled:
                issues.append("Data de análise crítica não identificada")
            if copy_count:
                issues.append(f"Cadastro legado indica {copy_count} cópia(s) física(s); confirmar circulação antes de registrar no sistema")
            if access_note:
                issues.append(access_note)

            items.append({
                "source_sheet": sheet_name,
                "source_row": row,
                "kind": "internal",
                "code": code,
                "title": title,
                "doc_type": _doc_type(code),
                "revision": revision,
                "review_date": review_date,
                "status": "inactive" if cancelled else "active",
                "notes": notes,
                "area": "",
                "copy_count": copy_count,
                "indexation": indexation,
                "format": fmt,
                "storage_sector": storage_sector,
                "storage_location": storage_location,
                "retention": retention,
                "disposition": disposition,
                "issuing_body": "",
                "source_url": "",
                "edition": "",
                "last_verified": None,
                "legacy_access": json.dumps(legacy_roles, ensure_ascii=False),
                "suggested_groups": json.dumps(suggested_groups, ensure_ascii=False),
                "issues": " | ".join(issues),
            })

    ws = wb[EXTERNAL_SHEET]
    common_last_verified = _as_date(ws["K7"].value)
    if not common_last_verified:
        warnings.append("A data geral de última verificação dos documentos externos (K7) não foi identificada.")
    for row in range(11, ws.max_row + 1):
        title = _text(ws.cell(row=row, column=6).value)
        code = _text(ws.cell(row=row, column=7).value)
        if not code or not title:
            continue
        issuing_body = _text(ws.cell(row=row, column=8).value)
        edition = _text(ws.cell(row=row, column=9).value)
        access = _text(ws.cell(row=row, column=10).value)
        legacy_location = _text(ws.cell(row=row, column=11).value)
        source_url = _text(ws.cell(row=row, column=12).value)
        suggested_groups = ["Todos"] if "livre" in access.lower() else []
        issues = []
        if not source_url:
            issues.append("Fonte/URL não informada")
        items.append({
            "source_sheet": EXTERNAL_SHEET,
            "source_row": row,
            "kind": "external",
            "code": code,
            "title": title,
            "doc_type": "Externo",
            "revision": "",
            "review_date": None,
            "status": "active",
            "notes": f"Acesso legado: {access}. Local legado: {legacy_location}".strip(),
            "area": "",
            "copy_count": 0,
            "indexation": "",
            "format": "digital",
            "storage_sector": "",
            "storage_location": legacy_location,
            "retention": "",
            "disposition": "",
            "issuing_body": issuing_body,
            "source_url": source_url,
            "edition": edition,
            "last_verified": common_last_verified,
            "legacy_access": json.dumps([access] if access else [], ensure_ascii=False),
            "suggested_groups": json.dumps(suggested_groups, ensure_ascii=False),
            "issues": " | ".join(issues),
        })

    summary = {
        "total": len(items),
        "internal": sum(1 for x in items if x["kind"] == "internal"),
        "external": sum(1 for x in items if x["kind"] == "external"),
        "active": sum(1 for x in items if x["status"] == "active"),
        "inactive": sum(1 for x in items if x["status"] == "inactive"),
        "with_issues": sum(1 for x in items if x["issues"]),
    }
    return {"items": items, "summary": summary, "warnings": warnings}
