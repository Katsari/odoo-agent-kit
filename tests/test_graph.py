"""Offline unit tests for odoo_agent_kit.graph."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from odoo_agent_kit import graph as odoo_graph


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


class TestOdooGraph(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "graph.sqlite"

        self.core = self.tmp / "core"
        _write(
            self.core / "base" / "__manifest__.py",
            "{'name': 'Base', 'depends': [], 'data': []}",
        )
        _write(
            self.core / "base" / "models" / "res_partner.py",
            """
            from odoo import models, fields

            class ResPartner(models.Model):
                _name = 'res.partner'
                name = fields.Char(required=True)
            """,
        )

        _write(
            self.core / "account" / "__manifest__.py",
            """
            {
                'name': 'Account',
                'depends': ['base'],
                'data': [
                    'security/ir.model.access.csv',
                    'security/account_security.xml',
                    'views/account_move_views.xml',
                ],
            }
            """,
        )
        _write(
            self.core / "account" / "models" / "account_move.py",
            """
            from odoo import api, fields, models

            class AccountMove(models.Model):
                _name = 'account.move'
                _inherit = ['mail.thread']
                _unique_name = models.Constraint('UNIQUE(name)', 'Name must be unique')

                name = fields.Char()
                amount_total = fields.Monetary(compute='_compute_amount', store=True)
                partner_id = fields.Many2one('res.partner', groups='account.group_account_user')

                @api.depends('line_ids.amount_total')
                def _compute_amount(self):
                    pass

                def action_post(self, soft=True):
                    def helper():
                        super()
                    return self.env.ref('account.view_move_form')
            """,
        )
        _write(
            self.core / "account" / "security" / "ir.model.access.csv",
            """
            id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink
            access_account_move_user,account.move user,model_account_move,account.group_account_user,1,1,1,0
            """,
        )
        _write(
            self.core / "account" / "security" / "account_security.xml",
            """
            <odoo>
              <record id="account_move_comp_rule" model="ir.rule">
                <field name="name">Account Move multi-company</field>
                <field name="model_id" ref="model_account_move"/>
                <field name="domain_force">[('company_id', 'in', company_ids)]</field>
              </record>
              <record id="account_move_user_rule" model="ir.rule">
                <field name="name">Account Move user</field>
                <field name="model_id" ref="model_account_move"/>
                <field name="groups" eval="[(4, ref('account.group_account_user'))]"/>
                <field name="perm_unlink" eval="False"/>
                <field name="domain_force">[('create_uid', '=', user.id)]</field>
              </record>
            </odoo>
            """,
        )
        _write(
            self.core / "account" / "views" / "account_move_views.xml",
            """
            <odoo>
              <record id="view_move_form" model="ir.ui.view">
                <field name="name">account.move.form</field>
                <field name="model">account.move</field>
                <field name="arch" type="xml">
                  <form><field name="name" groups="account.group_account_user"/></form>
                </field>
              </record>
              <record id="view_move_form_local_ext" model="ir.ui.view">
                <field name="name">account.move.form.local</field>
                <field name="model">account.move</field>
                <field name="inherit_id" ref="view_move_form"/>
                <field name="priority" eval="20"/>
                <field name="arch" type="xml">
                  <field name="name" position="after">
                    <field name="amount_total"/>
                  </field>
                </field>
              </record>
            </odoo>
            """,
        )

        self.custom = self.tmp / "custom"
        _write(
            self.custom / "my_custom" / "__manifest__.py",
            """
            {
                'name': 'Custom',
                'depends': ['account'],
                'data': ['views/move_custom.xml'],
            }
            """,
        )
        _write(
            self.custom / "my_custom" / "models" / "move_custom.py",
            """
            from odoo import api, fields, models

            class AccountMoveCustom(models.Model):
                _inherit = 'account.move'
                _sql_constraints = [('legacy_uniq', 'UNIQUE(custom_ref)', 'dup')]

                amount_total = fields.Monetary(company_dependent=False, store=True)
                custom_ref = fields.Char()
                customXref = fields.Char()

                @api.constrains('amount_total')
                def _check_amount_custom(self):
                    if self.env.user.has_group('account.group_account_user'):
                        pass

                def action_post(self, soft=True):
                    return super().action_post(soft=soft)
            """,
        )
        _write(
            self.custom / "my_custom" / "views" / "move_custom.xml",
            """
            <odoo>
              <record id="view_move_form_custom" model="ir.ui.view">
                <field name="name">account.move.form.custom</field>
                <field name="model">account.move</field>
                <field name="inherit_id" ref="account.view_move_form"/>
                <field name="arch" type="xml">
                  <xpath expr="//field[@name='name']" position="before">
                    <field name="custom_ref"/>
                  </xpath>
                </field>
              </record>
            </odoo>
            """,
        )

        self.repos = [
            ("core", self.core, None),
            ("custom", self.custom, None),
        ]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = odoo_graph.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_mro_and_super_detection(self) -> None:
        odoo_graph.build_index(self.db, self.repos, rebuild=True)
        conn = odoo_graph._connect(self.db)
        try:
            mro = odoo_graph.query_mro(conn, "account.move")
            self.assertEqual([i["module"] for i in mro["items"]], ["account", "my_custom"])
            self.assertEqual([i["kind"] for i in mro["items"]], ["define", "extend"])

            meth = odoo_graph.query_mro(conn, "account.move", "action_post")
            self.assertEqual([i["module"] for i in meth["items"]], ["account", "my_custom"])
            self.assertFalse(meth["items"][0]["calls_super"])
            self.assertTrue(meth["items"][1]["calls_super"])
        finally:
            conn.close()

    def test_field_definitions_and_decorators(self) -> None:
        odoo_graph.build_index(self.db, self.repos, rebuild=True)
        conn = odoo_graph._connect(self.db)
        try:
            res = odoo_graph.query_field(conn, "account.move", "amount_total")
            self.assertEqual([d["module"] for d in res["definitions"]], ["account", "my_custom"])
            self.assertEqual(res["definitions"][0]["compute"], "_compute_amount")
            self.assertEqual(res["definitions"][1]["company_dependent"], "False")
            methods = {r["method_name"] for r in res["reactions"]}
            self.assertEqual(methods, {"_compute_amount", "_check_amount_custom"})
        finally:
            conn.close()

    def test_view_tree_model_and_suffix_lookup(self) -> None:
        odoo_graph.build_index(self.db, self.repos, rebuild=True)
        conn = odoo_graph._connect(self.db)
        try:
            for query in ("account.view_move_form", "account.move", "view_move_form"):
                res = odoo_graph.query_view(conn, query)
                self.assertEqual(len(res["trees"]), 1)
                root = res["trees"][0]
                self.assertEqual(root["xml_id"], "account.view_move_form")
                child_ids = [c["xml_id"] for c in root["children"]]
                self.assertEqual(child_ids, ["account.view_move_form_local_ext", "my_custom.view_move_form_custom"])
            self.assertEqual(root["children"][0]["xpaths"][0]["position"], "after")
            self.assertEqual(root["children"][1]["xpaths"][0]["expr"], "//field[@name='name']")
            self.assertGreater(root["children"][1]["xpaths"][0]["line"], 0)
        finally:
            conn.close()

    def test_security_acls_rules_and_constraints(self) -> None:
        odoo_graph.build_index(self.db, self.repos, rebuild=True)
        conn = odoo_graph._connect(self.db)
        try:
            sec = odoo_graph.query_security(conn, "account.move")
            self.assertEqual(len(sec["acls"]), 1)
            self.assertEqual(sec["acls"][0]["perms"], "rwc")
            self.assertEqual(len(sec["record_rules"]), 2)
            by_id = {r["xml_id"]: r for r in sec["record_rules"]}
            self.assertTrue(by_id["account.account_move_comp_rule"]["is_global"])
            self.assertFalse(by_id["account.account_move_user_rule"]["is_global"])
            self.assertEqual(by_id["account.account_move_user_rule"]["perms"], "rwc")
            self.assertEqual(len(sec["field_groups"]), 1)
            self.assertEqual(sec["field_groups"][0]["field"], "partner_id")
            kinds = {c["kind"] for c in sec["constraints"]}
            self.assertEqual(kinds, {"constraint", "sql_constraint_legacy"})
        finally:
            conn.close()

    def test_incremental_edit_delete_and_auto_refresh(self) -> None:
        s1 = odoo_graph.build_index(self.db, self.repos, rebuild=True)
        self.assertGreater(s1["parsed_files"], 0)
        self.assertEqual(s1["skipped_files"], 0)

        s2 = odoo_graph.build_index(self.db, self.repos, rebuild=False)
        self.assertEqual(s2["parsed_files"], 0)
        self.assertEqual(s2["skipped_files"], s1["parsed_files"])

        # Edit an existing Python file and verify auto-refresh picks it up on query without manual build.
        custom_py = self.custom / "my_custom" / "models" / "move_custom.py"
        custom_py.write_text(
            custom_py.read_text(encoding="utf-8") + "\n    def action_brand_new(self):\n        return True\n",
            encoding="utf-8",
        )
        rc_no_ref, out_no_ref, _ = self._run_cli(["mro", "account.move", "action_brand_new", "--db", str(self.db), "--no-refresh"])
        self.assertEqual(rc_no_ref, 0)
        self.assertIn("no matches", out_no_ref)

        rc_ref, out_ref, _ = self._run_cli(["mro", "account.move", "action_brand_new", "--db", str(self.db)])
        self.assertEqual(rc_ref, 0)
        self.assertIn("def action_brand_new(self)", out_ref)

        # Delete a view file and verify cleanup.
        (self.custom / "my_custom" / "views" / "move_custom.xml").unlink()
        s3 = odoo_graph.build_index(self.db, self.repos, rebuild=False)
        self.assertEqual(s3["removed_files"], 1)
        conn = odoo_graph._connect(self.db)
        try:
            res = odoo_graph.query_view(conn, "account.view_move_form")
            child_ids = [c["xml_id"] for c in res["trees"][0]["children"]]
            self.assertEqual(child_ids, ["account.view_move_form_local_ext"])
        finally:
            conn.close()

    def test_impact_context_search_escaping_and_refs(self) -> None:
        odoo_graph.build_index(self.db, self.repos, rebuild=True)
        conn = odoo_graph._connect(self.db)
        try:
            imp_model = odoo_graph.query_impact(conn, "res.partner")
            self.assertEqual(len(imp_model["incoming_relations"]), 1)
            self.assertEqual(imp_model["incoming_relations"][0]["source_model"], "account.move")
            self.assertEqual(imp_model["incoming_relations"][0]["field"], "partner_id")

            imp_field = odoo_graph.query_impact(conn, "account.move", "name")
            self.assertEqual(len(imp_field["views"]), 2)

            imp_method = odoo_graph.query_impact(conn, "account.move", "action_post")
            self.assertEqual([i["module"] for i in imp_method["mro"]], ["account", "my_custom"])

            ctx = odoo_graph.query_context(conn, "account.move", custom_only=True)
            self.assertEqual([i["module"] for i in ctx["mro"]], ["my_custom"])
            self.assertEqual(len(ctx["custom_views"]), 1)

            # Underscore in custom_ref must NOT match customXref.
            srch = odoo_graph.query_search(conn, "custom_ref", kind="field")
            self.assertEqual([h["field"] for h in srch["hits"]["fields"]], ["custom_ref"])
            self.assertNotIn("models", srch["hits"])

            # Refs across Python, XML, eval ref(), field groups, and ACL CSV.
            grp_refs = odoo_graph.query_refs(conn, "account.group_account_user")
            kinds = {it["kind"] for it in grp_refs["items"]}
            self.assertEqual(kinds, {"field_group", "xml_eval_ref", "xml_group", "py_group", "acl_group"})

            view_refs = odoo_graph.query_refs(conn, "view_move_form")
            self.assertTrue(any(it["kind"] == "py_ref" for it in view_refs["items"]))
            self.assertTrue(any(it["kind"] == "xml_ref" for it in view_refs["items"]))
        finally:
            conn.close()

    def test_cli_subcommands_text_json_limits_and_errors(self) -> None:
        odoo_graph.build_index(self.db, self.repos, rebuild=True)

        # Global --db works after subcommand.
        for argv in (
            ["stats", "--db", str(self.db)],
            ["stats", "--db", str(self.db), "--json"],
            ["mro", "account.move", "--db", str(self.db)],
            ["mro", "account.move", "action_post", "--db", str(self.db), "--json"],
            ["field", "account.move.amount_total", "--db", str(self.db)],
            ["field", "account.move", "amount_total", "--db", str(self.db), "--json"],
            ["view", "account.view_move_form", "--db", str(self.db)],
            ["security", "account.move", "--db", str(self.db)],
            ["impact", "account.move", "--db", str(self.db)],
            ["impact", "account.move.action_post", "--db", str(self.db), "--json"],
            ["context", "account.move", "--custom-only", "--db", str(self.db)],
            ["search", "custom_ref", "--db", str(self.db)],
            ["refs", "account.group_account_user", "--db", str(self.db), "--limit", "2"],
        ):
            rc, out, err = self._run_cli(argv)
            self.assertEqual(rc, 0, msg=f"argv={argv} stderr={err}")
            if "--json" in argv:
                json.loads(out)
            if "--limit" in argv:
                self.assertIn("... +", out)

        rc_missing_db, _, err_db = self._run_cli(["stats", "--db", str(self.tmp / "nope.sqlite")])
        self.assertEqual(rc_missing_db, 2)
        self.assertIn("Index not found", err_db)

        rc_bad_field, _, err_f = self._run_cli(["field", "not_qualified", "--db", str(self.db)])
        self.assertEqual(rc_bad_field, 2)
        self.assertIn("Usage: field", err_f)

        rc_bad_cfg, _, err_cfg = self._run_cli(["--config", str(self.tmp / "missing.json"), "stats"])
        self.assertEqual(rc_bad_cfg, 2)
        self.assertIn("Config not found", err_cfg)

    def test_config_resolution_and_path_traversal_guards(self) -> None:
        cfg_file = self.tmp / ".odoo-graph.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "db": "idx.sqlite",
                    "repos": [
                        {"name": "core", "path": str(self.core), "modules": ["account"]},
                        {"name": "custom", "path": str(self.custom)},
                    ],
                }
            ),
            encoding="utf-8",
        )
        rc, _, _ = self._run_cli(["--config", str(cfg_file), "build", "--rebuild"])
        self.assertEqual(rc, 0)

        # Reject escaping db path in config.
        evil_cfg = self.tmp / "evil.json"
        evil_cfg.write_text(json.dumps({"db": "../escape.sqlite", "repos": []}), encoding="utf-8")
        rc_evil, _, err_evil = self._run_cli(["--config", str(evil_cfg), "build"])
        self.assertEqual(rc_evil, 2)
        self.assertIn("escapes config directory", err_evil)

        # Refuse --rebuild unlink on a non-SQLite file.
        non_sqlite = self.tmp / "important.txt"
        non_sqlite.write_text("do not delete", encoding="utf-8")
        rc_non, _, err_non = self._run_cli(["--db", str(non_sqlite), "build", "--rebuild", "--repo", f"custom={self.custom}"])
        self.assertEqual(rc_non, 2)
        self.assertIn("Refusing to remove non-SQLite file", err_non)
        self.assertTrue(non_sqlite.exists())

        # Manifest data traversal outside module root is skipped.
        _write(self.custom / "outside.xml", "<odoo><record id='bad' model='ir.ui.view'><field name='model'>x</field></record></odoo>")
        _write(
            self.custom / "my_custom" / "__manifest__.py",
            "{'name': 'Custom', 'depends': ['account'], 'data': ['../outside.xml', 'views/move_custom.xml']}",
        )
        odoo_graph.build_index(self.db, self.repos, rebuild=True)
        conn = odoo_graph._connect(self.db)
        try:
            hit = conn.execute("SELECT 1 FROM views WHERE xml_id LIKE '%bad%'").fetchone()
            self.assertIsNone(hit)
        finally:
            conn.close()

    def test_diff_blast_radius_in_git_repo(self) -> None:
        subprocess.run(["git", "-C", str(self.custom), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.custom), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.custom), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(self.custom), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.custom), "commit", "-q", "-m", "init"], check=True)

        odoo_graph.build_index(self.db, self.repos, rebuild=True)

        # Modify move_custom.py and verify `diff` reports blast radius against account core.
        custom_py = self.custom / "my_custom" / "models" / "move_custom.py"
        custom_py.write_text(custom_py.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")

        rc, out, err = self._run_cli(["diff", "--db", str(self.db), "--repo-dir", str(self.custom), "--json"])
        self.assertEqual(rc, 0, msg=err)
        data = json.loads(out)
        self.assertEqual(len(data["changed_files"]), 1)
        self.assertEqual([m["model"] for m in data["touched_models"]], ["account.move"])
        self.assertIn("account", data["touched_models"][0]["other_modules"])
        self.assertTrue(any(m["method"] == "action_post" for m in data["touched_methods"]))
        self.assertTrue(any(f["field"] == "amount_total" for f in data["touched_fields"]))

    def test_custom_only_related_fields_and_parent_db_discovery(self) -> None:
        # Add a related= field on account.move.line -> move_id.amount_total, plus a non-matching partner_id.amount_total.
        _write(
            self.custom / "my_custom" / "models" / "move_line_ext.py",
            """
            from odoo import fields, models

            class AccountMoveLine(models.Model):
                _inherit = 'account.move.line'
                move_amount_total = fields.Monetary(related='move_id.amount_total', store=True)

            class UnrelatedModel(models.Model):
                _name = 'x.unrelated'
                partner_id = fields.Many2one('res.partner')
                partner_amount_total = fields.Float(related='partner_id.amount_total')
            """,
        )
        # Add a core child view override to verify view --custom-only hides it.
        _write(
            self.core / "account" / "views" / "move_core_ext.xml",
            """
            <odoo>
              <record id="view_move_form_core_ext" model="ir.ui.view">
                <field name="name">account.move.form.core.ext</field>
                <field name="model">account.move</field>
                <field name="inherit_id" ref="account.view_move_form"/>
                <field name="arch" type="xml"><xpath expr="//field[@name='name']" position="after"/></field>
              </record>
            </odoo>
            """,
        )
        odoo_graph.build_index(self.db, self.repos, rebuild=True)

        # Cross-model related= match (and skip wrong comodel).
        rc_imp, out_imp, _ = self._run_cli(["impact", "account.move.amount_total", "--db", str(self.db)])
        self.assertEqual(rc_imp, 0)
        self.assertIn("account.move.line.move_amount_total", out_imp)
        self.assertNotIn("x.unrelated.partner_amount_total", out_imp)
        self.assertNotIn("Security:", out_imp)

        # mro --custom-only skips core.
        rc_mro, out_mro, _ = self._run_cli(["mro", "account.move", "action_post", "--custom-only", "--db", str(self.db), "--json"])
        self.assertEqual(rc_mro, 0)
        mro_data = json.loads(out_mro)
        self.assertEqual([i["module"] for i in mro_data["items"]], ["my_custom"])

        # view --custom-only keeps root stub + custom child, hides core override.
        rc_v, out_v, _ = self._run_cli(["view", "account.view_move_form", "--custom-only", "--db", str(self.db)])
        self.assertEqual(rc_v, 0)
        self.assertIn("my_custom.view_move_form_custom", out_v)
        self.assertNotIn("view_move_form_core_ext", out_v)
        self.assertIn("filtered view override(s) hidden", out_v)

        # Parent-directory .odoo-graph.sqlite discovery from nested child dir.
        default_db = self.tmp / ".odoo-graph.sqlite"
        odoo_graph.build_index(default_db, self.repos, rebuild=True)
        nested = self.tmp / "nested" / "sub"
        nested.mkdir(parents=True)
        orig_cwd = Path.cwd()
        try:
            os.chdir(nested)
            rc_p, out_p, err_p = self._run_cli(["stats", "--no-refresh"])
            self.assertEqual(rc_p, 0, msg=err_p)
            self.assertIn("Modules:", out_p)
        finally:
            os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main(verbosity=2)
