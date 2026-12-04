"""SQLite schema, connection helpers, and safe DB file utilities."""

from __future__ import annotations

import sqlite3
from pathlib import Path

CONFIG_FILENAME = ".odoo-graph.json"
DEFAULT_DB_NAME = ".odoo-graph.sqlite"

CORE_MODULES = {
    "base",
    "web",
    "mail",
    "account",
    "account_accountant",
    "stock",
    "stock_account",
    "sale",
    "sale_stock",
    "purchase",
    "purchase_stock",
    "mrp",
    "fleet",
    "crm",
    "hr",
    "point_of_sale",
    "project",
    "website",
}

CORE_REPO_NAMES = {"core", "odoo", "odoo-core", "odoo19-core", "enterprise", "odoo-enterprise"}

SCHEMA_VERSION = "2"
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "tests", "test", "migrations", "static", "i18n"}

SQLITE_MAGIC = b"SQLite format 3\x00"

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS modules (
    name TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    path TEXT NOT NULL,
    depends_json TEXT NOT NULL,
    data_json TEXT NOT NULL,
    load_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    repo TEXT NOT NULL,
    module TEXT NOT NULL,
    kind TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    data_order INTEGER NOT NULL DEFAULT 9999
);

CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    class_name TEXT NOT NULL,
    model_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    inherit_json TEXT NOT NULL,
    inherits_json TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_models_name ON models(model_name);
CREATE INDEX IF NOT EXISTS idx_models_file ON models(file_path);

CREATE TABLE IF NOT EXISTS methods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    model_name TEXT NOT NULL,
    class_name TEXT NOT NULL,
    method_name TEXT NOT NULL,
    signature TEXT NOT NULL,
    decorators_json TEXT NOT NULL,
    depends_json TEXT NOT NULL,
    onchange_json TEXT NOT NULL,
    constrains_json TEXT NOT NULL,
    calls_super INTEGER NOT NULL,
    is_private INTEGER NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_methods_model ON methods(model_name, method_name);
CREATE INDEX IF NOT EXISTS idx_methods_file ON methods(file_path);

CREATE TABLE IF NOT EXISTS fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    model_name TEXT NOT NULL,
    class_name TEXT NOT NULL,
    field_name TEXT NOT NULL,
    field_type TEXT NOT NULL,
    comodel TEXT NOT NULL,
    compute TEXT NOT NULL,
    related TEXT NOT NULL,
    store TEXT NOT NULL,
    company_dependent TEXT NOT NULL,
    groups TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fields_model ON fields(model_name, field_name);
CREATE INDEX IF NOT EXISTS idx_fields_comodel ON fields(comodel);
CREATE INDEX IF NOT EXISTS idx_fields_file ON fields(file_path);

CREATE TABLE IF NOT EXISTS constraints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    model_name TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    definition TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_constraints_model ON constraints(model_name);
CREATE INDEX IF NOT EXISTS idx_constraints_file ON constraints(file_path);

CREATE TABLE IF NOT EXISTS views (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    xml_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    model_name TEXT NOT NULL,
    inherit_id TEXT NOT NULL,
    priority INTEGER NOT NULL,
    mode TEXT NOT NULL,
    groups TEXT NOT NULL,
    data_order INTEGER NOT NULL,
    xpaths_json TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_views_xmlid ON views(xml_id);
CREATE INDEX IF NOT EXISTS idx_views_model ON views(model_name);
CREATE INDEX IF NOT EXISTS idx_views_inherit ON views(inherit_id);
CREATE INDEX IF NOT EXISTS idx_views_file ON views(file_path);

CREATE TABLE IF NOT EXISTS record_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    xml_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    model_name TEXT NOT NULL,
    name TEXT NOT NULL,
    domain_force TEXT NOT NULL,
    groups TEXT NOT NULL,
    is_global INTEGER NOT NULL,
    perms TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rules_model ON record_rules(model_name);
CREATE INDEX IF NOT EXISTS idx_rules_file ON record_rules(file_path);

CREATE TABLE IF NOT EXISTS acls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    xml_id TEXT NOT NULL,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    model_name TEXT NOT NULL,
    group_id TEXT NOT NULL,
    perms TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_acls_model ON acls(model_name);
CREATE INDEX IF NOT EXISTS idx_acls_file ON acls(file_path);

CREATE TABLE IF NOT EXISTS refs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_xml_id TEXT NOT NULL,
    ref_kind TEXT NOT NULL,
    file_path TEXT NOT NULL,
    module TEXT NOT NULL,
    repo TEXT NOT NULL,
    context TEXT NOT NULL,
    line INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refs_target ON refs(target_xml_id);
CREATE INDEX IF NOT EXISTS idx_refs_file ON refs(file_path);
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_SQL)
    return conn


def _short_path(path_str: str) -> str:
    home = str(Path.home())
    if path_str.startswith(home + "/"):
        return "~/" + path_str[len(home) + 1 :]
    return path_str


def _is_sqlite_or_empty(path: Path) -> bool:
    try:
        if path.stat().st_size == 0:
            return True
        with path.open("rb") as fh:
            return fh.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _remove_db_files(db_path: Path) -> None:
    if db_path.exists():
        if not _is_sqlite_or_empty(db_path):
            raise ValueError(f"Refusing to remove non-SQLite file: {db_path}")
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
