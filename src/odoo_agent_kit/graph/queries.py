"""SQLite query functions for odoo-graph."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections import defaultdict
from pathlib import Path

from .indexer import _load_stored_repos
from .schema import CORE_MODULES, CORE_REPO_NAMES, _short_path


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_core(module: str, repo: str) -> bool:
    return repo.lower() in CORE_REPO_NAMES or module in CORE_MODULES


def query_mro(
    conn: sqlite3.Connection,
    model_name: str,
    method_name: str | None = None,
    repo: str | None = None,
    custom_only: bool = False,
) -> dict:
    def _filter_items(items: list[dict]) -> list[dict]:
        if repo:
            return [it for it in items if it["repo"] == repo]
        if custom_only:
            return [it for it in items if not _is_core(it["module"], it["repo"])]
        return items

    if method_name:
        rows = conn.execute(
            """
            SELECT m.module, m.repo, mod.load_order, m.class_name, m.method_name,
                   m.signature, m.decorators_json, m.calls_super, m.is_private, m.file_path, m.line
            FROM methods m
            JOIN modules mod ON mod.name = m.module
            WHERE m.model_name = ? AND m.method_name = ?
            ORDER BY mod.load_order ASC, m.file_path ASC, m.line ASC
            """,
            (model_name, method_name),
        ).fetchall()
        items = [
            {
                "load_order": r["load_order"],
                "module": r["module"],
                "repo": r["repo"],
                "class_name": r["class_name"],
                "method_name": r["method_name"],
                "signature": r["signature"],
                "decorators": json.loads(r["decorators_json"]),
                "calls_super": bool(r["calls_super"]),
                "is_private": bool(r["is_private"]),
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
            for r in rows
        ]
        return {"model": model_name, "method": method_name, "items": _filter_items(items)}

    rows = conn.execute(
        """
        SELECT md.module, md.repo, mod.load_order, md.class_name, md.kind,
               md.inherit_json, md.inherits_json, md.file_path, md.line
        FROM models md
        JOIN modules mod ON mod.name = md.module
        WHERE md.model_name = ?
        ORDER BY mod.load_order ASC, md.file_path ASC, md.line ASC
        """,
        (model_name,),
    ).fetchall()
    items = [
        {
            "load_order": r["load_order"],
            "module": r["module"],
            "repo": r["repo"],
            "class_name": r["class_name"],
            "kind": r["kind"],
            "inherit": json.loads(r["inherit_json"]),
            "inherits": json.loads(r["inherits_json"]),
            "file": _short_path(r["file_path"]),
            "line": r["line"],
        }
        for r in rows
    ]
    return {"model": model_name, "method": None, "items": _filter_items(items)}


def _dep_matches_field(dep: str, field_name: str) -> bool:
    return dep == field_name or field_name in dep.split(".")


def query_field(conn: sqlite3.Connection, model_name: str, field_name: str) -> dict:
    def_rows = conn.execute(
        """
        SELECT f.module, f.repo, mod.load_order, f.class_name, f.field_type, f.comodel,
               f.compute, f.related, f.store, f.company_dependent, f.groups, f.file_path, f.line
        FROM fields f
        JOIN modules mod ON mod.name = f.module
        WHERE f.model_name = ? AND f.field_name = ?
        ORDER BY mod.load_order ASC, f.file_path ASC, f.line ASC
        """,
        (model_name, field_name),
    ).fetchall()
    definitions = [
        {
            "load_order": r["load_order"],
            "module": r["module"],
            "repo": r["repo"],
            "class_name": r["class_name"],
            "field_type": r["field_type"],
            "comodel": r["comodel"],
            "compute": r["compute"],
            "related": r["related"],
            "store": r["store"],
            "company_dependent": r["company_dependent"],
            "groups": r["groups"],
            "file": _short_path(r["file_path"]),
            "line": r["line"],
        }
        for r in def_rows
    ]

    meth_rows = conn.execute(
        """
        SELECT m.module, m.repo, mod.load_order, m.class_name, m.method_name,
               m.depends_json, m.onchange_json, m.constrains_json, m.file_path, m.line
        FROM methods m
        JOIN modules mod ON mod.name = m.module
        WHERE m.model_name = ?
          AND (m.depends_json != '[]' OR m.onchange_json != '[]' OR m.constrains_json != '[]')
        ORDER BY mod.load_order ASC, m.file_path ASC, m.line ASC
        """,
        (model_name,),
    ).fetchall()

    reactions: list[dict] = []
    for r in meth_rows:
        matched: list[str] = []
        for kind, col in (("depends", "depends_json"), ("onchange", "onchange_json"), ("constrains", "constrains_json")):
            vals = json.loads(r[col])
            hits = [v for v in vals if _dep_matches_field(v, field_name)]
            if hits:
                matched.append(f"@api.{kind}({', '.join(hits)})")
        if matched:
            reactions.append(
                {
                    "load_order": r["load_order"],
                    "module": r["module"],
                    "repo": r["repo"],
                    "class_name": r["class_name"],
                    "method_name": r["method_name"],
                    "triggers": matched,
                    "file": _short_path(r["file_path"]),
                    "line": r["line"],
                }
            )

    # Cross-model related= fields pointing to this model's field (e.g. related='move_id.foreign_rate').
    rel_suffix = f"%.{_escape_like(field_name)}"
    rel_candidates = conn.execute(
        """
        SELECT f.module, f.repo, mod.load_order, f.model_name, f.field_name, f.field_type,
               f.related, f.store, f.file_path, f.line
        FROM fields f
        JOIN modules mod ON mod.name = f.module
        WHERE f.related != '' AND (f.related LIKE ? ESCAPE '\\' OR (f.model_name = ? AND f.related = ?))
        ORDER BY mod.load_order ASC, f.model_name ASC, f.line ASC
        """,
        (rel_suffix, model_name, field_name),
    ).fetchall()

    related_fields: list[dict] = []
    comodel_cache: dict[tuple[str, str], set[str]] = {}
    for r in rel_candidates:
        rel_expr = r["related"]
        parts = rel_expr.split(".")
        if parts[-1] != field_name:
            continue
        if len(parts) == 1:
            if r["model_name"] != model_name:
                continue
        elif len(parts) == 2:
            key = (r["model_name"], parts[0])
            if key not in comodel_cache:
                comodel_cache[key] = {
                    row["comodel"]
                    for row in conn.execute(
                        "SELECT DISTINCT comodel FROM fields WHERE model_name = ? AND field_name = ? AND comodel != ''",
                        key,
                    ).fetchall()
                }
            comodels = comodel_cache[key]
            # Skip when the relation's comodel is known and does not match this model.
            if comodels and model_name not in comodels:
                continue
        related_fields.append(
            {
                "load_order": r["load_order"],
                "module": r["module"],
                "repo": r["repo"],
                "model_name": r["model_name"],
                "field_name": r["field_name"],
                "field_type": r["field_type"],
                "related": rel_expr,
                "store": r["store"],
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
        )

    return {
        "model": model_name,
        "field": field_name,
        "definitions": definitions,
        "reactions": reactions,
        "related_fields": related_fields,
    }


_VIEW_SELECT = """
SELECT v.id, v.xml_id, v.module, v.repo, mod.load_order, v.model_name, v.inherit_id,
       v.priority, v.mode, v.groups, v.data_order, v.xpaths_json, v.file_path, v.line
