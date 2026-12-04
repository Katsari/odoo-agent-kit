# odoo-agent-kit

Offline AST/XML code graph, Odoo 19 static linter, GitHub Action, and agent skill for AI coding agents and CI.

## Why

Odoo codebases are hard for AI coding agents to navigate with `grep` or `rg`. A single model (`account.move`) or form view (`account.view_move_form`) is spread across dozens of inherited modules whose real execution order depends on `__manifest__.py` dependencies, `data` load order, and view `priority`. Text search cannot see that order, cannot tell whether an override calls `super()`, and misses `@api.depends`, `related=` fields, and XML `xpath` chains.

Without a code graph, an agent spends 10-20 tool calls and thousands of context tokens running extra searches across modules to orient itself, and still risks missing a downstream override or writing removed Odoo 17/18 patterns (`stock.valuation.layer`, `_sql_constraints`, `<tree>`, `attrs=`).

`odoo-agent-kit` replaces that loop with fast, capped CLI queries:

- **One command instead of a grep loop:** get the exact `file:line` locations of every override, dependency, or `xpath` in `__manifest__.py` load order (~0.2s), so the agent reads only the lines that matter and keeps context small.
- **No server, no MCP overhead:** pure Python 3.10+ standard library, zero dependencies, local SQLite index that auto-refreshes changed files.
- **Catch Odoo 19 breaks before running Odoo:** `odoo-lint --changed` checks only the files you touched against 35+ Odoo 19 AST, XML, and module-level rules in under a second.

## What you get

- **`odoo-graph`**: Auto-refreshing SQLite index of Odoo models, method overrides (in `__manifest__.py` load order), fields, `@api.depends` reactions, XML view inheritance trees, XML ID references, `ir.rule` record rules, ACLs, constraints, and `git diff` blast radius. Compact capped output by default to keep agent context small.
- **`odoo-lint`**: Static AST, XML, and module-level linter that catches Odoo 19 breaking changes (`stock.valuation.layer`, `_sql_constraints`, `<tree>`, `attrs=`, `res.groups.category_id`, `account.payment` `posted` state), duplicate methods/fields/XML IDs, missing ACLs or manifest files, and multi-company traps, with `--changed` / `--base` git-diff filtering.
- **GitHub Action**: Drop-in PR check with inline `::error` and `::warning` annotations (~1s, no install step).
- **Agent skill**: Concise, context-conscious workflow (`skills/odoo-agent-kit/SKILL.md`) teaching coding agents which `odoo-graph` query to run before editing and how to verify with `odoo-graph diff` and `odoo-lint --changed`.

## Install

```bash
# CLI tools (odoo-graph + odoo-lint)
uv tool install odoo-agent-kit
# or: pip install odoo-agent-kit

# Agent skill (works with any compatible AI coding agent)
npx skills add Katsari/odoo-agent-kit
```

## `odoo-graph`

Build an index from your addon directories (or drop a `.odoo-graph.json` in your repo root):

```bash
odoo-graph build \
  --repo core=/path/to/odoo/addons \
  --only core=base,web,mail,account,stock,sale,purchase \
  --repo custom=/path/to/my-addons
```

| Command | Purpose |
| --- | --- |
| `odoo-graph build [--rebuild]` | Build or incrementally update the SQLite index (`mtime`/`size` fast-path + SHA-256 skip). |
| `odoo-graph stats` | Show DB size and indexed counts. |
| `odoo-graph context <model>` | One-shot summary: inheritance chain, fields, views, security counts (`--custom-only`, `--repo NAME`). |
| `odoo-graph mro <model> [method]` | Method Resolution Order: every class or method override in load order, with `[super]` / `[NO super]` checks (`--custom-only`, `--repo NAME`). |
| `odoo-graph field <model>.<field>` | Field definitions/overrides, `@api.depends`/`onchange`/`constrains` reactions, and cross-model `related=` fields. |
| `odoo-graph view <xml_id_or_model>` | Recursive `ir.ui.view` inheritance tree in load, manifest `data`, and `priority` order with exact xpath line numbers (`--custom-only`, `--repo NAME`). |
| `odoo-graph security <model>` | `ir.model.access.csv` ACLs, `ir.rule` record rules, field `groups=`, and `models.Constraint` / `models.Index`. |
| `odoo-graph impact <model>[.<member>]` | Blast radius before editing: overrides, decorator reactions, incoming relational fields, affected views. |
| `odoo-graph refs <xml_id>` | Reverse lookup across Python (`env.ref`, `has_group`, `groups=`), XML (`ref=`, `groups=`, `eval=`), and ACL CSVs. |
| `odoo-graph diff [base]` | Blast radius of your current `git diff`: touched models, external overrides, decorator reactions, and child views. |
| `odoo-graph search <query> [--kind ...]` | Substring search across models, methods, fields, and views. |

