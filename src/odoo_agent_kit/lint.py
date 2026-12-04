#!/usr/bin/env python3
"""Static Odoo 19 AST + XML linter (pure Python stdlib)."""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from pathlib import Path
from xml.parsers import expat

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
LIFECYCLE_METHODS = {"create", "write", "unlink", "action_post", "_post", "_auto_init"}
API_VARARG_DECORATORS = {"depends", "constrains", "onchange"}
COMPANY_RECORDSET_MODELS = {"account.move", "account.payment", "stock.picking"}
CR_COMMIT_SKIP_DIRS = {"migrations", "tests", "scripts", "controllers"}
XML_ID_TAGS = {"record", "template", "menuitem", "report", "act_window"}


@dataclass
class Finding:
    file: str
    line: int
    rule: str
    severity: str
    message: str


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _str_list_const(node: ast.AST | None) -> list[str]:
    s = _str_const(node)
    if s is not None:
        return [s]
    if isinstance(node, (ast.List, ast.Tuple)):
        out: list[str] = []
        for elt in node.elts:
            val = _str_const(elt)
            if val is not None:
                out.append(val)
        return out
    return []


def _is_fields_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "fields"
    )


def _is_property_accessor(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Attribute) and dec.attr in ("setter", "deleter", "getter"):
            return True
    return False


def _is_overload(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Name) and dec.id == "overload":
            return True
        if isinstance(dec, ast.Attribute) and dec.attr == "overload":
            return True
    return False


def _is_class_level_api(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Attribute) and dec.attr in ("model", "model_create_multi"):
            return True
        if isinstance(dec, ast.Name) and dec.id in ("staticmethod", "classmethod"):
            return True
    return False


