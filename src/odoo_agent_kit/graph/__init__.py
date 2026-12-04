"""Offline Odoo AST + XML SQLite code graph for developers and AI coding agents."""

from .cli import _find_config, _load_config, _resolve_db_path, _resolve_repos, main
from .indexer import auto_refresh_if_stale, build_index, get_stats
from .parsers import discover_modules, parse_acl_csv, parse_python_file, parse_xml_file
from .queries import (
    query_context,
    query_diff,
    query_field,
    query_impact,
    query_mro,
    query_refs,
    query_search,
    query_security,
    query_view,
)
from .schema import CONFIG_FILENAME, CORE_MODULES, DEFAULT_DB_NAME, SCHEMA_SQL, SCHEMA_VERSION, _connect

__all__ = [
    "CONFIG_FILENAME",
    "CORE_MODULES",
    "DEFAULT_DB_NAME",
    "SCHEMA_SQL",
    "SCHEMA_VERSION",
    "_connect",
    "_find_config",
    "_load_config",
    "_resolve_db_path",
    "_resolve_repos",
    "auto_refresh_if_stale",
    "build_index",
    "discover_modules",
    "get_stats",
    "main",
    "parse_acl_csv",
    "parse_python_file",
    "parse_xml_file",
    "query_context",
    "query_diff",
    "query_field",
    "query_impact",
    "query_mro",
    "query_refs",
    "query_search",
    "query_security",
    "query_view",
]
