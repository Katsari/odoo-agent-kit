"""CLI entry point and config/path resolution for odoo-graph."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .. import __version__
from .formatters import (
    _fmt_context,
    _fmt_diff,
    _fmt_field,
    _fmt_impact,
    _fmt_mro,
    _fmt_refs,
    _fmt_search,
    _fmt_security,
    _fmt_view,
)
from .indexer import auto_refresh_if_stale, build_index, get_stats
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
from .schema import CONFIG_FILENAME, DEFAULT_DB_NAME, _connect


def _find_config(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit
    cur = Path.cwd().resolve()
    for parent in (cur, *cur.parents):
        candidate = parent / CONFIG_FILENAME
        if candidate.is_file():
            return candidate
    return None


def _load_config(config_path: Path | None) -> tuple[dict, Path]:
    if config_path is None or not config_path.is_file():
        return {}, Path.cwd().resolve()
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return (data if isinstance(data, dict) else {}), config_path.parent


def _resolve_db_path(cli_db: Path | None, cfg: dict, cfg_dir: Path) -> Path:
    if cli_db is not None:
        return cli_db.expanduser().resolve()
    env_db = os.environ.get("ODOO_GRAPH_DB")
    if env_db:
        return Path(env_db).expanduser().resolve()
    if cfg.get("db"):
        raw = str(cfg["db"])
        if raw.startswith("~") or Path(raw).is_absolute():
            raise ValueError(f"Config 'db' must be a relative path inside {cfg_dir}: {raw}")
        resolved = (cfg_dir / raw).resolve()
        if not resolved.is_relative_to(cfg_dir.resolve()):
            raise ValueError(f"Config 'db' escapes config directory {cfg_dir}: {raw}")
        return resolved
    cur = Path.cwd().resolve()
    for parent in (cur, *cur.parents):
        candidate = parent / DEFAULT_DB_NAME
        if candidate.is_file():
            return candidate
    return (cur / DEFAULT_DB_NAME).resolve()


def _resolve_repos(
    cli_repos: list[str] | None,
    cli_only: list[str] | None,
    cfg: dict,
    cfg_dir: Path,
) -> list[tuple[str, Path, set[str] | None]]:
    only_map: dict[str, set[str]] = {}
    for spec in cli_only or []:
        if "=" in spec:
            rname, mods = spec.split("=", 1)
            only_map[rname.strip()] = {m.strip() for m in mods.split(",") if m.strip()}

    repos: list[tuple[str, Path, set[str] | None]] = []
    if cli_repos:
        for spec in cli_repos:
            if "=" in spec:
                name, path_s = spec.split("=", 1)
            else:
                p = Path(spec).expanduser().resolve()
                name, path_s = p.name, str(p)
            repos.append((name, Path(path_s).expanduser().resolve(), only_map.get(name)))
        return repos

    if cfg.get("repos"):
        for entry in cfg["repos"]:
            if isinstance(entry, str):
                p = Path(entry).expanduser()
                p = p.resolve() if p.is_absolute() else (cfg_dir / p).resolve()
                repos.append((p.name, p, only_map.get(p.name)))
            elif isinstance(entry, dict) and entry.get("path"):
                p = Path(entry["path"]).expanduser()
                p = p.resolve() if p.is_absolute() else (cfg_dir / p).resolve()
                name = str(entry.get("name") or p.name)
                allow = only_map.get(name)
                if allow is None and entry.get("modules"):
                    allow = {str(m) for m in entry["modules"]}
                repos.append((name, p, allow))
        return repos

    cwd = Path.cwd().resolve()
    return [(cwd.name, cwd, only_map.get(cwd.name))]


def main(argv: list[str] | None = None) -> int:
    # Allow global flags both before and after the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", type=Path, default=argparse.SUPPRESS, help=f"SQLite index path (default: {DEFAULT_DB_NAME} or ODOO_GRAPH_DB)")
    common.add_argument("--config", type=Path, default=argparse.SUPPRESS, help=f"Optional config JSON (auto-discovers {CONFIG_FILENAME})")
    common.add_argument("--no-refresh", action="store_true", default=argparse.SUPPRESS, help="Skip automatic staleness refresh before querying")

    parser = argparse.ArgumentParser(prog="odoo-graph", description="Offline Odoo AST + XML SQLite code graph.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--db", type=Path, default=None, help=f"SQLite index path (default: {DEFAULT_DB_NAME} or ODOO_GRAPH_DB)")
    parser.add_argument("--config", type=Path, default=None, help=f"Optional config JSON (auto-discovers {CONFIG_FILENAME})")
    parser.add_argument("--no-refresh", action="store_true", default=False, help="Skip automatic staleness refresh before querying")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", parents=[common], help="Build or incrementally update the SQLite index.")
    p_build.add_argument("--rebuild", action="store_true", help="Drop and rebuild the index from scratch.")
    p_build.add_argument("--repo", action="append", help="Addon directory as NAME=/path or /path (repeatable).")
    p_build.add_argument("--only", action="append", help="Limit modules for a repo as NAME=mod1,mod2 (repeatable).")
    p_build.add_argument("--json", action="store_true")

    p_stats = sub.add_parser("stats", parents=[common], help="Show index statistics.")
    p_stats.add_argument("--json", action="store_true")

    p_mro = sub.add_parser("mro", parents=[common], help="Show model inheritance chain (and optional method overrides) in load order.")
    p_mro.add_argument("model", help="Odoo model name, e.g. account.move")
    p_mro.add_argument("method", nargs="?", help="Optional method name, e.g. action_post")
    p_mro.add_argument("--repo", default=None, help="Filter to a single indexed repo name")
    p_mro.add_argument("--custom-only", action="store_true", help="Exclude core Odoo modules")
    p_mro.add_argument("--limit", type=int, default=0, help="Max entries to show in text mode (0 = all)")
    p_mro.add_argument("--json", action="store_true")

    p_field = sub.add_parser("field", parents=[common], help="Show field definitions/overrides and @api.depends/@onchange/@constrains.")
    p_field.add_argument("target", help="model.field (e.g. account.move.amount_total) or model name")
    p_field.add_argument("field_name", nargs="?", help="Field name if target was just the model name")
    p_field.add_argument("--limit", type=int, default=25, help="Max items per section in text mode (0 = all)")
    p_field.add_argument("--json", action="store_true")

    p_view = sub.add_parser("view", parents=[common], help="Show ir.ui.view inheritance tree and xpath overrides.")
    p_view.add_argument("target", help="xml_id (e.g. account.view_move_form) or model name (e.g. account.move)")
    p_view.add_argument("--repo", default=None, help="Filter overrides to a single indexed repo name")
    p_view.add_argument("--custom-only", action="store_true", help="Exclude core Odoo view overrides")
    p_view.add_argument("--limit", type=int, default=40, help="Max view nodes to show in text mode (0 = all)")
    p_view.add_argument("--json", action="store_true")

    p_sec = sub.add_parser("security", parents=[common], help="Show ACLs, record rules, field groups, and constraints for a model.")
    p_sec.add_argument("model", help="Odoo model name, e.g. account.move")
    p_sec.add_argument("--limit", type=int, default=25, help="Max items per section in text mode (0 = all)")
    p_sec.add_argument("--json", action="store_true")

    p_imp = sub.add_parser("impact", parents=[common], help="Show change blast radius for a model, field, or method.")
    p_imp.add_argument("target", help="model (e.g. account.move) or model.member (e.g. account.move.action_post)")
    p_imp.add_argument("member", nargs="?", help="Optional field or method name if target is a model")
    p_imp.add_argument("--limit", type=int, default=25, help="Max items per section in text mode (0 = all)")
    p_imp.add_argument("--json", action="store_true")

    p_ctx = sub.add_parser("context", parents=[common], help="One-shot orientation summary for a model.")
    p_ctx.add_argument("model", help="Odoo model name, e.g. account.move")
    p_ctx.add_argument("--repo", default=None, help="Filter to a single indexed repo name")
    p_ctx.add_argument("--custom-only", action="store_true", help="Exclude core Odoo modules from MRO")
    p_ctx.add_argument("--limit", type=int, default=20, help="Max items per section in text mode (0 = all)")
    p_ctx.add_argument("--json", action="store_true")

    p_srch = sub.add_parser("search", parents=[common], help="Search models, methods, fields, and views by substring.")
    p_srch.add_argument("query", help="Substring to search for")
    p_srch.add_argument("--kind", choices=["model", "method", "field", "view"], help="Limit to one symbol kind")
    p_srch.add_argument("--limit", type=int, default=30, help="Max results per kind (default: 30)")
    p_srch.add_argument("--json", action="store_true")

    p_refs = sub.add_parser("refs", parents=[common], help="Find Python, XML, and ACL references to an XML ID or security group.")
    p_refs.add_argument("target", help="Qualified XML ID (e.g. account.group_account_manager) or suffix")
    p_refs.add_argument("--limit", type=int, default=30, help="Max references to show in text mode (0 = all)")
    p_refs.add_argument("--json", action="store_true")

    p_diff = sub.add_parser("diff", parents=[common], help="Show blast radius for git-changed files.")
    p_diff.add_argument("base", nargs="?", default="HEAD", help="Git ref to diff against (default: HEAD)")
    p_diff.add_argument("--repo-dir", type=Path, default=None, help="Git repository directory (default: cwd or indexed repos)")
    p_diff.add_argument("--limit", type=int, default=25, help="Max items per section in text mode (0 = all)")
    p_diff.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    if args.config is not None and not args.config.is_file():
        print(f"Config not found: {args.config}", file=sys.stderr)
        return 2

    cfg_path = _find_config(args.config)
    cfg, cfg_dir = _load_config(cfg_path)
    try:
        db_path = _resolve_db_path(args.db, cfg, cfg_dir)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.cmd == "build":
        repos = _resolve_repos(args.repo, args.only, cfg, cfg_dir)
        try:
            stats = build_index(db_path, repos, rebuild=args.rebuild)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(stats, indent=2))
        else:
            c = stats["counts"]
            print(
                f"Indexed {stats['db_path']} ({stats['db_size_kb']} KB): "
                f"{c['modules']} modules, {c['models']} model classes, {c['methods']} methods, "
                f"{c['fields']} fields, {c['views']} views, {c['record_rules']} rules, {c['acls']} ACLs, {c['refs']} refs "
                f"(parsed={stats['parsed_files']}, skipped={stats['skipped_files']}, removed={stats['removed_files']})"
            )
        return 0

    if not db_path.exists():
        print(
            f"Index not found at {db_path}. Run 'odoo-graph build' or set ODOO_GRAPH_DB / --db / --config.",
            file=sys.stderr,
        )
        return 2

    if not args.no_refresh:
        auto_refresh_if_stale(db_path)

    conn = _connect(db_path)
    try:
        if args.cmd == "stats":
            data = get_stats(conn, db_path)
            if args.json:
                print(json.dumps(data, indent=2))
            else:
                c = data["counts"]
                print(
                    f"DB: {data['db_path']} ({data['db_size_kb']} KB, built {data['built_at']})\n"
                    f"Modules: {c['modules']} | Files: {c['files']} | Models: {c['models']} | "
                    f"Methods: {c['methods']} | Fields: {c['fields']} | Constraints: {c['constraints']} | "
                    f"Views: {c['views']} | Rules: {c['record_rules']} | ACLs: {c['acls']} | Refs: {c['refs']}"
                )
        elif args.cmd == "mro":
            data = query_mro(conn, args.model, args.method, repo=args.repo, custom_only=args.custom_only)
            print(json.dumps(data, indent=2) if args.json else _fmt_mro(data, args.limit))
        elif args.cmd == "field":
            if args.field_name:
                model_name, field_name = args.target, args.field_name
            elif "." in args.target:
                model_name, field_name = args.target.rsplit(".", 1)
            else:
                print("Usage: field <model>.<field> or field <model> <field>", file=sys.stderr)
                return 2
            data = query_field(conn, model_name, field_name)
            print(json.dumps(data, indent=2) if args.json else _fmt_field(data, args.limit))
        elif args.cmd == "view":
            data = query_view(conn, args.target, repo=args.repo, custom_only=args.custom_only)
            print(json.dumps(data, indent=2) if args.json else _fmt_view(data, args.limit))
        elif args.cmd == "security":
            data = query_security(conn, args.model)
            print(json.dumps(data, indent=2) if args.json else _fmt_security(data, args.limit))
        elif args.cmd == "impact":
            if args.member:
                model_name, member = args.target, args.member
            else:
                exists_as_model = conn.execute(
                    "SELECT 1 FROM models WHERE model_name = ? LIMIT 1", (args.target,)
                ).fetchone()
                if exists_as_model or "." not in args.target:
                    model_name, member = args.target, None
                else:
                    model_name, member = args.target.rsplit(".", 1)
            data = query_impact(conn, model_name, member)
            print(json.dumps(data, indent=2) if args.json else _fmt_impact(data, args.limit))
        elif args.cmd == "context":
            data = query_context(conn, args.model, repo=args.repo, custom_only=args.custom_only)
            print(json.dumps(data, indent=2) if args.json else _fmt_context(data, args.limit))
        elif args.cmd == "search":
            data = query_search(conn, args.query, args.kind, args.limit)
            print(json.dumps(data, indent=2) if args.json else _fmt_search(data))
        elif args.cmd == "refs":
            data = query_refs(conn, args.target)
            print(json.dumps(data, indent=2) if args.json else _fmt_refs(data, args.limit))
        elif args.cmd == "diff":
            try:
                data = query_diff(conn, base=args.base, repo_dir=args.repo_dir)
            except RuntimeError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(json.dumps(data, indent=2) if args.json else _fmt_diff(data, args.limit))
    finally:
        conn.close()
    return 0