def _has_super_call(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for sub in ast.walk(fn):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "super":
            return True
    return False


def _lint_class_body(cls: ast.ClassDef, path_str: str, findings: list[Finding]) -> None:
    seen_methods: dict[str, int] = {}
    seen_fields: dict[str, int] = {}
    model_name: str | None = None
    inherits: list[str] = []

    for stmt in cls.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id == "_name":
                    model_name = _str_const(stmt.value)
                elif target.id == "_inherit":
                    inherits.extend(_str_list_const(stmt.value))
                elif _is_fields_call(stmt.value):
                    if target.id in seen_fields:
                        findings.append(
                            Finding(
                                path_str,
                                stmt.lineno,
                                "O19-DUP-FIELD",
                                "error",
                                f"Duplicate field '{target.id}' in class {cls.name} (first defined at line {seen_fields[target.id]}).",
                            )
                        )
                    else:
                        seen_fields[target.id] = stmt.lineno
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _is_property_accessor(stmt) and not _is_overload(stmt):
                if stmt.name in seen_methods:
                    findings.append(
                        Finding(
                            path_str,
                            stmt.lineno,
                            "O19-DUP-METHOD",
                            "error",
                            f"Duplicate method '{stmt.name}' in class {cls.name} (first defined at line {seen_methods[stmt.name]}); Python silently shadows the first definition.",
                        )
                    )
                else:
                    seen_methods[stmt.name] = stmt.lineno

    is_odoo_model = model_name is not None or bool(inherits)
    if not is_odoo_model:
        return

    model_targets = set(inherits)
    if model_name:
        model_targets.add(model_name)
    check_company_leak = bool(model_targets & COMPANY_RECORDSET_MODELS)

    for stmt in cls.body:
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if stmt.name in LIFECYCLE_METHODS and not _has_super_call(stmt):
            findings.append(
                Finding(
                    path_str,
                    stmt.lineno,
                    "O19-MISSING-SUPER",
                    "warning",
                    f"Lifecycle override '{stmt.name}' in {cls.name} does not call super().",
                )
            )
        if check_company_leak and not _is_class_level_api(stmt) and not stmt.name.startswith("_default_") and stmt.name != "default_get":
            for sub in ast.walk(stmt):
                if (
                    isinstance(sub, ast.Attribute)
                    and sub.attr == "company"
                    and isinstance(sub.value, ast.Attribute)
                    and sub.value.attr == "env"
                    and isinstance(sub.value.value, ast.Name)
                    and sub.value.value.id == "self"
                ):
                    findings.append(
                        Finding(
                            path_str,
                            sub.lineno,
                            "O19-ENV-COMPANY-RECORDSET",
                            "warning",
                            f"Use record.company_id instead of self.env.company inside {cls.name}.{stmt.name}() to avoid multi-company/branch leaks.",
                        )
                    )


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
    check_cr_commit = not any(part in CR_COMMIT_SKIP_DIRS for part in path.parts)

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            _lint_class_body(node, str(path), findings)

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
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
                    elif dec.func.attr in API_VARARG_DECORATORS:
                        if any(isinstance(arg, (ast.List, ast.Tuple)) for arg in dec.args):
                            findings.append(
                                Finding(
                                    str(path),
                                    dec.lineno,
                                    "O19-API-LIST-ARG",
                                    "error",
                                    f"@api.{dec.func.attr}() expects *args strings, not a list or tuple.",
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
                elif node.func.attr == "commit" and check_cr_commit:
                    recv = node.func.value
                    is_cr = (isinstance(recv, ast.Attribute) and recv.attr == "cr") or (
                        isinstance(recv, ast.Name) and recv.id == "cr"
                    )
                    if is_cr:
                        findings.append(
                            Finding(
                                str(path),
                                node.lineno,
                                "O19-CR-COMMIT",
                                "warning",
                                "Avoid cr.commit() inside models/wizards; it breaks Odoo transactions and savepoint tests.",
                            )
                        )
                elif node.func.attr == "Constraint":
                    def_arg = node.args[0] if node.args else None
                    if def_arg is None:
                        for kw in node.keywords:
                            if kw.arg == "definition":
                                def_arg = kw.value
                                break
                    def_val = _str_const(def_arg)
                    if def_val is not None and not def_val.strip():
                        findings.append(
                            Finding(
                                str(path),
                                node.lineno,
                                "O19-EMPTY-CONSTRAINT",
                                "error",
                                "models.Constraint() has an empty SQL definition (crashes Odoo 19 upgrade).",
                            )
                        )
            elif isinstance(node.func, ast.Name) and node.func.id == "Constraint":
                def_arg = node.args[0] if node.args else None
                if def_arg is None:
                    for kw in node.keywords:
                        if kw.arg == "definition":
                            def_arg = kw.value
                            break
                def_val = _str_const(def_arg)
                if def_val is not None and not def_val.strip():
                    findings.append(
                        Finding(
                            str(path),
                            node.lineno,
                            "O19-EMPTY-CONSTRAINT",
                            "error",
                            "Constraint() has an empty SQL definition (crashes Odoo 19 upgrade).",
                        )
                    )

        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            if isinstance(node.operand, ast.Attribute) and node.operand.attr == "display_type":
                findings.append(
                    Finding(
                        str(path),
                        node.lineno,
                        "O19-DISPLAY-TYPE-TRUTHY",
                        "warning",
                        "Do not check 'not line.display_type' (Odoo 19 product lines use display_type == 'product', not False).",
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

    has_user_company_rule = False
    for el in root.iter("record"):
        if el.attrib.get("model") == "ir.rule":
            for fld in el.findall("field"):
                if fld.attrib.get("name") == "domain_force" and fld.text and "user.company_id" in fld.text:
                    has_user_company_rule = True
                    break
    if has_user_company_rule:
        for ln in _find_xml_lines(clean, re.compile(r"\buser\.company_id\b")):
            findings.append(
                Finding(
                    str(path),
                    ln,
                    "O19-RULE-USER-COMPANY",
                    "warning",
                    "ir.rule domain uses user.company_id; use company_ids for multi-company/branch support.",
                )
            )

    for model_name, (rule, sev, msg) in BANNED_MODELS.items():
        if model_name in clean:
            for ln in _find_xml_lines(clean, re.compile(re.escape(model_name))):
                findings.append(Finding(str(path), ln, rule, sev, msg))

    for field_name, (rule, sev, msg) in BANNED_FIELDS.items():
        if field_name in clean:
            for ln in _find_xml_lines(clean, re.compile(rf"\b{re.escape(field_name)}\b")):
                findings.append(Finding(str(path), ln, rule, sev, msg))

    return findings


def _display_path(path: Path) -> str:
    cwd = Path.cwd().resolve()
    resolved = path.resolve()
    if resolved.is_relative_to(cwd):
        return str(resolved.relative_to(cwd))
    return str(path)


def _find_enclosing_module(path: Path) -> Path | None:
    cur = path.resolve()
    if cur.is_file():
        cur = cur.parent
    while True:
        if (cur / "__manifest__.py").is_file():
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


def _extract_new_models(py_file: Path) -> list[tuple[str, int, bool]]:
    """Return (model_name, lineno, has_company_id) for brand-new models.Model classes."""
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8", errors="replace"), filename=str(py_file))
    except SyntaxError:
        return []

    found: list[tuple[str, int, bool]] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        base_names: set[str] = set()
        for base in node.bases:
            if isinstance(base, ast.Attribute):
                base_names.add(base.attr)
            elif isinstance(base, ast.Name):
                base_names.add(base.id)
        if base_names & {"TransientModel", "AbstractModel", "TransactionCase", "HttpCase", "SavepointCase", "TestCase"}:
            continue
        if "Model" not in base_names:
            continue

        model_name: str | None = None
        inherits: list[str] = []
        is_abstract = False
        is_registered = True
        has_company_id = False

        for stmt in node.body:
            if not isinstance(stmt, ast.Assign):
                continue
            for target in stmt.targets:
                if not isinstance(target, ast.Name):
                    continue
                if target.id == "_name":
                    model_name = _str_const(stmt.value)
                elif target.id == "_inherit":
                    inherits.extend(_str_list_const(stmt.value))
                elif target.id == "_abstract" and isinstance(stmt.value, ast.Constant) and stmt.value.value is True:
                    is_abstract = True
                elif target.id == "_register" and isinstance(stmt.value, ast.Constant) and stmt.value.value is False:
                    is_registered = False
                elif target.id == "company_id" and _is_fields_call(stmt.value):
                    if isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "Many2one":
                        has_company_id = True

        if not model_name or is_abstract or not is_registered:
            continue
        # Extending an existing model while repeating _name is not a new model.
        if model_name in inherits:
            continue
        found.append((model_name, node.lineno, has_company_id))
    return found


def _collect_xml_ids(xml_file: Path) -> list[tuple[str, int]]:
    """Return (raw_id, lineno) for Odoo XML ID elements in a data XML file."""
    ids: list[tuple[str, int]] = []
    parser = expat.ParserCreate()

    def start_element(name: str, attrs: dict[str, str]) -> None:
        if name in XML_ID_TAGS:
            xml_id = (attrs.get("id") or "").strip()
            if xml_id:
                ids.append((xml_id, parser.CurrentLineNumber))

    parser.StartElementHandler = start_element
    try:
        parser.Parse(xml_file.read_text(encoding="utf-8", errors="replace"), True)
    except expat.ExpatError:
        return []
    return ids


def lint_module(mod_dir: Path, changed_set: set[Path] | None = None) -> list[Finding]:
    """Run module-level manifest, ACL, multi-company rule, and duplicate XML ID checks."""
    findings: list[Finding] = []
    manifest_path = mod_dir / "__manifest__.py"
    if not manifest_path.is_file():
        return findings

    manifest_text = manifest_path.read_text(encoding="utf-8", errors="replace")
    try:
        manifest = ast.literal_eval(manifest_text)
    except Exception:
        return findings
    if not isinstance(manifest, dict):
        return findings

    manifest_lines = manifest_text.splitlines()

    def manifest_line_for(needle: str) -> int:
        for idx, line in enumerate(manifest_lines, start=1):
            if needle in line:
                return idx
        return 1

    def is_touched(*paths: Path) -> bool:
        if changed_set is None:
            return True
        return any(p.resolve() in changed_set for p in paths)

    # 1. Manifest data/demo files must exist on disk (never check assets).
    data_entries: list[str] = []
    for section in ("data", "demo"):
        raw_list = manifest.get(section)
        if not isinstance(raw_list, (list, tuple)):
            continue
        for item in raw_list:
            if not isinstance(item, str):
                continue
            rel = item.strip().lstrip("/")
            if section == "data":
                data_entries.append(Path(rel).as_posix().lstrip("./"))
            if not (mod_dir / rel).is_file() and is_touched(manifest_path):
                findings.append(
                    Finding(
                        _display_path(manifest_path),
                        manifest_line_for(item.strip()),
                        "O19-MANIFEST-MISSING-FILE",
                        "error",
                        f"Manifest '{section}' entry does not exist on disk: {rel}",
                    )
                )

    # 2. security/ir.model.access.csv on disk must be listed in manifest data.
    acl_path = mod_dir / "security" / "ir.model.access.csv"
    if acl_path.is_file() and "security/ir.model.access.csv" not in data_entries:
        if is_touched(manifest_path, acl_path):
            findings.append(
                Finding(
                    _display_path(manifest_path),
                    1,
                    "O19-ACL-NOT-IN-MANIFEST",
                    "error",
                    "security/ir.model.access.csv exists on disk but is not listed in __manifest__.py 'data'.",
                )
            )

    # 3. Collect ACL model XML IDs from CSV files listed in manifest data.
    acl_models: set[str] = set()
    for rel in data_entries:
        if not rel.endswith(".csv"):
            continue
        csv_path = mod_dir / rel
        if not csv_path.is_file():
            continue
        try:
            with csv_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    raw_ref = (row.get("model_id:id") or row.get("model_id/id") or "").strip()
                    if raw_ref:
                        acl_models.add(raw_ref.split(".")[-1])
        except OSError:
            continue

    # 4. Collect ir.rule model XML IDs and check duplicate XML IDs across data (and separately demo).
    rule_models: set[str] = set()
    mod_name = mod_dir.name
    for section in ("data", "demo"):
        raw_list = manifest.get(section)
        if not isinstance(raw_list, (list, tuple)):
            continue
        seen_ids: dict[str, tuple[Path, int]] = {}
        for item in raw_list:
            if not isinstance(item, str) or not item.strip().endswith(".xml"):
                continue
            xml_file = mod_dir / item.strip().lstrip("/")
            if not xml_file.is_file():
                continue
            for raw_id, ln in _collect_xml_ids(xml_file):
                if "." in raw_id:
                    prefix, local_id = raw_id.split(".", 1)
                    if prefix != mod_name:
                        continue
                    norm_id = local_id
                else:
                    norm_id = raw_id
                if norm_id in seen_ids:
                    first_file, first_line = seen_ids[norm_id]
                    if is_touched(xml_file, first_file):
                        findings.append(
                            Finding(
                                _display_path(xml_file),
                                ln,
                                "O19-DUP-XML-ID",
                                "error",
                                f"Duplicate XML ID '{norm_id}' in module '{mod_name}' (first defined at {_display_path(first_file)}:{first_line}).",
                            )
                        )
                else:
                    seen_ids[norm_id] = (xml_file, ln)

            if section == "data":
                try:
                    root = ET.fromstring(xml_file.read_text(encoding="utf-8", errors="replace"))
                except ET.ParseError:
                    continue
                for el in root.iter("record"):
                    if el.attrib.get("model") == "ir.rule":
                        for fld in el.findall("field"):
                            if fld.attrib.get("name") == "model_id":
                                ref = (fld.attrib.get("ref") or "").strip()
                                if ref:
                                    rule_models.add(ref.split(".")[-1])

    # 5. Check new models.Model classes for ACLs and multi-company ir.rules.
    skip_mod_dirs = SKIP_DIRS | {"tests", "migrations", "static"}
    for dirpath, dirnames, filenames in os.walk(mod_dir):
        dirnames[:] = sorted(d for d in dirnames if d not in skip_mod_dirs)
        for fname in sorted(filenames):
            if not fname.endswith(".py") or fname in ("__manifest__.py", "__init__.py"):
                continue
            py_file = Path(dirpath) / fname
            for model_name, lineno, has_company_id in _extract_new_models(py_file):
                expected_ref = "model_" + model_name.replace(".", "_")
                if expected_ref not in acl_models and is_touched(py_file, manifest_path, acl_path):
                    findings.append(
                        Finding(
                            _display_path(py_file),
                            lineno,
                            "O19-MISSING-ACL",
                            "error",
                            f"New model '{model_name}' has no '{expected_ref}' entry in module ir.model.access.csv.",
                        )
                    )
                if has_company_id and expected_ref not in rule_models and is_touched(py_file, manifest_path):
                    findings.append(
                        Finding(
                            _display_path(py_file),
                            lineno,
                            "O19-MISSING-COMPANY-RULE",
                            "warning",
                            f"New model '{model_name}' defines company_id but has no multi-company ir.rule in module data XML.",
                        )
                    )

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


def _git_changed_files(
    targets: list[Path],
    base: str,
    exclude: set[str] | None = None,
    suffixes: tuple[str, ...] = (".py", ".xml"),
) -> list[Path]:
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
        if not cand.is_file() or cand.suffix not in suffixes:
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
    module_changed_set: set[Path] | None = None
    module_probe_paths: list[Path]
    if args.changed or args.base is not None:
        base_ref = args.base or "HEAD"
        try:
            changed_all = _git_changed_files(targets, base_ref, exclude=exclude_set, suffixes=(".py", ".xml", ".csv"))
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        files = [p for p in changed_all if p.suffix in (".py", ".xml")]
        module_changed_set = {p.resolve() for p in changed_all}
        module_probe_paths = changed_all
    else:
        files = iter_target_files(targets, exclude=exclude_set)
        if all(t.is_file() for t in targets):
            module_changed_set = {t.resolve() for t in targets}
            module_probe_paths = list(targets)
        else:
            module_probe_paths = files

    findings: list[Finding] = []
    for path in files:
        if path.suffix == ".py":
            findings.extend(lint_python_file(path, strict_x2many=args.strict_x2many))
        elif path.suffix == ".xml":
            findings.extend(lint_xml_file(path))

    seen_modules: set[Path] = set()
    for p in module_probe_paths:
        mod_dir = _find_enclosing_module(p)
        if mod_dir is not None and mod_dir not in seen_modules:
            seen_modules.add(mod_dir)
            findings.extend(lint_module(mod_dir, changed_set=module_changed_set))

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
