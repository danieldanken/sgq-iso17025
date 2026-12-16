"""Migrações leves para o MVP local.

O projeto ainda usa SQLite no piloto. ``create_all`` cria tabelas novas, mas não
adiciona colunas a tabelas existentes. Esta rotina mantém bancos da v0.3
compatíveis com a v0.4 sem apagar dados.
"""
from sqlalchemy import inspect, text


def _has_column(engine, table: str, column: str) -> bool:
    insp = inspect(engine)
    if table not in insp.get_table_names():
        return False
    return column in {c["name"] for c in insp.get_columns(table)}


def run_lightweight_migrations(engine) -> None:
    statements: list[str] = []
    if _has_column(engine, "organizations", "id"):
        if not _has_column(engine, "organizations", "active"):
            statements.append("ALTER TABLE organizations ADD COLUMN active BOOLEAN NOT NULL DEFAULT 1")
        if not _has_column(engine, "organizations", "commercial_note"):
            statements.append("ALTER TABLE organizations ADD COLUMN commercial_note TEXT")
        if not _has_column(engine, "organizations", "implementation_status"):
            statements.append("ALTER TABLE organizations ADD COLUMN implementation_status VARCHAR(30) NOT NULL DEFAULT 'pilot'")
        if not _has_column(engine, "organizations", "commercial_status"):
            statements.append("ALTER TABLE organizations ADD COLUMN commercial_status VARCHAR(30) NOT NULL DEFAULT 'pilot'")
        if not _has_column(engine, "organizations", "contract_start"):
            statements.append("ALTER TABLE organizations ADD COLUMN contract_start DATE")
        if not _has_column(engine, "organizations", "support_until"):
            statements.append("ALTER TABLE organizations ADD COLUMN support_until DATE")
        if not _has_column(engine, "organizations", "deployed_version"):
            statements.append("ALTER TABLE organizations ADD COLUMN deployed_version VARCHAR(40)")
        if not _has_column(engine, "organizations", "technical_note"):
            statements.append("ALTER TABLE organizations ADD COLUMN technical_note TEXT")
        if not _has_column(engine, "organizations", "cloud_provider"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_provider VARCHAR(40) NOT NULL DEFAULT 'local'")
        if not _has_column(engine, "organizations", "cloud_ownership"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_ownership VARCHAR(30) NOT NULL DEFAULT 'client'")
        if not _has_column(engine, "organizations", "cloud_status"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_status VARCHAR(30) NOT NULL DEFAULT 'not_configured'")
        if not _has_column(engine, "organizations", "cloud_account"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_account VARCHAR(255)")
        if not _has_column(engine, "organizations", "cloud_drive_id"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_drive_id VARCHAR(255)")
        if not _has_column(engine, "organizations", "cloud_root_folder_id"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_root_folder_id VARCHAR(255)")
        if not _has_column(engine, "organizations", "cloud_note"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_note TEXT")
        if not _has_column(engine, "organizations", "google_oauth_token"):
            statements.append("ALTER TABLE organizations ADD COLUMN google_oauth_token TEXT")
        if not _has_column(engine, "organizations", "google_connected_at"):
            statements.append("ALTER TABLE organizations ADD COLUMN google_connected_at DATETIME")
        if not _has_column(engine, "organizations", "google_last_test_at"):
            statements.append("ALTER TABLE organizations ADD COLUMN google_last_test_at DATETIME")
        if not _has_column(engine, "organizations", "google_last_error"):
            statements.append("ALTER TABLE organizations ADD COLUMN google_last_error TEXT")
        if not _has_column(engine, "organizations", "cloud_structure_json"):
            statements.append("ALTER TABLE organizations ADD COLUMN cloud_structure_json TEXT")

    # SGQIA 0.9.8.65: exigencia por destinatorio (nulo herda a revisao anterior).
    if _has_column(engine, "document_assignments", "id"):
        if not _has_column(engine, "document_assignments", "require_ack_override"):
            statements.append("ALTER TABLE document_assignments ADD COLUMN require_ack_override BOOLEAN")
        if not _has_column(engine, "document_assignments", "require_training_override"):
            statements.append("ALTER TABLE document_assignments ADD COLUMN require_training_override BOOLEAN")

    if _has_column(engine, "document_revisions", "id"):

        if not _has_column(engine, "document_revisions", "assigned_approver_id"):
            statements.append("ALTER TABLE document_revisions ADD COLUMN assigned_approver_id INTEGER")

    if _has_column(engine, "users", "id"):
        if not _has_column(engine, "users", "deleted_at"):
            statements.append("ALTER TABLE users ADD COLUMN deleted_at DATETIME")
        if not _has_column(engine, "users", "password_changed_at"):
            statements.append("ALTER TABLE users ADD COLUMN password_changed_at DATETIME")
        if not _has_column(engine, "users", "last_login_at"):
            statements.append("ALTER TABLE users ADD COLUMN last_login_at DATETIME")

    # 0.9.32: exclusão lógica de equipamentos; mantém o ID e todos os vínculos.
    if _has_column(engine, "lab_equipment", "id"):
        for col, ddl in (("deleted_at", "DATETIME"), ("deleted_by_id", "INTEGER REFERENCES users(id)"),
                         ("deleted_code", "VARCHAR(80)"), ("deletion_reason", "TEXT")):
            if not _has_column(engine, "lab_equipment", col):
                statements.append(f"ALTER TABLE lab_equipment ADD COLUMN {col} {ddl}")

    if statements:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))
            if any("password_changed_at" in s for s in statements):
                conn.execute(text("UPDATE users SET password_changed_at = COALESCE(created_at, CURRENT_TIMESTAMP) WHERE password_changed_at IS NULL"))

    # 0.9.17: preserve códigos exibidos antes da separação do identificador interno.
    if _has_column(engine, "sgq_corrective_cases", "id"):
        with engine.begin() as conn:
            if not _has_column(conn, "sgq_corrective_cases", "number"):
                conn.execute(text("ALTER TABLE sgq_corrective_cases ADD COLUMN number INTEGER"))
                conn.execute(text("UPDATE sgq_corrective_cases SET number = id"))
            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_corrective_org_number ON sgq_corrective_cases(org_id, number)"))
