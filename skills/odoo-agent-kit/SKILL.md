---
name: odoo-agent-kit
description: Use odoo-graph and odoo-lint to explore Odoo inheritance chains, views, fields, XML ID references, security rules, and blast radius before editing, and to catch Odoo 19 breaking changes before finishing. Trigger when reading, modifying, reviewing, or debugging Odoo modules.
---

# Odoo Agent Kit

Use `odoo-graph` to locate exact files and line numbers before reading code, instead of running repeated `rg`/`grep` loops across modules. Run `odoo-graph diff` and `odoo-lint --changed` before finishing any Odoo 19 edit.

## Keep context small

- **Default text output first.** Avoid `--json` unless piping to a script; text output uses far fewer tokens.
- **Start narrow.** Run `odoo-graph context <model> --custom-only` (or `--repo <name>`) before full `context`, and keep default `--limit` caps. Pass `--limit 0` only when you need every row.
- **Jump straight to printed file:line.** Read only the relevant slice around the lines `odoo-graph` returns.
- **Auto-refresh:** queries automatically re-index files changed on disk. When running several read-only queries in a row with no edits between them, add `--no-refresh` after the first call.

## Pick the right query for your task

Run only the command that answers your current question:

- **Orient on a model:** `odoo-graph context <model> --custom-only`
- **Override or debug a method:** `odoo-graph mro <model> <method>` (add `--custom-only` to skip core; check load order and `[NO super]` entries so you do not shadow downstream modules)
- **Trace a field, decorators, and cross-model `related=`:** `odoo-graph field <model>.<field>` (`@api.depends`, `@api.onchange`, `@api.constrains`, `related=`)
- **Write or debug an XML `xpath`:** `odoo-graph view <xml_id_or_model> --custom-only` (load, manifest `data`, and `priority` order with xpath line numbers; omit `--custom-only` to include core xpaths)
- **Rename or remove an XML ID, view, or group:** `odoo-graph refs <xml_id>` (Python `env.ref`/`has_group`/`groups=`, XML `ref=`/`groups=`/`eval=`, and ACL CSVs)
- **Audit access and constraints:** `odoo-graph security <model>` (ACLs, `ir.rule` record rules, field `groups=`, `models.Constraint`, `models.Index`)
- **Check blast radius before editing a member:** `odoo-graph impact <model>.<field_or_method>` (prefer `<model>.<member>` over broad `impact <model>`)
- **Find an unknown symbol:** `odoo-graph search <term> --kind model|method|field|view --limit 15`

If no SQLite index exists yet, build it once with `odoo-graph build` (auto-discovers `.odoo-graph.json`).

## Before finishing or reviewing an Odoo 19 edit

1. **Check blast radius of your git diff** (catches external overrides, decorator reactions, and child views you did not touch):
   ```bash
   odoo-graph diff
   odoo-graph diff origin/main
   ```
   In multi-repo setups where the index lives outside the git repo, set `ODOO_GRAPH_DB` or pass `--db <path>` / `--repo-dir <path>`.
2. **Lint only your changed files** (avoids noise from untouched modules):
   ```bash
   odoo-lint --changed
   odoo-lint --base origin/main
   ```
   Use `odoo-lint <path/to/module>` for a full module audit, and `--strict-x2many` to flag legacy `(0, 0, ...)` tuples.

Fix every `error` and review every `warning` before reporting work complete.
