"""Compact, token-budgeted text formatters for odoo-graph."""

from __future__ import annotations


def _cap(items: list, limit: int) -> tuple[list, int]:
    if limit > 0 and len(items) > limit:
        return items[:limit], len(items) - limit
    return items, 0


def _fmt_impact(data: dict, limit: int = 25) -> str:
    label = f"{data['model']}.{data['member']}" if data["member"] else data["model"]
    lines = [f"IMPACT {label}:"]
    if data["mro"]:
        shown, extra = _cap(data["mro"], limit)
        lines.append(f"  MRO / Overrides ({len(data['mro'])}):")
        for it in shown:
            if data["member"]:
                sup = "[super]" if it["calls_super"] else "[NO super]"
                lines.append(f"    - [{it['module']} | {it['repo']}] {it['file']}:{it['line']} - {it['signature']} {sup}")
            else:
                lines.append(f"    - [{it['module']} | {it['repo']}] ({it['kind']}) {it['class_name']} - {it['file']}:{it['line']}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["field_definitions"]:
        shown, extra = _cap(data["field_definitions"], limit)
        lines.append(f"  Field definitions ({len(data['field_definitions'])}):")
        for d in shown:
            lines.append(f"    - [{d['module']} | {d['repo']}] {d['file']}:{d['line']} - {d['field_type']} compute={d['compute'] or '-'} related={d['related'] or '-'}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["field_reactions"]:
        shown, extra = _cap(data["field_reactions"], limit)
        lines.append(f"  Decorator reactions ({len(data['field_reactions'])}):")
        for r in shown:
            lines.append(f"    - [{r['module']} | {r['repo']}] {r['file']}:{r['line']} {r['method_name']}() {' '.join(r['triggers'])}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data.get("related_fields"):
        shown, extra = _cap(data["related_fields"], limit)
        lines.append(f"  Related fields ({len(data['related_fields'])}):")
        for r in shown:
            st = f" store={r['store']}" if r["store"] else ""
            lines.append(
                f"    - [{r['module']} | {r['repo']}] {r['model_name']}.{r['field_name']} ({r['field_type']}, related={r['related']}{st}) - {r['file']}:{r['line']}"
            )
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["incoming_relations"] and not data["member"]:
        shown, extra = _cap(data["incoming_relations"], limit)
        lines.append(f"  Incoming relational fields ({len(data['incoming_relations'])}):")
        for r in shown:
            lines.append(f"    - [{r['module']} | {r['repo']}] {r['source_model']}.{r['field']} ({r['type']}) - {r['file']}:{r['line']}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["views"]:
        shown, extra = _cap(data["views"], limit)
        lines.append(f"  Affected views ({len(data['views'])}):")
        for v in shown:
            xp_note = f" ({len(v['xpaths'])} matching xpaths)" if data["member"] else ""
            lines.append(f"    - [{v['module']} | {v['repo']}] {v['xml_id']}{xp_note} - {v['file']}:{v['line']}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if not data["member"]:
        lines.append(f"  Security: {data['acls_count']} ACLs, {data['rules_count']} record rules, {len(data['constraints'])} constraints")
    return "\n".join(lines)


def _fmt_context(data: dict, limit: int = 20) -> str:
    lines = [f"CONTEXT {data['model']}:"]
    shown_mro, extra_mro = _cap(data["mro"], limit)
    lines.append(f"  Modules in MRO ({len(data['mro'])}):")
    for i, it in enumerate(shown_mro, 1):
        lines.append(f"    {i}. [{it['module']} | {it['repo']}] ({it['kind']}) {it['file']}:{it['line']}")
    if extra_mro:
        lines.append(f"    ... +{extra_mro} more (use --limit 0 for all)")
    if data["custom_fields"]:
        shown_f, extra_f = _cap(data["custom_fields"], limit)
        lines.append(f"  Custom computed/relational fields ({len(shown_f)} shown, {len(data['custom_fields'])} custom / {data['key_fields_count']} total):")
        for f in shown_f:
            meta = f["comodel"] or f["compute"] or f["related"]
            lines.append(f"    - [{f['module']}] {f['field_name']}: {f['field_type']} ({meta})")
        if extra_f:
            lines.append(f"    ... +{extra_f} more (use --limit 0 for all)")
    shown_v, extra_v = _cap(data["custom_views"], limit)
    lines.append(f"  Views: {data['views_total']} total, {len(data['custom_views'])} custom overrides")
    for v in shown_v:
        lines.append(f"    - [{v['module']}] {v['xml_id']} -> {v['inherit_id'] or '(primary)'} - {v['file']}:{v['line']}")
    if extra_v:
        lines.append(f"    ... +{extra_v} more (use --limit 0 for all)")
    lines.append(f"  Security: {data['acls_count']} ACLs, {data['rules_count']} record rules, {len(data['constraints'])} constraints")
    return "\n".join(lines)


def _fmt_search(data: dict) -> str:
    lines = [f"SEARCH '{data['query']}':"]
    total = 0
    for section, rows in data["hits"].items():
        if not rows:
            continue
        total += len(rows)
        lines.append(f"  {section} ({len(rows)}):")
        for r in rows:
            if section == "models":
                lines.append(f"    - {r['model']} [{r['module']} | {r['repo']}] ({r['kind']}) - {r['file']}:{r['line']}")
            elif section == "methods":
                lines.append(f"    - {r['model']}.{r['method']} [{r['module']} | {r['repo']}] - {r['file']}:{r['line']}")
            elif section == "fields":
                lines.append(f"    - {r['model']}.{r['field']} ({r['type']}) [{r['module']} | {r['repo']}] - {r['file']}:{r['line']}")
            elif section == "views":
                lines.append(f"    - {r['xml_id']} (model={r['model']}) [{r['module']} | {r['repo']}] - {r['file']}:{r['line']}")
    if total == 0:
        lines.append("  no matches")
    return "\n".join(lines)


def _fmt_mro(data: dict, limit: int = 0) -> str:
    items = data["items"]
    header = f"MRO {data['model']}" + (f".{data['method']}" if data["method"] else "")
    if not items:
        return f"{header}: no matches"
    shown, extra = _cap(items, limit)
    lines = [f"{header} ({len(items)} in load order):"]
    for i, it in enumerate(shown, 1):
        if data["method"]:
            sup = "[super]" if it["calls_super"] else "[NO super]"
            decs = (" " + " ".join(f"@{d}" for d in it["decorators"])) if it["decorators"] else ""
            lines.append(
                f"  {i}. [{it['module']} | {it['repo']}] {it['file']}:{it['line']} - {it['signature']} {sup}{decs}"
            )
        else:
            extra_info = ""
            if it["inherit"]:
                extra_info += f" _inherit={it['inherit']}"
            if it["inherits"]:
                extra_info += f" _inherits={it['inherits']}"
            lines.append(
                f"  {i}. [{it['module']} | {it['repo']}] ({it['kind']}) {it['class_name']} - {it['file']}:{it['line']}{extra_info}"
            )
    if extra:
        lines.append(f"  ... +{extra} more (use --limit 0 for all)")
    return "\n".join(lines)


def _fmt_field(data: dict, limit: int = 25) -> str:
    lines = [f"FIELD {data['model']}.{data['field']}:"]
    defs = data["definitions"]
    if not defs:
        lines.append("  Definitions: none")
    else:
        shown_d, extra_d = _cap(defs, limit)
        lines.append(f"  Definitions ({len(defs)} in load order):")
        for i, d in enumerate(shown_d, 1):
            attrs = [d["field_type"]]
            if d["comodel"]:
                attrs.append(f"comodel={d['comodel']}")
            if d["compute"]:
                attrs.append(f"compute={d['compute']}")
            if d["related"]:
                attrs.append(f"related={d['related']}")
            if d["store"]:
                attrs.append(f"store={d['store']}")
            if d["company_dependent"]:
                attrs.append(f"company_dependent={d['company_dependent']}")
            if d["groups"]:
                attrs.append(f"groups={d['groups']}")
            lines.append(f"    {i}. [{d['module']} | {d['repo']}] {d['file']}:{d['line']} - {', '.join(attrs)}")
        if extra_d:
            lines.append(f"    ... +{extra_d} more (use --limit 0 for all)")

    rx = data["reactions"]
    if not rx:
        lines.append("  Decorators (@api.depends/@onchange/@constrains): none")
    else:
        shown_r, extra_r = _cap(rx, limit)
        lines.append(f"  Decorators ({len(rx)}):")
        for r in shown_r:
            lines.append(
                f"    - [{r['module']} | {r['repo']}] {r['file']}:{r['line']} {r['method_name']}() - {' '.join(r['triggers'])}"
            )
        if extra_r:
            lines.append(f"    ... +{extra_r} more (use --limit 0 for all)")
    rel = data.get("related_fields") or []
    if rel:
        shown_rel, extra_rel = _cap(rel, limit)
        lines.append(f"  Related fields ({len(rel)}):")
        for r in shown_rel:
            st = f" store={r['store']}" if r["store"] else ""
            lines.append(
                f"    - [{r['module']} | {r['repo']}] {r['model_name']}.{r['field_name']} ({r['field_type']}, related={r['related']}{st}) - {r['file']}:{r['line']}"
            )
        if extra_rel:
            lines.append(f"    ... +{extra_rel} more (use --limit 0 for all)")
    return "\n".join(lines)


def _fmt_view_node(node: dict, depth: int, lines: list[str], budget: list[int]) -> None:
    if budget[0] == 0:
        budget[1] += 1
        return
    if budget[0] > 0:
        budget[0] -= 1
    indent = "  " * depth
    prefix = "└─ " if depth > 0 else ""
    inh = f" (inherits {node['inherit_id']})" if node["inherit_id"] and depth == 0 else ""
    grp = f" groups={node['groups']}" if node["groups"] else ""
    lines.append(
        f"{indent}{prefix}{node['xml_id']} [{node['module']} | {node['repo']}] "
        f"model={node['model_name'] or '?'} mode={node['mode']} prio={node['priority']}{inh}{grp} - {node['file']}:{node['line']}"
    )
    for xp in node["xpaths"]:
        lines.append(f"{indent}   · {xp['position']}: {xp['expr']} (L{xp['line']})")
    for child in node.get("children", []):
        _fmt_view_node(child, depth + 1, lines, budget)


def _fmt_view(data: dict, limit: int = 40) -> str:
    trees = data["trees"]
    if not trees:
        return f"VIEW {data['target']}: no matches"
    lines = [f"VIEW {data['target']} ({len(trees)} root(s)):"]
    budget = [limit if limit > 0 else -1, 0]
    for t in trees:
        _fmt_view_node(t, 0, lines, budget)
    if budget[1] > 0:
        lines.append(f"... +{budget[1]} more view node(s) (use --limit 0 for all)")
    if data.get("hidden_count"):
        lines.append(f"... {data['hidden_count']} filtered view override(s) hidden (omit --custom-only/--repo for all)")
    return "\n".join(lines)


def _fmt_security(data: dict, limit: int = 25) -> str:
    lines = [f"SECURITY {data['model']}:"]
    if data["acls"]:
        shown, extra = _cap(data["acls"], limit)
        lines.append(f"  ACLs ({len(data['acls'])}):")
        for a in shown:
            lines.append(f"    - [{a['module']}] {a['group']} perms={a['perms']} ({a['xml_id']}) - {a['file']}:{a['line']}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    else:
        lines.append("  ACLs: none")

    if data["record_rules"]:
        shown, extra = _cap(data["record_rules"], limit)
        lines.append(f"  Record rules ({len(data['record_rules'])}):")
        for r in shown:
            scope = "[GLOBAL]" if r["is_global"] else f"groups={r['groups']}"
            lines.append(
                f"    - [{r['module']}] {r['xml_id']} {scope} perms={r['perms']} domain={r['domain_force']} - {r['file']}:{r['line']}"
            )
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    else:
        lines.append("  Record rules: none")

    if data["field_groups"]:
        shown, extra = _cap(data["field_groups"], limit)
        lines.append(f"  Field groups ({len(data['field_groups'])}):")
        for f in shown:
            lines.append(f"    - [{f['module']}] {f['field']} groups={f['groups']} - {f['file']}:{f['line']}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")

    if data["constraints"]:
        shown, extra = _cap(data["constraints"], limit)
        lines.append(f"  Constraints/Indexes ({len(data['constraints'])}):")
        for c in shown:
            lines.append(f"    - [{c['module']}] ({c['kind']}) {c['name']}: {c['definition']} - {c['file']}:{c['line']}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")

    return "\n".join(lines)


def _fmt_refs(data: dict, limit: int = 30) -> str:
    items = data["items"]
    if not items:
        return f"REFS {data['target']}: no matches"
    shown, extra = _cap(items, limit)
    lines = [f"REFS {data['target']} ({len(items)}):"]
    for it in shown:
        lines.append(
            f"  - [{it['kind']}] [{it['module']} | {it['repo']}] {it['file']}:{it['line']} - {it['context']} ({it['target']})"
        )
    if extra:
        lines.append(f"  ... +{extra} more (use --limit 0 for all)")
    return "\n".join(lines)


def _fmt_diff(data: dict, limit: int = 25) -> str:
    lines = [f"DIFF BLAST RADIUS (base={data['base']}, {len(data['changed_files'])} indexed file(s)):"]
    if not data["changed_files"]:
        lines.append("  No indexed files changed.")
        return "\n".join(lines)
    if data["touched_models"]:
        shown, extra = _cap(data["touched_models"], limit)
        lines.append(f"  Touched models ({len(data['touched_models'])}):")
        for m in shown:
            others = ", ".join(m["other_modules"][:8]) if m["other_modules"] else "none"
            lines.append(f"    - {m['model']} (MRO={m['mro_count']}, other modules: {others})")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["touched_methods"]:
        shown, extra = _cap(data["touched_methods"], limit)
        lines.append(f"  Methods with external overrides ({len(data['touched_methods'])}):")
        for m in shown:
            mods = ", ".join(f"{o['module']}({o['file']}:{o['line']})" for o in m["other_overrides"][:5])
            lines.append(f"    - {m['model']}.{m['method']} -> {mods}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["touched_fields"]:
        shown, extra = _cap(data["touched_fields"], limit)
        lines.append(f"  Fields with external decorators ({len(data['touched_fields'])}):")
        for f in shown:
            rxs = ", ".join(f"{r['module']}.{r['method']}()" for r in f["external_reactions"][:5])
            lines.append(f"    - {f['model']}.{f['field']} -> {rxs}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    if data["touched_views"]:
        shown, extra = _cap(data["touched_views"], limit)
        lines.append(f"  Touched views ({len(data['touched_views'])}):")
        for v in shown:
            kids = ", ".join(c["xml_id"] for c in v["child_views"][:5]) if v["child_views"] else "no child views"
            lines.append(f"    - {v['xml_id']} ({v['model'] or '?'}) -> {kids}")
        if extra:
            lines.append(f"    ... +{extra} more (use --limit 0 for all)")
    return "\n".join(lines)