Queries auto-refresh changed files on disk before reading (skip with `--no-refresh`). All commands accept `--json`, `--limit N` (`0` = unlimited, default caps keep output compact), and `--db PATH` (or `ODOO_GRAPH_DB`).

### Typical workflow

```bash
odoo-graph context account.move --custom-only   # orient without core noise
odoo-graph mro account.move action_post         # check load order + [NO super]
odoo-graph refs account.view_move_form          # find Python/XML/ACL callers
odoo-graph diff                                 # blast radius of your git diff
odoo-lint --changed                             # lint only touched Odoo 19 files
```

### Example

```bash
$ odoo-graph mro account.move action_post
MRO account.move.action_post (4 in load order):
  1. [account | core] .../account/models/account_move.py:4512 - def action_post(self) [NO super]
  2. [sale | core] .../sale/models/account_move.py:41 - def action_post(self) [super]
  3. [my_invoicing | custom] .../my_invoicing/models/account_move.py:188 - def action_post(self) [super]
  4. [my_fiscal | custom] .../my_fiscal/models/account_move.py:92 - def action_post(self) [super]
```

<details>
<summary>Optional <code>.odoo-graph.json</code> config (run commands with zero flags)</summary>

```json
{
  "db": ".odoo-graph.sqlite",
  "repos": [
    {
      "name": "core",
      "path": "/path/to/odoo/addons",
      "modules": ["base", "web", "mail", "account", "stock", "sale", "purchase"]
    },
    {
      "name": "custom",
      "path": "/path/to/my-addons"
    }
  ]
}
```

</details>

## `odoo-lint`

```bash
odoo-lint ./my_addons
odoo-lint --changed ./my_addons                 # only git-modified and untracked files
odoo-lint --base origin/main ./my_addons        # diff against another git ref
odoo-lint ./my_addons --exclude legacy_module --strict-x2many --limit 20 --json
```

<details>
<summary>Odoo 19 rules checked (35+ AST, XML &amp; module checks)</summary>

