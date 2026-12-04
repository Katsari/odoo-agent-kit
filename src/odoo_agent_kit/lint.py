#!/usr/bin/env python3
"""Static Odoo 19 AST + XML linter (pure Python stdlib)."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__

SKIP_DIRS = {
    ".git",
    ".github",
    ".claude",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
}

BANNED_MODELS = {
    "stock.valuation.layer": (
        "O19-SVL-MODEL",
        "error",
        "stock.valuation.layer was removed in Odoo 19 (use Perpetual at Invoicing / stock.move.value).",
    ),
    "procurement.group": (
        "O19-PROC-GROUP",
        "error",
        "procurement.group was replaced by stock.reference in Odoo 19.",
    ),
    "uom.category": (
        "O19-UOM-CAT",
        "error",
        "uom.category was removed in Odoo 19 (use uom.uom.relative_uom_id).",
    ),
    "account.fiscal.position.tax": (
        "O19-FP-TAX-MODEL",
        "error",
        "account.fiscal.position.tax was removed in Odoo 19 (taxes declare their own fiscal position applicability).",
    ),
}

MOVED_SQL_TOOLS = {"drop_index", "index_exists", "column_exists", "create_column"}

BANNED_FIELDS = {
    "stock_valuation_layer_ids": ("O19-SVL-FIELD", "error", "stock_valuation_layer_ids was removed in Odoo 19."),
    "quantity_svl": ("O19-SVL-FIELD", "error", "quantity_svl was removed in Odoo 19."),
    "value_svl": ("O19-SVL-FIELD", "error", "value_svl was removed in Odoo 19."),
    "property_stock_account_input_categ_id": ("O19-SVL-FIELD", "error", "Interim stock input account was removed in Odoo 19."),
    "property_stock_account_output_categ_id": ("O19-SVL-FIELD", "error", "Interim stock output account was removed in Odoo 19."),
    "uom_po_id": ("O19-UOM-PO", "error", "product.template.uom_po_id was removed in Odoo 19 (use uom_id)."),
}

LEGACY_TUPLE_CODES = {0, 1, 2, 3, 4, 5, 6}


@dataclass
class Finding:
    file: str
    line: int
    rule: str
    severity: str
    message: str


def lint_python_file(path: Path, strict_x2many: bool = False) -> list[Finding]:
    findings: list[Finding] = []
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        findings.append(Finding(str(path), exc.lineno or 1, "O19-SYNTAX", "error", f"Python syntax error: {exc.msg}"))
        return findings

    mentions_payment = "account.payment" in source
    mentions_account = "account.account" in source
    mentions_groups = "res.groups" in source
    mentions_users = "res.users" in source

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value.strip()
            if val in BANNED_MODELS:
                rule, sev, msg = BANNED_MODELS[val]
                findings.append(Finding(str(path), node.lineno, rule, sev, msg))
            elif val in BANNED_FIELDS:
                rule, sev, msg = BANNED_FIELDS[val]
                findings.append(Finding(str(path), node.lineno, rule, sev, msg))
            elif val == "deprecated" and mentions_account:
                findings.append(
                    Finding(str(path), node.lineno, "O19-ACC-DEPRECATED", "warning", "account.account.deprecated was replaced by 'active' in Odoo 19.")
                )
            elif val == "groups_id" and mentions_users:
                findings.append(
                    Finding(str(path), node.lineno, "O19-USER-GROUPS", "warning", "res.users.groups_id was renamed to 'group_ids' in Odoo 19.")
                )

        elif isinstance(node, ast.Attribute):
            if node.attr in BANNED_FIELDS:
                rule, sev, msg = BANNED_FIELDS[node.attr]
                findings.append(Finding(str(path), node.lineno, rule, sev, msg))
            elif node.attr in ("_cr", "_context", "_uid"):
                target_attr = node.attr.lstrip("_")
                findings.append(
                    Finding(
                        str(path),
                        node.lineno,
                        "O19-ENV-SHORTCUT",
                        "error",
                        f"self.{node.attr} was removed in Odoo 19 (use self.env.{target_attr}).",
                    )
                )
            elif node.attr in ("check_access_rights", "check_access_rule"):
                findings.append(
                    Finding(
                        str(path),
                        node.lineno,
                        "O19-CHECK-ACCESS",
                        "error",
                        f"{node.attr}() was removed in Odoo 18/19 (use check_access(operation)).",
                    )
                )
            elif node.attr == "deprecated" and mentions_account:
                findings.append(
                    Finding(str(path), node.lineno, "O19-ACC-DEPRECATED", "warning", "account.account.deprecated was replaced by 'active' in Odoo 19.")
                )
            elif node.attr == "category_id" and mentions_groups:
                findings.append(
                    Finding(str(path), node.lineno, "O19-GRP-CAT", "warning", "res.groups.category_id was replaced by 'privilege_id' in Odoo 19.")
                )
            elif node.attr == "groups_id" and mentions_users:
                findings.append(
                    Finding(str(path), node.lineno, "O19-USER-GROUPS", "warning", "res.users.groups_id was renamed to 'group_ids' in Odoo 19.")
                )

        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    if target.id in BANNED_FIELDS:
                        rule, sev, msg = BANNED_FIELDS[target.id]
                        findings.append(Finding(str(path), node.lineno, rule, sev, msg))
                    elif target.id == "_sql_constraints":
                        findings.append(
                            Finding(
                                str(path),
                                node.lineno,
                                "O19-SQL-CONSTRAINTS",
                                "error",
                                "_sql_constraints was removed in Odoo 19 (use models.Constraint(...)).",
                            )
                        )

        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "name_get":
                findings.append(
                    Finding(
                        str(path),
                        node.lineno,
                        "O19-NAME-GET",
                        "error",
                        "name_get() was removed in Odoo 18/19 (override _compute_display_name instead).",
                    )
                )
            for dec in node.decorator_list:
                if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
                    if dec.func.attr == "returns":
                        findings.append(
                            Finding(
                                str(path),
                                dec.lineno,
                                "O19-API-RETURNS",
                                "error",
                                "@api.returns was removed in Odoo 19.",
                            )
                        )
                    elif dec.func.attr == "route":
                        for kw in dec.keywords:
                            if (
                                kw.arg == "type"
                                and isinstance(kw.value, ast.Constant)
                                and kw.value.value == "json"
                            ):
                                findings.append(
                                    Finding(
                                        str(path),
                                        dec.lineno,
                                        "O19-ROUTE-JSON",
                                        "error",
                                        "@http.route(type='json') was renamed to type='jsonrpc' in Odoo 19.",
                                    )
                                )

        elif isinstance(node, ast.ImportFrom) and node.module == "odoo.tools":
            for alias in node.names:
                if alias.name in MOVED_SQL_TOOLS:
                    findings.append(
                        Finding(
                            str(path),
                            node.lineno,
                            "O19-TOOLS-SQL",
                            "error",
                            f"{alias.name} moved from odoo.tools to odoo.tools.sql in Odoo 18/19.",
                        )
                    )

        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "_" and node.args:
                if isinstance(node.args[0], ast.JoinedStr):
                    findings.append(
                        Finding(
                            str(path),
                            node.lineno,
                            "O19-I18N-FSTRING",
                            "error",
                            "Do not pass an f-string to _(); use a string literal with %s so translations extract properly.",
                        )
                    )
            elif isinstance(node.func, ast.Attribute):
                if node.func.attr == "Selection":
                    for sub in ast.walk(node):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Name)
                            and sub.func.id == "_"
                        ):
                            findings.append(
                                Finding(
                                    str(path),
                                    sub.lineno,
                                    "O19-SELECTION-I18N",
                                    "error",
                                    "Do not wrap fields.Selection labels in _() at class-definition time; Odoo translates plain strings automatically.",
                                )
                            )
                            break
                elif node.func.attr == "execute" and node.args:
                    if isinstance(node.args[0], ast.JoinedStr):
                        findings.append(
                            Finding(
                                str(path),
                                node.lineno,
                                "O19-SQL-FSTRING",
                                "error",
                                "Do not pass an f-string to cr.execute(); use %s query parameters or psycopg2.sql.",
                            )
                        )

        elif isinstance(node, ast.Compare) and mentions_payment:
            left = node.left
            is_payment_state = False
            if isinstance(left, ast.Attribute) and left.attr == "state":
                recv = left.value
                # Skip invoice/move attributes like p.move_id.state, where 'posted' is still valid.
                if isinstance(recv, ast.Attribute) and any(k in recv.attr for k in ("move", "invoice", "bill", "entry")):
                    is_payment_state = False
                elif isinstance(recv, ast.Name) and any(k in recv.id for k in ("payment", "pay")):
                    is_payment_state = True
                elif (
                    isinstance(recv, ast.Name)
                    and recv.id in ("self", "rec", "record")
                    and ("_inherit = 'account.payment'" in source or '_inherit = "account.payment"' in source)
                ):
                    is_payment_state = True
            if is_payment_state:
                for comp in node.comparators:
                    if isinstance(comp, ast.Constant) and comp.value == "posted":
                        findings.append(
                            Finding(
                                str(path),
                                node.lineno,
                                "O19-PAY-POSTED",
                                "warning",
                                "Comparing payment state to 'posted' (Odoo 19 account.payment uses 'in_process'/'paid').",
                            )
                        )

        elif strict_x2many and isinstance(node, ast.Tuple) and len(node.elts) == 3:
            first, second = node.elts[0], node.elts[1]
            if (
                isinstance(first, ast.Constant)
                and type(first.value) is int
                and first.value in LEGACY_TUPLE_CODES
                and isinstance(second, ast.Constant)
                and type(second.value) is int
                and second.value == 0
            ):
                findings.append(
                    Finding(
                        str(path),
                        node.lineno,
                        "O19-X2MANY-TUPLE",
                        "warning",
                        f"Legacy x2many tuple command ({first.value}, 0, ...) - prefer odoo.fields.Command.",
                    )
                )

    return findings


_XML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


def _strip_xml_comments(source: str) -> str:
    return _XML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), source)


def _find_xml_lines(source: str, pattern: re.Pattern[str]) -> list[int]:
    lines = []
    for idx, line in enumerate(source.splitlines(), start=1):
        if pattern.search(line):
            lines.append(idx)
    return lines


def lint_xml_file(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    source = path.read_text(encoding="utf-8", errors="replace")

    try:
        root = ET.fromstring(source)
    except ET.ParseError as exc:
        line_no = exc.position[0] if exc.position else 1
        findings.append(Finding(str(path), line_no, "O19-XML-PARSE", "error", f"XML parse error: {exc}"))
        return findings

    clean = _strip_xml_comments(source)

    if any(el.tag == "tree" for el in root.iter()):
        for ln in _find_xml_lines(clean, re.compile(r"<tree(?:\s|>|/|$)")):
            findings.append(Finding(str(path), ln, "O19-XML-TREE", "error", "<tree> view tag was removed in Odoo 18/19 (use <list>)."))

    if any("attrs" in el.attrib for el in root.iter()):
        for ln in _find_xml_lines(clean, re.compile(r"\battrs\s*=")):
            findings.append(Finding(str(path), ln, "O19-XML-ATTRS", "error", "XML attrs= attribute was removed in Odoo 17+ (use invisible/readonly/required expressions)."))

    if any("states" in el.attrib and el.tag in ("button", "field") for el in root.iter()):
        for ln in _find_xml_lines(clean, re.compile(r"\bstates\s*=")):
            findings.append(Finding(str(path), ln, "O19-XML-STATES", "error", 'XML states= attribute was removed in Odoo 17+ (use invisible="state not in (...)").'))

    if any("t-esc" in el.attrib for el in root.iter()):
        for ln in _find_xml_lines(clean, re.compile(r"\bt-esc\s*=")):
            findings.append(Finding(str(path), ln, "O19-XML-TESC", "error", "QWeb t-esc was replaced by t-out in Odoo 18/19."))

    if any("t-raw" in el.attrib for el in root.iter()):
        for ln in _find_xml_lines(clean, re.compile(r"\bt-raw\s*=")):
            findings.append(Finding(str(path), ln, "O19-XML-TRAW", "error", "QWeb t-raw was removed in Odoo 18/19 (use t-out with Markup if safe)."))

    if "res.users" in clean:
        for ln in _find_xml_lines(clean, re.compile(r'name\s*=\s*["\']groups_id["\']')):
            findings.append(Finding(str(path), ln, "O19-XML-GROUPS-ID", "warning", "res.users.groups_id was renamed to group_ids in Odoo 19."))

    for model_name, (rule, sev, msg) in BANNED_MODELS.items():
        if model_name in clean:
            for ln in _find_xml_lines(clean, re.compile(re.escape(model_name))):
                findings.append(Finding(str(path), ln, rule, sev, msg))

    for field_name, (rule, sev, msg) in BANNED_FIELDS.items():
        if field_name in clean:
            for ln in _find_xml_lines(clean, re.compile(rf"\b{re.escape(field_name)}\b")):
                findings.append(Finding(str(path), ln, rule, sev, msg))

    return findings


def iter_target_files(targets: list[Path], exclude: set[str] | None = None) -> list[Path]:
    skip = SKIP_DIRS | (exclude or set())
    files: list[Path] = []
    for target in targets:
        if target.is_file():
            if target.suffix in (".py", ".xml"):
                files.append(target)
        elif target.is_dir():
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in skip)
                for fname in sorted(filenames):
                    if fname.endswith((".py", ".xml")):
                        files.append(Path(dirpath) / fname)
    return files


def _git_changed_files(targets: list[Path], base: str, exclude: set[str] | None = None) -> list[Path]:
    skip = SKIP_DIRS | (exclude or set())
    probe_dir = targets[0] if targets[0].is_dir() else targets[0].parent
    top = subprocess.run(
        ["git", "-C", str(probe_dir), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if top.returncode != 0:
        raise RuntimeError(top.stderr.strip() or f"Not a git repository: {probe_dir}")
    repo_root = Path(top.stdout.strip()).resolve()

    diff_ref = base
    if base != "HEAD":
        mb = subprocess.run(
            ["git", "-C", str(repo_root), "merge-base", base, "HEAD"],
            capture_output=True,
            text=True,
        )
        if mb.returncode == 0 and mb.stdout.strip():
            diff_ref = mb.stdout.strip()

    diff = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--name-only", "--diff-filter=ACMRTUXB", diff_ref],
        capture_output=True,
        text=True,
    )
    if diff.returncode != 0:
        raise RuntimeError(diff.stderr.strip() or f"git diff failed for ref: {base}")

    untracked = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
    )

    rel_paths = {ln.strip() for ln in diff.stdout.splitlines() if ln.strip()}
    if untracked.returncode == 0:
        rel_paths.update(ln.strip() for ln in untracked.stdout.splitlines() if ln.strip())

    cwd = Path.cwd().resolve()
    resolved_targets = [t.resolve() for t in targets]
    matched: list[Path] = []
    for rel in sorted(rel_paths):
        cand = (repo_root / rel).resolve()
        if not cand.is_file() or cand.suffix not in (".py", ".xml"):
            continue
        for t in resolved_targets:
            if cand == t:
                matched.append(cand.relative_to(cwd) if cand.is_relative_to(cwd) else cand)
                break
            if t.is_dir() and cand.is_relative_to(t):
                if not any(part in skip for part in cand.relative_to(t).parts):
                    matched.append(cand.relative_to(cwd) if cand.is_relative_to(cwd) else cand)
                break
    return matched


def _escape_gh_prop(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A").replace(":", "%3A").replace(",", "%2C")


def _escape_gh_data(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="odoo-lint", description="Static Odoo 19 AST + XML linter.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("paths", nargs="*", type=Path, help="Files or directories to scan (default: .)")
    parser.add_argument("--exclude", default="", help="Comma-separated directory/module names to skip")
    parser.add_argument("--changed", action="store_true", help="Only lint git-changed and untracked files")
    parser.add_argument("--base", default=None, metavar="REF", help="Git ref to diff against (implies --changed; default: HEAD)")
    parser.add_argument("--strict-x2many", action="store_true", help="Also warn on legacy (0, 0, ...) x2many tuples")
    parser.add_argument("--fail-on-warn", action="store_true", help="Exit 1 on warnings as well as errors")
    parser.add_argument("--limit", type=int, default=None, help="Max findings to print in text mode (default: 50; 0 = unlimited)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Output JSON")
    parser.add_argument("--github-annotations", action="store_true", help="Emit GitHub Actions ::error/::warning annotations")
    args = parser.parse_args(argv)

    targets = args.paths or [Path(".")]
    missing = [p for p in targets if not p.exists()]
    if missing:
        for p in missing:
            print(f"Path not found: {p}", file=sys.stderr)
        return 2

    exclude_set = {item.strip() for item in args.exclude.split(",") if item.strip()}
    if args.changed or args.base is not None:
        base_ref = args.base or "HEAD"
        try:
            files = _git_changed_files(targets, base_ref, exclude=exclude_set)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    else:
        files = iter_target_files(targets, exclude=exclude_set)

    findings: list[Finding] = []
    for path in files:
        if path.suffix == ".py":
            findings.extend(lint_python_file(path, strict_x2many=args.strict_x2many))
        elif path.suffix == ".xml":
            findings.extend(lint_xml_file(path))

    unique: list[Finding] = []
    seen: set[tuple[str, int, str]] = set()
    for f in findings:
        key = (f.file, f.line, f.rule)
        if key not in seen:
            seen.add(key)
            unique.append(f)

    errors = [f for f in unique if f.severity == "error"]
    warnings = [f for f in unique if f.severity == "warning"]

    if args.as_json:
        limit = args.limit if args.limit is not None else 0
        shown = unique[:limit] if limit > 0 else unique
        payload: dict[str, object] = {
            "files_scanned": len(files),
            "errors": len(errors),
            "warnings": len(warnings),
            "findings": [asdict(f) for f in shown],
        }
        if limit > 0 and len(unique) > limit:
            payload["truncated"] = len(unique) - limit
        print(json.dumps(payload, indent=2))
    elif args.github_annotations:
        for f in unique:
            level = "error" if f.severity == "error" else "warning"
            file_prop = _escape_gh_prop(f.file)
            title_prop = _escape_gh_prop(f.rule)
            msg = _escape_gh_data(f.message)
            print(f"::{level} file={file_prop},line={f.line},title={title_prop}::{msg}")
        print(f"Scanned {len(files)} files: {len(errors)} errors, {len(warnings)} warnings.")
    else:
        limit = args.limit if args.limit is not None else 50
        shown = unique[:limit] if limit > 0 else unique
        for f in shown:
            print(f"[{f.severity.upper()}] {f.file}:{f.line} ({f.rule}) {f.message}")
        if limit > 0 and len(unique) > limit:
            print(f"... and {len(unique) - limit} more findings (use --limit 0 to show all)")
        print(f"\nScanned {len(files)} files: {len(errors)} errors, {len(warnings)} warnings.")

    if errors or (args.fail_on_warn and warnings):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
