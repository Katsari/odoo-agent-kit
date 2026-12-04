"""AST, XML (expat), CSV, and manifest parsers for Odoo modules."""

from __future__ import annotations

import ast
import csv
import heapq
import json
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from xml.parsers import expat

_XML_EVAL_REF_RE = re.compile(r"\bref\(\s*['\"]([a-zA-Z0-9_.\-]+)['\"]\s*\)")


def _parse_manifest(manifest_path: Path) -> dict:
    try:
        data = ast.literal_eval(manifest_path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def discover_modules(
    repos: list[tuple[str, Path, set[str] | None]],
) -> dict[str, dict]:
    """Discover Odoo modules across repos and compute topological load_order."""
    modules: dict[str, dict] = {}
    repo_rank: dict[str, int] = {name: idx for idx, (name, _, _) in enumerate(repos)}

    for repo_name, repo_path, allow_set in repos:
        if not repo_path.is_dir():
            continue
        candidates: list[Path] = []
        if (repo_path / "__manifest__.py").is_file():
            candidates.append(repo_path)
        else:
            for child in sorted(repo_path.iterdir()):
                if child.is_dir() and not child.name.startswith(".") and (child / "__manifest__.py").is_file():
                    candidates.append(child)
        for mod_dir in candidates:
            mod_name = mod_dir.name
            if allow_set is not None and mod_name not in allow_set:
                continue
            manifest = _parse_manifest(mod_dir / "__manifest__.py")
            depends = [d for d in (manifest.get("depends") or []) if isinstance(d, str)]
            data_files = [d for d in (manifest.get("data") or []) if isinstance(d, str)]
            modules[mod_name] = {
                "name": mod_name,
                "repo": repo_name,
                "repo_rank": repo_rank[repo_name],
                "path": mod_dir,
                "depends": depends,
                "data": data_files,
            }

    # Tie-break independent roots by base first, then repo rank, then module name.
    in_deg: dict[str, int] = {m: 0 for m in modules}
    children: dict[str, list[str]] = defaultdict(list)
    for mod_name, info in modules.items():
        for dep in set(info["depends"]):
            if dep in modules and dep != mod_name:
                in_deg[mod_name] += 1
                children[dep].append(mod_name)

    heap: list[tuple[int, int, str]] = []
    for mod_name, deg in in_deg.items():
        if deg == 0:
            base_prio = 0 if mod_name == "base" else 1
            heapq.heappush(heap, (base_prio, modules[mod_name]["repo_rank"], mod_name))

    order = 0
    ordered: set[str] = set()
    while heap:
        _, _, mod_name = heapq.heappop(heap)
        modules[mod_name]["load_order"] = order
        ordered.add(mod_name)
        order += 1
        for child in children[mod_name]:
            in_deg[child] -= 1
            if in_deg[child] == 0:
                base_prio = 0 if child == "base" else 1
                heapq.heappush(heap, (base_prio, modules[child]["repo_rank"], child))

    for mod_name in sorted(set(modules) - ordered):
        modules[mod_name]["load_order"] = order
        order += 1

    return modules


def _str_or_none(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _str_list(node: ast.AST | None) -> list[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.List, ast.Tuple)):
        out: list[str] = []
        for elt in node.elts:
            s = _str_or_none(elt)
            if s is not None:
                out.append(s)
        return out
    return []


def _str_dict(node: ast.AST | None) -> dict[str, str]:
    if not isinstance(node, ast.Dict):
        return {}
    out: dict[str, str] = {}
    for k, v in zip(node.keys, node.values, strict=True):
        ks = _str_or_none(k)
        vs = _str_or_none(v)
        if ks and vs:
            out[ks] = vs
    return out


def _unparse_short(node: ast.AST | None, limit: int = 80) -> str:
    if node is None:
        return ""
    try:
        text = ast.unparse(node)
    except Exception:
        return ""
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _format_signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args_str = ast.unparse(fn.args)
    except Exception:
        args_str = ""
    return f"def {fn.name}({args_str})"


def _method_calls_super(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    stack: list[ast.AST] = list(fn.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "super":
                return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _extract_decorators(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], list[str], list[str], list[str], bool]:
    decs: list[str] = []
    depends: list[str] = []
    onchange: list[str] = []
    constrains: list[str] = []
    is_private = fn.name.startswith("_")

    for d in fn.decorator_list:
        decs.append(_unparse_short(d, 100))
        if isinstance(d, ast.Attribute) and d.attr == "private":
            is_private = True
        if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute):
            attr = d.func.attr
            if attr == "private":
                is_private = True
            elif attr in ("depends", "onchange", "constrains"):
                vals = [s for a in d.args if (s := _str_or_none(a)) is not None]
                if attr == "depends":
                    depends.extend(vals)
                elif attr == "onchange":
                    onchange.extend(vals)
                elif attr == "constrains":
                    constrains.extend(vals)
    return decs, depends, onchange, constrains, is_private


def _is_odoo_model_base(base: ast.AST) -> bool:
    text = _unparse_short(base, 60)
    return text in {
        "models.Model",
        "models.TransientModel",
        "models.AbstractModel",
        "Model",
        "TransientModel",
        "AbstractModel",
    }


def _qualify_xml_id(xml_id: str, module: str) -> str:
    xml_id = xml_id.strip()
    if not xml_id:
        return ""
    return xml_id if "." in xml_id else f"{module}.{xml_id}"


def _split_groups_attr(raw: str, module: str) -> list[str]:
    out: list[str] = []
    for tok in raw.split(","):
        g = tok.strip().lstrip("!").strip()
        if g and "." in g:
            out.append(g)
        elif g and re.match(r"^[a-zA-Z0-9_]+$", g):
            out.append(_qualify_xml_id(g, module))
    return out


def _extract_py_refs(
    tree: ast.AST,
    fpath: str,
    module: str,
    repo: str,
) -> list[tuple]:
    refs: list[tuple] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr
        if attr == "ref" and node.args:
            val = _str_or_none(node.args[0])
            if val and "." in val:
                refs.append((val.strip(), "py_ref", fpath, module, repo, _unparse_short(node, 80), node.lineno))
        elif attr in ("has_group", "user_has_groups") and node.args:
            val = _str_or_none(node.args[0])
            if val:
                for grp in _split_groups_attr(val, module):
                    refs.append((grp, "py_group", fpath, module, repo, _unparse_short(node, 80), node.lineno))
    return refs


def parse_python_file(file_path: Path, repo: str, module: str) -> dict:
    """Parse one Python file into models, methods, fields, constraints, and XML ID refs."""
    result: dict = {"models": [], "methods": [], "fields": [], "constraints": [], "refs": []}
    try:
        src = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(src, filename=str(file_path))
    except SyntaxError:
        return result

    fpath = str(file_path)
    result["refs"].extend(_extract_py_refs(tree, fpath, module, repo))

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue

        model_name_attr: str | None = None
        inherit_list: list[str] = []
        inherits_dict: dict[str, str] = {}
        has_model_base = any(_is_odoo_model_base(b) for b in node.bases)

        for stmt in node.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                tname = stmt.targets[0].id
                if tname == "_name":
                    model_name_attr = _str_or_none(stmt.value)
                elif tname == "_inherit":
                    inherit_list = _str_list(stmt.value)
                elif tname == "_inherits":
                    inherits_dict = _str_dict(stmt.value)

        if not (model_name_attr or inherit_list or has_model_base):
            continue

        # _name + _inherit=['mail.thread'] defines a new model with mixins, not an extension of mail.thread.
        primary_models: list[tuple[str, str]] = []
        if model_name_attr:
            if model_name_attr in inherit_list:
                primary_models.append((model_name_attr, "extend"))
            else:
                primary_models.append((model_name_attr, "define"))
        elif inherit_list:
            for target in inherit_list:
                primary_models.append((target, "extend"))
        else:
            continue

        for target_model, kind in primary_models:
            result["models"].append(
                (
                    fpath,
                    module,
                    repo,
                    node.name,
                    target_model,
                    kind,
                    json.dumps(inherit_list),
                    json.dumps(inherits_dict),
                    node.lineno,
                )
            )

        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs, depends, onchange, constrains, is_private = _extract_decorators(stmt)
                sig = _format_signature(stmt)
                calls_super = 1 if _method_calls_super(stmt) else 0
                for target_model, _ in primary_models:
                    result["methods"].append(
                        (
                            fpath,
                            module,
                            repo,
                            target_model,
                            node.name,
                            stmt.name,
                            sig,
                            json.dumps(decs),
                            json.dumps(depends),
                            json.dumps(onchange),
                            json.dumps(constrains),
                            calls_super,
                            1 if is_private else 0,
                            stmt.lineno,
                        )
                    )
            elif isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                attr_name = stmt.targets[0].id
                val = stmt.value
                if attr_name == "_sql_constraints" and isinstance(val, (ast.List, ast.Tuple)):
                    for elt in val.elts:
                        if isinstance(elt, (ast.Tuple, ast.List)) and len(elt.elts) >= 2:
                            cname = _str_or_none(elt.elts[0]) or _unparse_short(elt.elts[0], 40)
                            cdef = _str_or_none(elt.elts[1]) or _unparse_short(elt.elts[1], 100)
                            for target_model, _ in primary_models:
                                result["constraints"].append(
                                    (fpath, module, repo, target_model, cname, "sql_constraint_legacy", cdef, elt.lineno)
                                )
                elif isinstance(val, ast.Call):
                    func_str = _unparse_short(val.func, 60)
                    if func_str in ("models.Constraint", "Constraint", "models.Index", "Index"):
                        ckind = "constraint" if "Constraint" in func_str else "index"
                        cdef = _unparse_short(val.args[0], 120) if val.args else _unparse_short(val, 120)
                        for target_model, _ in primary_models:
                            result["constraints"].append(
                                (fpath, module, repo, target_model, attr_name, ckind, cdef, stmt.lineno)
                            )
                    elif func_str.startswith("fields."):
                        ftype = func_str.split(".", 1)[1]
                        kw = {k.arg: k.value for k in val.keywords if k.arg}
                        comodel = ""
                        if ftype in ("Many2one", "One2many", "Many2many"):
                            if "comodel_name" in kw:
                                comodel = _str_or_none(kw["comodel_name"]) or _unparse_short(kw["comodel_name"], 50)
                            elif val.args:
                                comodel = _str_or_none(val.args[0]) or _unparse_short(val.args[0], 50)
                        compute = _str_or_none(kw.get("compute")) or _unparse_short(kw.get("compute"), 50)
                        related = _str_or_none(kw.get("related")) or _unparse_short(kw.get("related"), 60)
                        store = _unparse_short(kw.get("store"), 20)
                        company_dep = _unparse_short(kw.get("company_dependent"), 20)
                        groups = _str_or_none(kw.get("groups")) or _unparse_short(kw.get("groups"), 60)
                        if groups:
                            for grp in _split_groups_attr(groups, module):
                                result["refs"].append(
                                    (grp, "field_group", fpath, module, repo, f"{primary_models[0][0]}.{attr_name}", stmt.lineno)
                                )
                        for target_model, _ in primary_models:
                            result["fields"].append(
                                (
                                    fpath,
                                    module,
                                    repo,
                                    target_model,
                                    node.name,
                                    attr_name,
                                    ftype,
                                    comodel,
                                    compute,
                                    related,
                                    store,
                                    company_dep,
                                    groups,
                                    stmt.lineno,
                                )
                            )

    return result


def _parse_xml_with_lines(file_path: Path) -> tuple[ET.Element | None, dict[int, int]]:
    """Parse XML using stdlib expat and return (root, {id(elem): line_number})."""
    line_map: dict[int, int] = {}
    stack: list[ET.Element] = []
    root: ET.Element | None = None

    parser = expat.ParserCreate()

    def start_element(name: str, attrs: dict[str, str]) -> None:
        nonlocal root
        elem = ET.Element(name, attrs)
        line_map[id(elem)] = parser.CurrentLineNumber
        if stack:
            stack[-1].append(elem)
        else:
            root = elem
        stack.append(elem)

    def end_element(_name: str) -> None:
        if stack:
            stack.pop()

    def char_data(data: str) -> None:
        if not stack:
            return
        cur = stack[-1]
        if len(cur):
            last = cur[-1]
            last.tail = (last.tail or "") + data
        else:
            cur.text = (cur.text or "") + data

    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = char_data

    try:
        raw = file_path.read_bytes()
        parser.Parse(raw, True)
    except Exception:
        return None, {}
    return root, line_map


def _extract_arch_xpaths(arch_elem: ET.Element, line_map: dict[int, int]) -> list[dict]:
    hits: list[dict] = []
    for elem in arch_elem.iter():
        if elem is arch_elem:
            continue
        tag = elem.tag
        pos = elem.attrib.get("position", "")
        if tag == "xpath":
            hits.append(
                {
                    "kind": "xpath",
                    "expr": elem.attrib.get("expr", ""),
                    "position": pos or "inside",
                    "line": line_map.get(id(elem), 0),
                }
            )
        elif pos:
            ident = elem.attrib.get("name") or elem.attrib.get("id") or elem.attrib.get("string") or ""
            expr = f"//{tag}[@name='{ident}']" if ident else f"//{tag}"
            hits.append(
                {
                    "kind": tag,
                    "expr": expr,
                    "position": pos,
                    "line": line_map.get(id(elem), 0),
                }
            )
    return hits


def parse_xml_file(file_path: Path, repo: str, module: str, data_order: int) -> dict:
    """Extract ir.ui.view, ir.rule, and XML ID / group references from an Odoo XML file."""
    result: dict = {"views": [], "rules": [], "refs": []}
    root, line_map = _parse_xml_with_lines(file_path)
    if root is None:
        return result

    fpath = str(file_path)

    for elem in root.iter():
        eline = line_map.get(id(elem), 0)
        ref_attr = elem.attrib.get("ref", "").strip()
        if ref_attr:
            qual = _qualify_xml_id(ref_attr, module)
            ctx = f"<{elem.tag} name='{elem.attrib.get('name', '')}'>" if elem.attrib.get("name") else f"<{elem.tag}>"
            result["refs"].append((qual, "xml_ref", fpath, module, repo, ctx, eline))

        groups_attr = elem.attrib.get("groups", "").strip()
        if groups_attr:
            ctx = f"<{elem.tag} name='{elem.attrib.get('name', '')}'>" if elem.attrib.get("name") else f"<{elem.tag}>"
            for grp in _split_groups_attr(groups_attr, module):
                result["refs"].append((grp, "xml_group", fpath, module, repo, ctx, eline))

        eval_attr = elem.attrib.get("eval", "")
        if eval_attr and "ref(" in eval_attr:
            ctx = f"<{elem.tag} name='{elem.attrib.get('name', '')}'>" if elem.attrib.get("name") else f"<{elem.tag}>"
            for m in _XML_EVAL_REF_RE.finditer(eval_attr):
                qual = _qualify_xml_id(m.group(1), module)
                result["refs"].append((qual, "xml_eval_ref", fpath, module, repo, ctx, eline))

    for rec in root.iter("record"):
        rec_model = rec.attrib.get("model", "")
        rec_id = _qualify_xml_id(rec.attrib.get("id", ""), module)
        rec_line = line_map.get(id(rec), 0)

        if rec_model == "ir.ui.view":
            model_name = ""
            inherit_id = ""
            priority = 16
            mode = ""
            groups: list[str] = []
            xpaths: list[dict] = []

            for f in rec.findall("field"):
                fname = f.attrib.get("name", "")
                if fname == "model":
                    model_name = (f.text or "").strip()
                elif fname == "inherit_id":
                    ref = f.attrib.get("ref", "")
                    if ref:
                        inherit_id = _qualify_xml_id(ref, module)
                elif fname == "priority":
                    raw_p = f.attrib.get("eval") or (f.text or "").strip()
                    try:
                        priority = int(raw_p)
                    except ValueError:
                        priority = 16
                elif fname == "mode":
                    mode = (f.text or "").strip()
                elif fname in ("groups_id", "group_ids"):
                    raw_g = f.attrib.get("eval") or f.attrib.get("ref") or (f.text or "").strip()
                    if raw_g:
                        groups.append(raw_g)
                elif fname == "arch":
                    xpaths = _extract_arch_xpaths(f, line_map)

            if not mode:
                mode = "extension" if inherit_id else "primary"

            result["views"].append(
                (
                    rec_id,
                    fpath,
                    module,
                    repo,
                    model_name,
                    inherit_id,
                    priority,
                    mode,
                    ", ".join(groups),
                    data_order,
                    json.dumps(xpaths),
                    rec_line,
                )
            )

        elif rec_model == "ir.rule":
            rule_name = ""
            model_ref = ""
            domain_force = ""
            groups_raw = ""
            is_global = 1
            perms_map = {"r": "1", "w": "1", "c": "1", "u": "1"}

            for f in rec.findall("field"):
                fname = f.attrib.get("name", "")
                if fname == "name":
                    rule_name = (f.text or "").strip()
                elif fname == "model_id":
                    model_ref = f.attrib.get("ref", "").strip()
                elif fname == "domain_force":
                    domain_force = re.sub(r"\s+", " ", (f.text or "").strip())
                elif fname == "groups":
                    groups_raw = re.sub(r"\s+", " ", (f.attrib.get("eval") or f.attrib.get("ref") or (f.text or "")).strip())
                    if groups_raw:
                        is_global = 0
                elif fname == "global":
                    val = (f.attrib.get("eval") or (f.text or "")).strip().lower()
                    is_global = 0 if val in ("false", "0") else 1
                elif fname == "perm_read":
                    perms_map["r"] = "0" if (f.attrib.get("eval") or (f.text or "")).strip().lower() in ("false", "0") else "1"
                elif fname == "perm_write":
                    perms_map["w"] = "0" if (f.attrib.get("eval") or (f.text or "")).strip().lower() in ("false", "0") else "1"
                elif fname == "perm_create":
                    perms_map["c"] = "0" if (f.attrib.get("eval") or (f.text or "")).strip().lower() in ("false", "0") else "1"
                elif fname == "perm_unlink":
                    perms_map["u"] = "0" if (f.attrib.get("eval") or (f.text or "")).strip().lower() in ("false", "0") else "1"

            perms = "".join(k for k in ("r", "w", "c", "u") if perms_map[k] == "1")
            result["rules"].append(
                (
                    rec_id,
                    fpath,
                    module,
                    repo,
                    model_ref,
                    "",
                    rule_name,
                    domain_force,
                    groups_raw,
                    is_global,
                    perms,
                    rec_line,
                )
            )

    return result


def parse_acl_csv(file_path: Path, repo: str, module: str) -> list[tuple]:
    """Extract ir.model.access.csv rows."""
    rows: list[tuple] = []
    fpath = str(file_path)
    try:
        with file_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            for idx, row in enumerate(reader, start=2):
                xml_id = _qualify_xml_id((row.get("id") or "").strip(), module)
                model_ref = (row.get("model_id:id") or "").strip()
                group_id = (row.get("group_id:id") or "").strip()
                if not model_ref:
                    continue
                perms = ""
                for col, ch in (("perm_read", "r"), ("perm_write", "w"), ("perm_create", "c"), ("perm_unlink", "u")):
                    if (row.get(col) or "").strip() in ("1", "True", "true"):
                        perms += ch
                rows.append((xml_id, fpath, module, repo, model_ref, "", group_id, perms or "-", idx))
    except Exception:
        return []
    return rows


def _resolve_model_ref(model_ref: str, ref_lookup: dict[str, str]) -> str:
    """Resolve 'account.model_account_move' or 'model_account_move' to 'account.move'."""
    if not model_ref:
        return ""
    bare = model_ref.split(".", 1)[1] if "." in model_ref else model_ref
    if bare in ref_lookup:
        return ref_lookup[bare]
    if bare.startswith("model_"):
        return bare[len("model_") :].replace("_", ".")
    return bare