FROM views v
JOIN modules mod ON mod.name = v.module
"""
_VIEW_ORDER = "ORDER BY mod.load_order ASC, v.data_order ASC, v.priority ASC, v.line ASC"


def _row_to_view(r: sqlite3.Row) -> dict:
    return {
        "xml_id": r["xml_id"],
        "module": r["module"],
        "repo": r["repo"],
        "load_order": r["load_order"],
        "model_name": r["model_name"],
        "inherit_id": r["inherit_id"],
        "priority": r["priority"],
        "mode": r["mode"],
        "groups": r["groups"],
        "data_order": r["data_order"],
        "xpaths": json.loads(r["xpaths_json"]),
        "file": _short_path(r["file_path"]),
        "line": r["line"],
    }


def query_view(
    conn: sqlite3.Connection,
    target: str,
    repo: str | None = None,
    custom_only: bool = False,
) -> dict:
    """Resolve views by xml_id (exact or suffix) or model_name, with recursive inherit_id tree."""
    root_rows = conn.execute(f"{_VIEW_SELECT} WHERE v.xml_id = ? {_VIEW_ORDER}", (target,)).fetchall()
    if not root_rows:
        model_rows = conn.execute(f"{_VIEW_SELECT} WHERE v.model_name = ? {_VIEW_ORDER}", (target,)).fetchall()
        if model_rows:
            inherit_ids = {r["inherit_id"] for r in model_rows if r["inherit_id"]}
            existing_parents: set[str] = set()
            if inherit_ids:
                placeholders = ",".join("?" for _ in inherit_ids)
                for p in conn.execute(f"SELECT DISTINCT xml_id FROM views WHERE xml_id IN ({placeholders})", tuple(inherit_ids)):
                    existing_parents.add(p["xml_id"])
            primaries = [r for r in model_rows if not r["inherit_id"] or r["inherit_id"] not in existing_parents]
            root_rows = primaries if primaries else model_rows
        else:
            suffix = f"%.{_escape_like(target)}"
            root_rows = conn.execute(
                f"{_VIEW_SELECT} WHERE v.xml_id LIKE ? ESCAPE '\\' {_VIEW_ORDER}",
                (suffix,),
            ).fetchall()

    if not root_rows:
        return {"target": target, "trees": [], "hidden_count": 0}

    root_xml_ids = sorted({r["xml_id"] for r in root_rows if r["xml_id"]})
    children: dict[str, list[dict]] = defaultdict(list)

    if root_xml_ids:
        placeholders = ",".join("?" for _ in root_xml_ids)
        desc_rows = conn.execute(
            f"""
            WITH RECURSIVE tree(xml_id) AS (
                SELECT xml_id FROM views WHERE xml_id IN ({placeholders})
                UNION
                SELECT v.xml_id FROM views v JOIN tree t ON v.inherit_id = t.xml_id
            )
            {_VIEW_SELECT}
            WHERE v.inherit_id IN (SELECT xml_id FROM tree)
            {_VIEW_ORDER}
            """,
            tuple(root_xml_ids),
        ).fetchall()
        for r in desc_rows:
            children[r["inherit_id"]].append(_row_to_view(r))

    filtering = bool(repo or custom_only)

    def _matches(node: dict) -> bool:
        if repo:
            return node["repo"] == repo
        if custom_only:
            return not _is_core(node["module"], node["repo"])
        return True

    hidden_count = 0

    def build_tree(node: dict, seen: set[str], is_root: bool = False) -> dict | None:
        nonlocal hidden_count
        out = dict(node)
        kids: list[dict] = []
        if node["xml_id"] not in seen:
            seen2 = seen | {node["xml_id"]}
            for child in children.get(node["xml_id"], []):
                built = build_tree(child, seen2, is_root=False)
                if built is not None:
                    kids.append(built)
        out["children"] = kids
        if filtering and not _matches(node):
            if kids or is_root:
                # Keep anchor header so custom descendants stay rooted, without dumping core xpaths.
                out["xpaths"] = []
                out["stub"] = True
                return out
            hidden_count += 1
            return None
        return out

    trees = []
    for r in root_rows:
        built = build_tree(_row_to_view(r), set(), is_root=True)
        if built is not None:
            trees.append(built)
    return {"target": target, "trees": trees, "hidden_count": hidden_count}


def query_security(conn: sqlite3.Connection, model_name: str) -> dict:
    acl_rows = conn.execute(
        """
        SELECT a.xml_id, a.module, a.repo, mod.load_order, a.group_id, a.perms, a.file_path, a.line
        FROM acls a
        JOIN modules mod ON mod.name = a.module
        WHERE a.model_name = ?
        ORDER BY mod.load_order ASC, a.line ASC
        """,
        (model_name,),
    ).fetchall()
    rule_rows = conn.execute(
        """
        SELECT r.xml_id, r.module, r.repo, mod.load_order, r.name, r.domain_force,
               r.groups, r.is_global, r.perms, r.file_path, r.line
        FROM record_rules r
        JOIN modules mod ON mod.name = r.module
        WHERE r.model_name = ?
        ORDER BY mod.load_order ASC, r.line ASC
        """,
        (model_name,),
    ).fetchall()
    fg_rows = conn.execute(
        """
        SELECT f.module, f.repo, mod.load_order, f.field_name, f.groups, f.file_path, f.line
        FROM fields f
        JOIN modules mod ON mod.name = f.module
        WHERE f.model_name = ? AND f.groups != ''
        ORDER BY mod.load_order ASC, f.line ASC
        """,
        (model_name,),
    ).fetchall()
    con_rows = conn.execute(
        """
        SELECT c.module, c.repo, mod.load_order, c.name, c.kind, c.definition, c.file_path, c.line
        FROM constraints c
        JOIN modules mod ON mod.name = c.module
        WHERE c.model_name = ?
        ORDER BY mod.load_order ASC, c.line ASC
        """,
        (model_name,),
    ).fetchall()
    return {
        "model": model_name,
        "acls": [
            {
                "xml_id": r["xml_id"],
                "module": r["module"],
                "repo": r["repo"],
                "group": r["group_id"] or "(all users)",
                "perms": r["perms"],
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
            for r in acl_rows
        ],
        "record_rules": [
            {
                "xml_id": r["xml_id"],
                "module": r["module"],
                "repo": r["repo"],
                "name": r["name"],
                "domain_force": r["domain_force"],
                "groups": r["groups"],
                "is_global": bool(r["is_global"]),
                "perms": r["perms"],
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
            for r in rule_rows
        ],
        "field_groups": [
            {
                "module": r["module"],
                "field": r["field_name"],
                "groups": r["groups"],
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
            for r in fg_rows
        ],
        "constraints": [
            {
                "module": r["module"],
                "name": r["name"],
                "kind": r["kind"],
                "definition": r["definition"],
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
            for r in con_rows
        ],
    }


def query_impact(conn: sqlite3.Connection, model_name: str, member: str | None = None) -> dict:
    """Blast radius for changing a model, field, or method across modules, relations, decorators, and views."""
    mro = query_mro(conn, model_name, member if member else None)
    field_info = query_field(conn, model_name, member) if member else None

    rel_rows = conn.execute(
        """
        SELECT f.module, f.repo, mod.load_order, f.model_name, f.field_name, f.field_type,
               f.related, f.file_path, f.line
        FROM fields f
        JOIN modules mod ON mod.name = f.module
        WHERE f.comodel = ? AND f.model_name != ?
        ORDER BY mod.load_order ASC, f.model_name ASC, f.line ASC
        """,
        (model_name, model_name),
    ).fetchall()
    incoming_relations = [
        {
            "module": r["module"],
            "repo": r["repo"],
            "source_model": r["model_name"],
            "field": r["field_name"],
            "type": r["field_type"],
            "related": r["related"],
            "file": _short_path(r["file_path"]),
            "line": r["line"],
        }
        for r in rel_rows
    ]

    view_rows = conn.execute(
        """
        SELECT v.xml_id, v.module, v.repo, mod.load_order, v.inherit_id, v.xpaths_json, v.file_path, v.line
        FROM views v
        JOIN modules mod ON mod.name = v.module
        WHERE v.model_name = ?
        ORDER BY mod.load_order ASC, v.data_order ASC, v.priority ASC, v.line ASC
        """,
        (model_name,),
    ).fetchall()
    affected_views: list[dict] = []
    for r in view_rows:
        xpaths = json.loads(r["xpaths_json"])
        if member:
            matched_xp = [x for x in xpaths if member in x["expr"]]
            if not matched_xp:
                continue
            xpaths = matched_xp
        affected_views.append(
            {
                "xml_id": r["xml_id"],
                "module": r["module"],
                "repo": r["repo"],
                "inherit_id": r["inherit_id"],
                "xpaths": xpaths,
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
        )

    sec = query_security(conn, model_name)
    return {
        "model": model_name,
        "member": member,
        "mro": mro["items"],
        "field_definitions": field_info["definitions"] if field_info else [],
        "field_reactions": field_info["reactions"] if field_info else [],
        "related_fields": field_info["related_fields"] if field_info else [],
        "incoming_relations": incoming_relations,
        "views": affected_views,
        "rules_count": len(sec["record_rules"]),
        "acls_count": len(sec["acls"]),
        "constraints": sec["constraints"],
    }


def query_context(
    conn: sqlite3.Connection,
    model_name: str,
    repo: str | None = None,
    custom_only: bool = False,
) -> dict:
    """One-shot orientation bundle for starting work on a model."""
    mro = query_mro(conn, model_name)
    mro_items = mro["items"]
    if repo:
        mro_items = [it for it in mro_items if it["repo"] == repo]
    elif custom_only:
        mro_items = [it for it in mro_items if not _is_core(it["module"], it["repo"])]

    sec = query_security(conn, model_name)
    rel_rows = conn.execute(
        """
        SELECT f.module, f.repo, f.field_name, f.field_type, f.comodel, f.compute, f.related
        FROM fields f
        JOIN modules mod ON mod.name = f.module
        WHERE f.model_name = ? AND (f.comodel != '' OR f.compute != '' OR f.related != '')
        ORDER BY mod.load_order ASC, f.line ASC
        """,
        (model_name,),
    ).fetchall()
    view_rows = conn.execute(
        """
        SELECT v.xml_id, v.module, v.repo, v.mode, v.inherit_id, v.file_path, v.line
        FROM views v
        JOIN modules mod ON mod.name = v.module
        WHERE v.model_name = ?
        ORDER BY mod.load_order ASC, v.data_order ASC, v.priority ASC
        """,
        (model_name,),
    ).fetchall()

    def _keep(r: sqlite3.Row) -> bool:
        if repo:
            return r["repo"] == repo
        return not _is_core(r["module"], r["repo"])

    return {
        "model": model_name,
        "repo_filter": repo,
        "custom_only": custom_only,
        "mro": mro_items,
        "key_fields_count": len(rel_rows),
        "custom_fields": [dict(r) for r in rel_rows if _keep(r)],
        "views_total": len(view_rows),
        "custom_views": [
            {
                "xml_id": r["xml_id"],
                "module": r["module"],
                "repo": r["repo"],
                "inherit_id": r["inherit_id"],
                "file": _short_path(r["file_path"]),
                "line": r["line"],
            }
            for r in view_rows
            if _keep(r)
        ],
        "acls_count": len(sec["acls"]),
        "rules_count": len(sec["record_rules"]),
        "constraints": sec["constraints"],
    }


def query_search(conn: sqlite3.Connection, term: str, kind: str | None = None, limit: int = 30) -> dict:
    """Case-insensitive substring search across models, methods, fields, and views."""
    like = f"%{_escape_like(term)}%"
    sql_limit = limit if limit > 0 else 10000
    hits: dict[str, list[dict]] = {}

    if kind in (None, "model"):
        rows = conn.execute(
            "SELECT DISTINCT model_name, module, repo, kind, file_path, line FROM models WHERE model_name LIKE ? ESCAPE '\\' ORDER BY model_name, module LIMIT ?",
            (like, sql_limit),
        ).fetchall()
        hits["models"] = [
            {"model": r["model_name"], "module": r["module"], "repo": r["repo"], "kind": r["kind"], "file": _short_path(r["file_path"]), "line": r["line"]}
            for r in rows
        ]

    if kind in (None, "method"):
        rows = conn.execute(
            "SELECT model_name, method_name, module, repo, signature, file_path, line FROM methods WHERE method_name LIKE ? ESCAPE '\\' ORDER BY model_name, method_name LIMIT ?",
            (like, sql_limit),
        ).fetchall()
        hits["methods"] = [
            {"model": r["model_name"], "method": r["method_name"], "module": r["module"], "repo": r["repo"], "signature": r["signature"], "file": _short_path(r["file_path"]), "line": r["line"]}
            for r in rows
        ]

    if kind in (None, "field"):
        rows = conn.execute(
            "SELECT model_name, field_name, field_type, module, repo, file_path, line FROM fields WHERE field_name LIKE ? ESCAPE '\\' ORDER BY model_name, field_name LIMIT ?",
            (like, sql_limit),
        ).fetchall()
        hits["fields"] = [
            {"model": r["model_name"], "field": r["field_name"], "type": r["field_type"], "module": r["module"], "repo": r["repo"], "file": _short_path(r["file_path"]), "line": r["line"]}
            for r in rows
        ]

    if kind in (None, "view"):
        rows = conn.execute(
            "SELECT xml_id, model_name, module, repo, inherit_id, file_path, line FROM views WHERE xml_id LIKE ? ESCAPE '\\' OR xpaths_json LIKE ? ESCAPE '\\' ORDER BY xml_id LIMIT ?",
            (like, like, sql_limit),
        ).fetchall()
        hits["views"] = [
            {"xml_id": r["xml_id"], "model": r["model_name"], "module": r["module"], "repo": r["repo"], "inherit_id": r["inherit_id"], "file": _short_path(r["file_path"]), "line": r["line"]}
            for r in rows
        ]

    return {"query": term, "kind": kind, "hits": hits}


def query_refs(conn: sqlite3.Connection, target: str) -> dict:
    """Find Python, XML, and ACL references to an XML ID or security group."""
    if "." in target:
        rows = conn.execute(
            """
            SELECT r.target_xml_id, r.ref_kind, r.module, r.repo, r.context, r.file_path, r.line
            FROM refs r
            JOIN modules mod ON mod.name = r.module
            WHERE r.target_xml_id = ?
            ORDER BY mod.load_order ASC, r.file_path ASC, r.line ASC
            """,
            (target,),
        ).fetchall()
    else:
        suffix = f"%.{_escape_like(target)}"
        rows = conn.execute(
            """
            SELECT r.target_xml_id, r.ref_kind, r.module, r.repo, r.context, r.file_path, r.line
            FROM refs r
            JOIN modules mod ON mod.name = r.module
            WHERE r.target_xml_id = ? OR r.target_xml_id LIKE ? ESCAPE '\\'
            ORDER BY mod.load_order ASC, r.file_path ASC, r.line ASC
            """,
            (target, suffix),
        ).fetchall()

    items = [
        {
            "target": r["target_xml_id"],
            "kind": r["ref_kind"],
            "module": r["module"],
            "repo": r["repo"],
            "context": r["context"],
            "file": _short_path(r["file_path"]),
            "line": r["line"],
        }
        for r in rows
    ]
    return {"target": target, "items": items}


def _git_changed_paths_for_dir(repo_dir: Path, base: str) -> list[Path]:
    top = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if top.returncode != 0:
        return []
    root = Path(top.stdout.strip()).resolve()
    diff = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-only", "--diff-filter=ACMRTUXB", base],
        capture_output=True,
        text=True,
    )
    if diff.returncode != 0:
        raise RuntimeError(diff.stderr.strip() or f"git diff failed for ref: {base}")
    untracked = subprocess.run(
        ["git", "-C", str(root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )
    rels = {ln.strip() for ln in diff.stdout.splitlines() if ln.strip()}
    if untracked.returncode == 0:
        rels.update(ln.strip() for ln in untracked.stdout.splitlines() if ln.strip())
    return sorted((root / rel).resolve() for rel in rels if (root / rel).is_file())


def query_diff(conn: sqlite3.Connection, base: str = "HEAD", repo_dir: Path | None = None) -> dict:
    """Compute blast radius for git-changed files against the indexed code graph."""
    candidate_dirs: list[Path] = []
    if repo_dir is not None:
        candidate_dirs.append(repo_dir.resolve())
    else:
        cwd = Path.cwd().resolve()
        if _git_changed_paths_for_dir(cwd, base) or (cwd / ".git").exists():
            candidate_dirs.append(cwd)
        else:
            for _name, rpath, _mods in _load_stored_repos(conn):
                if rpath.is_dir():
                    candidate_dirs.append(rpath.resolve())

    changed_paths: set[str] = set()
    for d in candidate_dirs:
        for p in _git_changed_paths_for_dir(d, base):
            changed_paths.add(str(p))

    if not changed_paths:
        return {
            "base": base,
            "changed_files": [],
            "touched_models": [],
            "touched_methods": [],
            "touched_fields": [],
            "touched_views": [],
        }

    placeholders = ",".join("?" for _ in changed_paths)
    indexed_files = [
        r["path"]
        for r in conn.execute(f"SELECT path FROM files WHERE path IN ({placeholders}) ORDER BY path", tuple(changed_paths))
    ]
    if not indexed_files:
        return {
            "base": base,
            "changed_files": [],
            "touched_models": [],
            "touched_methods": [],
            "touched_fields": [],
            "touched_views": [],
        }

    f_ph = ",".join("?" for _ in indexed_files)
    file_set = set(indexed_files)

    model_names = [
        r["model_name"]
        for r in conn.execute(f"SELECT DISTINCT model_name FROM models WHERE file_path IN ({f_ph}) ORDER BY model_name", tuple(indexed_files))
    ]
    touched_models: list[dict] = []
    for mname in model_names:
        mro = query_mro(conn, mname)["items"]
        other_mods = sorted({it["module"] for it in mro if it["file"] not in {_short_path(f) for f in file_set}})
        touched_models.append({"model": mname, "mro_count": len(mro), "other_modules": other_mods})

    method_pairs = conn.execute(
        f"SELECT DISTINCT model_name, method_name FROM methods WHERE file_path IN ({f_ph}) ORDER BY model_name, method_name",
        tuple(indexed_files),
    ).fetchall()
    touched_methods: list[dict] = []
    short_set = {_short_path(f) for f in file_set}
    for r in method_pairs:
        mro = query_mro(conn, r["model_name"], r["method_name"])["items"]
        others = [it for it in mro if it["file"] not in short_set]
        if others:
            touched_methods.append(
                {
                    "model": r["model_name"],
                    "method": r["method_name"],
                    "other_overrides": [
                        {"module": o["module"], "file": o["file"], "line": o["line"], "calls_super": o["calls_super"]}
                        for o in others
                    ],
                }
            )

    field_pairs = conn.execute(
        f"SELECT DISTINCT model_name, field_name FROM fields WHERE file_path IN ({f_ph}) ORDER BY model_name, field_name",
        tuple(indexed_files),
    ).fetchall()
    touched_fields: list[dict] = []
    for r in field_pairs:
        finfo = query_field(conn, r["model_name"], r["field_name"])
        ext_reactions = [rx for rx in finfo["reactions"] if rx["file"] not in short_set]
        if ext_reactions:
            touched_fields.append(
                {
                    "model": r["model_name"],
                    "field": r["field_name"],
                    "external_reactions": [
                        {"module": rx["module"], "method": rx["method_name"], "triggers": rx["triggers"], "file": rx["file"], "line": rx["line"]}
                        for rx in ext_reactions
                    ],
                }
            )

    view_rows = conn.execute(
        f"SELECT DISTINCT xml_id, model_name FROM views WHERE file_path IN ({f_ph}) ORDER BY xml_id",
        tuple(indexed_files),
    ).fetchall()
    touched_views: list[dict] = []
    for r in view_rows:
        children = conn.execute(
            "SELECT xml_id, module, file_path, line FROM views WHERE inherit_id = ? ORDER BY xml_id",
            (r["xml_id"],),
        ).fetchall()
        ext_children = [
            {"xml_id": c["xml_id"], "module": c["module"], "file": _short_path(c["file_path"]), "line": c["line"]}
            for c in children
            if c["file_path"] not in file_set
        ]
        touched_views.append(
            {"xml_id": r["xml_id"], "model": r["model_name"], "child_views": ext_children}
        )

    return {
        "base": base,
        "changed_files": [_short_path(f) for f in indexed_files],
        "touched_models": touched_models,
        "touched_methods": touched_methods,
        "touched_fields": touched_fields,
        "touched_views": touched_views,
    }