| Rule | Severity | Catches |
| --- | --- | --- |
| `O19-SVL-MODEL` / `O19-SVL-FIELD` | error | Removed `stock.valuation.layer`, `stock_valuation_layer_ids`, `quantity_svl`, `value_svl`, interim stock accounts. |
| `O19-PROC-GROUP` | error | `procurement.group` replaced by `stock.reference`. |
| `O19-UOM-CAT` / `O19-UOM-PO` | error | Removed `uom.category` and `product.template.uom_po_id`. |
| `O19-FP-TAX-MODEL` | error | Removed `account.fiscal.position.tax`. |
| `O19-SQL-CONSTRAINTS` | error | Removed `_sql_constraints` (use `models.Constraint`). |
| `O19-EMPTY-CONSTRAINT` | error | `models.Constraint("")` with an empty SQL definition. |
| `O19-API-LIST-ARG` | error | `@api.depends(["a"])` / `@api.constrains(["a"])` / `@api.onchange(["a"])` passed a list instead of string args. |
| `O19-DUP-METHOD` / `O19-DUP-FIELD` | error | Duplicate method or field definitions in the same model class (silent Python overwrite). |
| `O19-ENV-SHORTCUT` | error | Removed `self._cr`, `self._context`, `self._uid` (use `self.env.*`). |
| `O19-CHECK-ACCESS` | error | Removed `check_access_rights()` / `check_access_rule()` (use `check_access()`). |
| `O19-NAME-GET` | error | Removed `name_get()` (override `_compute_display_name`). |
| `O19-API-RETURNS` | error | Removed `@api.returns`. |
| `O19-ROUTE-JSON` | error | `@http.route(type='json')` renamed to `type='jsonrpc'`. |
| `O19-TOOLS-SQL` | error | `drop_index`, `index_exists`, `column_exists`, `create_column` moved to `odoo.tools.sql`. |
| `O19-I18N-FSTRING` / `O19-SELECTION-I18N` | error | `_(f"...")` f-string translations and `_()` inside `fields.Selection`. |
| `O19-SQL-FSTRING` | error | `cr.execute(f"...")` SQL injection risk. |
| `O19-XML-TREE` / `O19-XML-ATTRS` / `O19-XML-STATES` | error | Removed `<tree>`, `attrs=`, and `states=` in XML views. |
| `O19-XML-TESC` / `O19-XML-TRAW` | error | Removed QWeb `t-esc` and `t-raw` (use `t-out`). |
| `O19-MANIFEST-MISSING-FILE` | error | File listed in `__manifest__.py` `data`/`demo` does not exist on disk. |
| `O19-ACL-NOT-IN-MANIFEST` | error | `security/ir.model.access.csv` exists on disk but is not listed in `__manifest__.py` `data`. |
| `O19-MISSING-ACL` | error | New `models.Model` defined in a module with no `ir.model.access.csv` entry. |
| `O19-DUP-XML-ID` | error | Duplicate XML ID across `data` (or `demo`) files in the same module. |
| `O19-DISPLAY-TYPE-TRUTHY` | warning | `not line.display_type` check (in Odoo 19 normal lines have `display_type == 'product'`). |
| `O19-MISSING-SUPER` | warning | Lifecycle override (`create`, `write`, `unlink`, `action_post`, `action_confirm`, `action_cancel`, `button_validate`, `_compute_display_name`) missing `super()`. |
| `O19-CR-COMMIT` | warning | `cr.commit()` inside model/wizard code (breaks transactions and test rollbacks). |
| `O19-ENV-COMPANY-RECORDSET` | warning | `self.env.company` inside `account.move` / `account.payment` / `stock.picking` record methods instead of `record.company_id`. |
| `O19-RULE-USER-COMPANY` | warning | `user.company_id` in `ir.rule` `domain_force` instead of `company_ids`. |
| `O19-MISSING-COMPANY-RULE` | warning | New `models.Model` with `company_id` field and no `ir.rule` in module `data`. |
| `O19-PAY-POSTED` | warning | Comparing `account.payment` `state` to `'posted'` (Odoo 19 uses `'in_process'`/`'paid'`). |
| `O19-ACC-DEPRECATED` | warning | `account.account.deprecated` replaced by `active`. |
| `O19-GRP-CAT` | warning | `res.groups.category_id` replaced by `privilege_id`. |
| `O19-USER-GROUPS` / `O19-XML-GROUPS-ID` | warning | `res.users.groups_id` renamed to `group_ids`. |
| `O19-X2MANY-TUPLE` | warning | Legacy `(0, 0, ...)` x2many tuple commands (`--strict-x2many`). |

</details>

## GitHub Action

Drop this into `.github/workflows/odoo19-lint.yml` to lint changed files on every PR (with inline annotations) and run a full-repo scan on demand:

```yaml
name: Odoo 19 Lint

on:
  pull_request:
    branches: ["19.0", "main"]
  workflow_dispatch:

concurrency:
  group: odoo19-lint-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Lint PR changes
        if: github.event_name == 'pull_request'
        uses: Katsari/odoo-agent-kit@v0.2.0
        with:
          base: ${{ github.event.pull_request.base.sha }}
          strict-x2many: "true"
          ruff: "true"

      - name: Lint full repository
        if: github.event_name == 'workflow_dispatch'
        uses: Katsari/odoo-agent-kit@v0.2.0
        with:
          exclude: "third_party"
          ruff: "true"
```

All inputs are optional (`.git`, `.github`, `__pycache__`, and `.venv` are already skipped by default):

| Input | Default | Description |
| --- | --- | --- |
| `path` | `"."` | File or directory to scan (space-separated for multiple). |
| `exclude` | `""` | Comma-separated module or directory names to skip. |
| `base` | `""` | Git ref to diff against via `merge-base` (implies `changed-only`). |
| `changed-only` | `"false"` | Only lint git-changed and untracked files against `HEAD`. |
| `strict-x2many` | `"false"` | Warn on legacy `(0, 0, ...)` x2many tuple commands. |
| `fail-on-warn` | `"false"` | Fail the workflow on warnings as well as errors. |
| `ruff` | `"false"` | Also run Ruff on the same Python files (uses repo `ruff.toml`/`pyproject.toml` if present, else `E9,F,B` with `__init__.py:F401` ignored). |
| `ruff-select` | `""` | Optional Ruff rule codes to select (overrides the default `E9,F,B` or repo `select`). |

## Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT
