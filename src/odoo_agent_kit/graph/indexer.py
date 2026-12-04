"""Incremental SQLite indexer and staleness-based auto-refresh."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .parsers import (
    _qualify_xml_id,
    _resolve_model_ref,
    discover_modules,
    parse_acl_csv,
    parse_python_file,
    parse_xml_file,
)
from .schema import SCHEMA_VERSION, SKIP_DIRS, _connect, _remove_db_files, _short_path


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _collect_module_files(mod_info: dict) -> list[tuple[Path, str, int]]:
    """Return [(file_path, kind, data_order)] for one Odoo module."""
    mod_dir: Path = mod_info["path"]
    mod_root = mod_dir.resolve()
    files: list[tuple[Path, str, int]] = []
    seen: set[Path] = set()

    for idx, rel in enumerate(mod_info["data"]):
        if Path(rel).is_absolute():
            continue
        p = (mod_dir / rel).resolve()
        if not p.is_relative_to(mod_root) or not p.is_file() or p in seen:
            continue
        if p.suffix == ".xml":
            files.append((p, "xml", idx))
            seen.add(p)
        elif p.name == "ir.model.access.csv":
            files.append((p, "csv", idx))
            seen.add(p)

    for dirpath, dirnames, filenames in os.walk(mod_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            p = (Path(dirpath) / fname).resolve()
            if p in seen or not p.is_relative_to(mod_root):
                continue
            if fname == "__manifest__.py":
                continue
            if fname.endswith(".py"):
                files.append((p, "py", 9999))
                seen.add(p)
            elif fname == "ir.model.access.csv":
                files.append((p, "csv", 9999))
                seen.add(p)
            elif fname.endswith(".xml") and Path(dirpath).name in (
                "views",
                "security",
                "data",
                "wizard",
                "wizards",
                "report",
                "reports",
            ):
                files.append((p, "xml", 9999))
                seen.add(p)

    return files


def _delete_file_rows(conn: sqlite3.Connection, file_path: str) -> None:
    for table in ("models", "methods", "fields", "constraints", "views", "record_rules", "acls", "refs", "files"):
        col = "path" if table == "files" else "file_path"
        conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (file_path,))


def get_stats(conn: sqlite3.Connection, db_path: Path) -> dict:
    counts = {}
    for table in ("modules", "files", "models", "methods", "fields", "constraints", "views", "record_rules", "acls", "refs"):
        counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta")}
    return {
        "db_path": _short_path(str(db_path)),
        "db_size_kb": round(db_path.stat().st_size / 1024, 1) if db_path.exists() else 0.0,
        "built_at": meta.get("built_at", ""),
        "counts": counts,
    }


def _needs_schema_rebuild(db_path: Path) -> bool:
    if not db_path.exists():
        return False
    try:
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        conn.close()
        return row is None or row["value"] != SCHEMA_VERSION
    except sqlite3.Error:
        return True


def build_index(
    db_path: Path,
    repos: list[tuple[str, Path, set[str] | None]],
    rebuild: bool = False,
) -> dict:
    if (rebuild or _needs_schema_rebuild(db_path)) and db_path.exists():
        _remove_db_files(db_path)
        rebuild = True

    conn = _connect(db_path)
    present_repos = [(n, p, a) for n, p, a in repos if p.is_dir()]
    present_repo_names = {n for n, _, _ in present_repos}
    modules = discover_modules(present_repos)

    existing: dict[str, tuple[str, int, int, int, str]] = {}
    if not rebuild:
        for row in conn.execute("SELECT path, sha256, mtime_ns, size, data_order, repo FROM files"):
            existing[row["path"]] = (
                row["sha256"],
                row["mtime_ns"],
                row["size"],
                row["data_order"],
                row["repo"],
            )

    if rebuild:
        conn.execute("DELETE FROM modules")
    elif present_repo_names:
        placeholders = ",".join("?" for _ in present_repo_names)
        conn.execute(f"DELETE FROM modules WHERE repo IN ({placeholders})", tuple(present_repo_names))

    conn.executemany(
        "INSERT OR REPLACE INTO modules(name, repo, path, depends_json, data_json, load_order) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                m["name"],
                m["repo"],
                str(m["path"]),
                json.dumps(m["depends"]),
                json.dumps(m["data"]),
                m["load_order"],
            )
            for m in modules.values()
        ],
    )

    current_paths: set[str] = set()
    parsed_count = 0
    skipped_count = 0

    for mod_name, mod_info in sorted(modules.items(), key=lambda kv: kv[1]["load_order"]):
        repo = mod_info["repo"]
        for fpath, kind, data_order in _collect_module_files(mod_info):
            spath = str(fpath)
            current_paths.add(spath)
            try:
                stat = fpath.stat()
            except OSError:
                continue

            prev = existing.get(spath)
            if prev is not None and prev[1] == stat.st_mtime_ns and prev[2] == stat.st_size and prev[3] == data_order:
                skipped_count += 1
                continue

            try:
                sha = _file_sha256(fpath)
            except OSError:
                continue

            if prev is not None and prev[0] == sha and prev[3] == data_order:
                conn.execute(
                    "UPDATE files SET mtime_ns = ?, size = ? WHERE path = ?",
                    (stat.st_mtime_ns, stat.st_size, spath),
                )
                skipped_count += 1
                continue

            _delete_file_rows(conn, spath)
            conn.execute(
                "INSERT INTO files(path, repo, module, kind, sha256, mtime_ns, size, data_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (spath, repo, mod_name, kind, sha, stat.st_mtime_ns, stat.st_size, data_order),
            )

            if kind == "py":
                data = parse_python_file(fpath, repo, mod_name)
                if data["models"]:
                    conn.executemany(
                        "INSERT INTO models(file_path, module, repo, class_name, model_name, kind, inherit_json, inherits_json, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        data["models"],
                    )
                if data["methods"]:
                    conn.executemany(
                        "INSERT INTO methods(file_path, module, repo, model_name, class_name, method_name, signature, "
                        "decorators_json, depends_json, onchange_json, constrains_json, calls_super, is_private, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        data["methods"],
                    )
                if data["fields"]:
                    conn.executemany(
                        "INSERT INTO fields(file_path, module, repo, model_name, class_name, field_name, field_type, "
                        "comodel, compute, related, store, company_dependent, groups, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        data["fields"],
                    )
                if data["constraints"]:
                    conn.executemany(
                        "INSERT INTO constraints(file_path, module, repo, model_name, name, kind, definition, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        data["constraints"],
                    )
                if data["refs"]:
                    conn.executemany(
                        "INSERT INTO refs(target_xml_id, ref_kind, file_path, module, repo, context, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        data["refs"],
                    )
            elif kind == "xml":
                data = parse_xml_file(fpath, repo, mod_name, data_order)
                if data["views"]:
                    conn.executemany(
                        "INSERT INTO views(xml_id, file_path, module, repo, model_name, inherit_id, priority, mode, "
                        "groups, data_order, xpaths_json, line) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        data["views"],
                    )
                if data["rules"]:
                    conn.executemany(
                        "INSERT INTO record_rules(xml_id, file_path, module, repo, model_ref, model_name, name, "
                        "domain_force, groups, is_global, perms, line) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        data["rules"],
                    )
                if data["refs"]:
                    conn.executemany(
                        "INSERT INTO refs(target_xml_id, ref_kind, file_path, module, repo, context, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        data["refs"],
                    )
            elif kind == "csv":
                rows = parse_acl_csv(fpath, repo, mod_name)
                if rows:
                    conn.executemany(
                        "INSERT INTO acls(xml_id, file_path, module, repo, model_ref, model_name, group_id, perms, line) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                    acl_refs = [
                        (_qualify_xml_id(r[6], mod_name), "acl_group", r[1], mod_name, repo, r[0], r[8])
                        for r in rows
                        if r[6]
                    ]
                    if acl_refs:
                        conn.executemany(
                            "INSERT INTO refs(target_xml_id, ref_kind, file_path, module, repo, context, line) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            acl_refs,
                        )

            parsed_count += 1

    # Only drop missing files belonging to repos present on disk so offline snapshots stay intact.
    removed = {p for p, info in existing.items() if info[4] in present_repo_names and p not in current_paths}
    for old_path in removed:
        _delete_file_rows(conn, old_path)

    # Map XML model_id refs (e.g. model_account_move) back to exact model names after Python indexing.
    ref_lookup: dict[str, str] = {}
    for row in conn.execute("SELECT DISTINCT model_name FROM models"):
        mname = row["model_name"]
        ref_lookup[f"model_{mname.replace('.', '_')}"] = mname

    for table in ("record_rules", "acls"):
        updates: list[tuple[str, int]] = []
        for row in conn.execute(f"SELECT id, model_ref, model_name FROM {table}"):
            resolved = _resolve_model_ref(row["model_ref"], ref_lookup)
            if resolved != row["model_name"]:
                updates.append((resolved, row["id"]))
        if updates:
            conn.executemany(f"UPDATE {table} SET model_name = ? WHERE id = ?", updates)

    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    repos_spec = [
        {"name": n, "path": str(p), "modules": sorted(a) if a is not None else None}
        for n, p, a in repos
    ]
    conn.executemany(
        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
        [
            ("schema_version", SCHEMA_VERSION),
            ("built_at", built_at),
            ("repos", json.dumps([f"{n}={p}" for n, p, _ in repos])),
            ("repos_spec", json.dumps(repos_spec)),
        ],
    )
    conn.commit()
    stats = get_stats(conn, db_path)
    stats["parsed_files"] = parsed_count
    stats["skipped_files"] = skipped_count
    stats["removed_files"] = len(removed)
    conn.close()
    return stats


def _load_stored_repos(conn: sqlite3.Connection) -> list[tuple[str, Path, set[str] | None]]:
    row = conn.execute("SELECT value FROM meta WHERE key = 'repos_spec'").fetchone()
    if not row:
        return []
    try:
        items = json.loads(row["value"])
    except json.JSONDecodeError:
        return []
    repos: list[tuple[str, Path, set[str] | None]] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("path"):
            continue
        mods = {str(m) for m in item["modules"]} if item.get("modules") is not None else None
        repos.append((str(item["name"]), Path(item["path"]), mods))
    return repos


def auto_refresh_if_stale(db_path: Path) -> bool:
    """Incrementally refresh the index if any tracked local repo file changed, was added, or was removed."""
    if not db_path.exists():
        return False
    if _needs_schema_rebuild(db_path):
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            repos = _load_stored_repos(conn)
        except sqlite3.Error:
            repos = []
        finally:
            conn.close()
        if repos:
            build_index(db_path, repos, rebuild=True)
            return True
        return False

    conn = _connect(db_path)
    try:
        repos = _load_stored_repos(conn)
        present_repos = [(n, p, a) for n, p, a in repos if p.is_dir()]
        if not present_repos:
            return False

        present_names = {n for n, _, _ in present_repos}
        indexed: dict[str, tuple[int, int, int]] = {}
        for row in conn.execute("SELECT path, mtime_ns, size, data_order, repo FROM files"):
            if row["repo"] in present_names:
                indexed[row["path"]] = (row["mtime_ns"], row["size"], row["data_order"])

        modules = discover_modules(present_repos)
        current: set[str] = set()
        stale = False
        for mod_info in modules.values():
            for fpath, _kind, data_order in _collect_module_files(mod_info):
                spath = str(fpath)
                current.add(spath)
                prev = indexed.get(spath)
                if prev is None:
                    stale = True
                    break
                try:
                    st = fpath.stat()
                except OSError:
                    stale = True
                    break
                if (st.st_mtime_ns, st.st_size, data_order) != prev:
                    stale = True
                    break
            if stale:
                break

        if not stale and current != set(indexed):
            stale = True
    finally:
        conn.close()

    if stale:
        build_index(db_path, repos, rebuild=False)
        return True
    return False
