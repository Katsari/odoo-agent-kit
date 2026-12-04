"""Offline unit tests for odoo_agent_kit.lint."""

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

from odoo_agent_kit import lint


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


class TestOdooLint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_python_breaking_changes(self) -> None:
        py = _write(
            self.tmp / "bad_model.py",
            """
            from odoo import api, fields, http, models, _
            from odoo.tools import column_exists

            class BadModel(models.Model):
                _inherit = 'account.payment'
                _sql_constraints = [('uniq', 'UNIQUE(name)', 'dup')]

                kind = fields.Selection([('a', _('A'))])

                def name_get(self):
                    self.env['stock.valuation.layer'].search([])
                    self._cr.execute(f"SELECT {1}")
                    msg = _(f"bad {1}")
                    return self.state == 'posted'

                @api.returns('self')
                def foo(self):
                    self.check_access_rights('read')
                    return [(0, 0, {'name': 'x'})]

                @http.route('/test', type='json')
                def endpoint(self):
                    return {}
            """,
        )
        findings = lint.lint_python_file(py, strict_x2many=True)
        rules = {f.rule for f in findings}
        for expected in (
            "O19-TOOLS-SQL",
            "O19-SQL-CONSTRAINTS",
            "O19-SELECTION-I18N",
            "O19-NAME-GET",
            "O19-SVL-MODEL",
            "O19-ENV-SHORTCUT",
            "O19-SQL-FSTRING",
            "O19-I18N-FSTRING",
            "O19-PAY-POSTED",
            "O19-API-RETURNS",
            "O19-CHECK-ACCESS",
            "O19-X2MANY-TUPLE",
            "O19-ROUTE-JSON",
        ):
            self.assertIn(expected, rules)

        default_rules = {f.rule for f in lint.lint_python_file(py, strict_x2many=False)}
        self.assertNotIn("O19-X2MANY-TUPLE", default_rules)

    def test_payment_move_state_is_not_flagged(self) -> None:
        py = _write(
            self.tmp / "ok_payment.py",
            """
            from odoo import models

            class AccountPayment(models.Model):
                _inherit = 'account.payment'

                def check(self):
                    return self.move_id.state == 'posted'
            """,
        )
        findings = lint.lint_python_file(py)
        self.assertEqual([f.rule for f in findings], [])

    def test_parse_errors_banned_fields_and_warnings(self) -> None:
        bad_py = _write(self.tmp / "broken.py", "def broken(:\n")
        self.assertEqual([f.rule for f in lint.lint_python_file(bad_py)], ["O19-SYNTAX"])

        bad_xml = _write(self.tmp / "broken.xml", "<odoo><unclosed></odoo>")
        self.assertEqual([f.rule for f in lint.lint_xml_file(bad_xml)], ["O19-XML-PARSE"])

        warn_py = _write(
            self.tmp / "warnings.py",
            """
            from odoo import models

            class Misc(models.Model):
                _inherit = 'account.account'
                def check(self, user, grp):
                    a = self.deprecated
                    b = user.groups_id if 'res.users' else None
                    c = grp.category_id if 'res.groups' else None
                    return (a, b, c)
            """,
        )
        rules = {f.rule for f in lint.lint_python_file(warn_py)}
        self.assertEqual(rules, {"O19-ACC-DEPRECATED", "O19-USER-GROUPS", "O19-GRP-CAT"})

        bf_py = _write(self.tmp / "bf.py", "x = rec.uom_po_id\n")
        self.assertEqual([f.rule for f in lint.lint_python_file(bf_py)], ["O19-UOM-PO"])

        bf_xml = _write(
            self.tmp / "bf.xml",
            """
            <odoo>
              <record id="r1" model="ir.ui.view">
                <field name="arch" type="xml"><form><field name="uom_po_id"/></form></field>
              </record>
            </odoo>
            """,
        )
        self.assertEqual([f.rule for f in lint.lint_xml_file(bf_xml)], ["O19-UOM-PO"])

    def test_xml_rules_multiline_tree_comments_and_github_annotations(self) -> None:
        xml = _write(
            self.tmp / "bad_view.xml",
            """
            <odoo>
              <!-- Migrated from stock.valuation.layer and uom_po_id -->
              <record id="v1" model="ir.ui.view">
                <field name="model">res.users</field>
                <field name="arch" type="xml">
                  <tree
                    string="Users">
                    <field name="groups_id" attrs="{'invisible': [('id', '=', 1)]}"/>
                    <button name="x" states="draft"/>
                    <t t-esc="doc.name"/>
                    <t t-raw="doc.body"/>
                  </tree>
                </field>
              </record>
              <record id="v2" model="ir.ui.view">
                <field name="arch" type="xml"><tree/></field>
              </record>
            </odoo>
            """,
        )
        findings = lint.lint_xml_file(xml)
        rules = {f.rule for f in findings}
        self.assertEqual(
            rules,
            {"O19-XML-TREE", "O19-XML-ATTRS", "O19-XML-STATES", "O19-XML-TESC", "O19-XML-TRAW", "O19-XML-GROUPS-ID"},
        )
        tree_hits = [f for f in findings if f.rule == "O19-XML-TREE"]
        self.assertEqual(len(tree_hits), 2)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = lint.main(["--github-annotations", str(xml)])
        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("::error file=", out)
        self.assertIn("title=O19-XML-TREE", out)
        self.assertIn("::warning file=", out)

    def test_exclude_directory_and_ancestor_name(self) -> None:
        nested = self.tmp / "skip_me" / "project"
        _write(nested / "skip_me" / "a.py", "x = 'stock.valuation.layer'\n")
        _write(nested / "keep_me" / "b.py", "x = 1\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = lint.main(["--exclude", "skip_me", str(nested)])
        self.assertEqual(rc, 0)
        self.assertIn("Scanned 1 files:", buf.getvalue())

    def test_nonexistent_path_returns_2(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            rc = lint.main([str(self.tmp / "does_not_exist")])
        self.assertEqual(rc, 2)
        self.assertIn("Path not found", err.getvalue())

    def test_fail_on_warn_json_and_limit(self) -> None:
        warn_py = _write(
            self.tmp / "warn_only.py",
            """
            # account.account
            a = rec.deprecated + rec.deprecated
            b = rec.deprecated
            """,
        )
        out = io.StringIO()
        with redirect_stdout(out):
            rc_default = lint.main([str(warn_py)])
        self.assertEqual(rc_default, 0)

        out_fail = io.StringIO()
        with redirect_stdout(out_fail):
            rc_fail = lint.main(["--fail-on-warn", str(warn_py)])
        self.assertEqual(rc_fail, 1)

        out_json = io.StringIO()
        with redirect_stdout(out_json):
            rc_json = lint.main(["--json", str(warn_py)])
        self.assertEqual(rc_json, 0)
        payload = json.loads(out_json.getvalue())
        self.assertEqual(payload["files_scanned"], 1)
        self.assertEqual(payload["errors"], 0)
        # Same-line duplicate on line 2 is deduplicated; lines 2 and 3 remain.
        self.assertEqual(payload["warnings"], 2)
        self.assertEqual(len(payload["findings"]), 2)

        out_lim = io.StringIO()
        with redirect_stdout(out_lim):
            lint.main(["--limit", "1", str(warn_py)])
        self.assertIn("... and 1 more findings", out_lim.getvalue())

    def test_changed_flag_in_git_repo(self) -> None:
        repo = self.tmp / "git_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

        _write(repo / "legacy_bad.py", "x = 'stock.valuation.layer'\n")
        _write(repo / "clean.py", "x = 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

        _write(repo / "clean.py", "x = 2\n")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = lint.main(["--changed", str(repo)])
        self.assertEqual(rc, 0)
        self.assertIn("Scanned 1 files: 0 errors, 0 warnings.", buf.getvalue())

        _write(repo / "new_bad.py", "y = 'uom.category'\n")
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = lint.main(["--changed", str(repo)])
        self.assertEqual(rc2, 1)
        self.assertIn("O19-UOM-CAT", buf2.getvalue())

    def test_base_ref_merge_base_exclude_and_relative_annotations(self) -> None:
        repo = self.tmp / "pr_repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

        _write(repo / "mod_a" / "ok.py", "x = 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)

        # Feature branch adds a bad file, an excluded file, and a .github script.
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feat"], check=True)
        _write(repo / "mod_a" / "pr_bad.py", "y = 'uom.category'\n")
        _write(repo / "third_party" / "ignored.py", "y = 'stock.valuation.layer'\n")
        _write(repo / ".github" / "scripts" / "tool.py", "y = 'stock.valuation.layer'\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat"], check=True)

        # Advance main independently with an unrelated bad file (must not be blamed on feat).
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)
        _write(repo / "mod_b" / "main_only.py", "z = 'procurement.group'\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "main-only"], check=True)
        base_sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "feat"], check=True)

        old_cwd = Path.cwd()
        try:
            os.chdir(repo)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = lint.main(
                    ["--github-annotations", "--exclude", "third_party", "--base", base_sha, "--", "."]
                )
        finally:
            os.chdir(old_cwd)

        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("::error file=mod_a/pr_bad.py,line=1,title=O19-UOM-CAT::", out)
        self.assertNotIn("third_party", out)
        self.assertNotIn(".github", out)
        self.assertNotIn("main_only.py", out)
        self.assertIn("Scanned 1 files: 1 errors, 0 warnings.", out)

    def test_v02_python_rules_and_false_positive_guards(self) -> None:
        py = _write(
            self.tmp / "my_mod" / "models" / "account_move.py",
            """
            from typing import overload
            from odoo import api, fields, models

            class AccountMove(models.Model):
                _inherit = 'account.move'

                _empty_c = models.Constraint("")
                _valid_c = models.Constraint("UNIQUE(name)", "unique")

                foo = fields.Char()
                foo = fields.Char()

                plain_attr = 1
                plain_attr = 2

                @property
                def val(self):
                    return 1

                @val.setter
                def val(self, v):
                    pass

                @overload
                def overloaded(self, x: int) -> int: ...
                def overloaded(self, x):
                    return x

                if True:
                    def cond_method(self):
                        return 1
                else:
                    def cond_method(self):
                        return 2

                @api.depends(['foo'])
                def _compute_x(self):
                    return self.line_ids.filtered(lambda l: not l.display_type)

                def action_post(self):
                    return self.env.company

                def action_post(self):
                    self.env.cr.commit()
                    return super().action_post()

                @api.model
                def _default_company(self):
                    return self.env.company

                def default_get(self, fields_list):
                    _ = self.env.company
                    return super().default_get(fields_list)

            class PlainHelper:
                def write(self):
                    return True
            """,
        )
        findings = lint.lint_python_file(py)
        by_rule: dict[str, list[lint.Finding]] = {}
        for f in findings:
            by_rule.setdefault(f.rule, []).append(f)

        self.assertEqual(len(by_rule.get("O19-DUP-METHOD", [])), 1)
        self.assertIn("action_post", by_rule["O19-DUP-METHOD"][0].message)
        self.assertEqual(len(by_rule.get("O19-DUP-FIELD", [])), 1)
        self.assertIn("foo", by_rule["O19-DUP-FIELD"][0].message)
        self.assertEqual(len(by_rule.get("O19-EMPTY-CONSTRAINT", [])), 1)
        self.assertEqual(len(by_rule.get("O19-API-LIST-ARG", [])), 1)
        self.assertEqual(len(by_rule.get("O19-DISPLAY-TYPE-TRUTHY", [])), 1)
        self.assertEqual(len(by_rule.get("O19-MISSING-SUPER", [])), 1)
        self.assertIn("action_post", by_rule["O19-MISSING-SUPER"][0].message)
        self.assertEqual(len(by_rule.get("O19-CR-COMMIT", [])), 1)
        # Only action_post should trigger O19-ENV-COMPANY-RECORDSET, not @api.model or default_get.
        self.assertEqual(len(by_rule.get("O19-ENV-COMPANY-RECORDSET", [])), 1)

        # cr.commit() in migrations/ and tests/ must be skipped.
        mig = _write(self.tmp / "my_mod" / "migrations" / "19.0.1.0" / "post.py", "def migrate(cr, v):\n    cr.commit()\n")
        self.assertEqual([f.rule for f in lint.lint_python_file(mig)], [])
        tst = _write(self.tmp / "my_mod" / "tests" / "test_x.py", "def t(self):\n    self.env.cr.commit()\n")
        self.assertEqual([f.rule for f in lint.lint_python_file(tst)], [])

    def test_v02_xml_rule_user_company(self) -> None:
        bad_rule = _write(
            self.tmp / "sec.xml",
            """
            <odoo>
              <record id="rule_bad" model="ir.rule">
                <field name="model_id" ref="model_x_thing"/>
                <field name="domain_force">[('company_id', '=', user.company_id.id)]</field>
              </record>
            </odoo>
            """,
        )
        self.assertEqual([f.rule for f in lint.lint_xml_file(bad_rule)], ["O19-RULE-USER-COMPANY"])

        ok_rule = _write(
            self.tmp / "sec_ok.xml",
            """
            <odoo>
              <record id="rule_ok" model="ir.rule">
                <field name="model_id" ref="model_x_thing"/>
                <field name="domain_force">[('company_id', 'in', company_ids)]</field>
              </record>
            </odoo>
            """,
        )
        self.assertEqual([f.rule for f in lint.lint_xml_file(ok_rule)], [])

    def test_v02_module_sanity_checks_and_changed_scoping(self) -> None:
        mod = self.tmp / "repo" / "demo_mod"
        _write(
            mod / "__manifest__.py",
            """
            {
                'name': 'Demo',
                'data': [
                    'views/a.xml',
                    'views/b.xml',
                    'views/missing.xml',
                ],
                'demo': [
                    'demo/missing_demo.xml',
                ],
                'assets': {
                    'web.assets_backend': [
                        ('remove', 'demo_mod/static/src/old.js'),
                        'demo_mod/static/src/xml/**/*.xml',
                    ],
                },
            }
            """,
        )
        # Exists on disk but omitted from manifest data.
        _write(
            mod / "security" / "ir.model.access.csv",
            "id,name,model_id:id,group_id:id,perm_read,perm_write,perm_create,perm_unlink\n",
        )
        _write(
            mod / "views" / "a.xml",
            """
            <odoo>
              <record id="dup_view" model="ir.ui.view"><field name="name">A</field></record>
            </odoo>
            """,
        )
        _write(
            mod / "views" / "b.xml",
            """
            <odoo>
              <menuitem id="demo_mod.dup_view" name="Collision"/>
            </odoo>
            """,
        )
        # OWL template in static/src/xml/ must NOT trigger O19-DUP-XML-ID.
        _write(mod / "static" / "src" / "xml" / "owl.xml", "<templates><t t-name='x'/></templates>\n")
        _write(
            mod / "models" / "models.py",
            """
            from odoo import fields, models

            class BrandNew(models.Model):
                _name = 'demo.brand.new'
                company_id = fields.Many2one('res.company')

            class SqlView(models.Model):
                _name = 'demo.sql.view'
                _auto = False

            class ExtendedWithName(models.Model):
                _name = 'account.move'
                _inherit = ['account.move', 'mail.thread']

            class MyWiz(models.TransientModel):
                _name = 'demo.wiz'

            class MyMixin(models.AbstractModel):
                _name = 'demo.mixin'

            class Unregistered(models.Model):
                _name = 'demo.unreg'
                _register = False
            """,
        )

        findings = lint.lint_module(mod)
        by_rule: dict[str, list[lint.Finding]] = {}
        for f in findings:
            by_rule.setdefault(f.rule, []).append(f)

        self.assertEqual(len(by_rule.get("O19-MANIFEST-MISSING-FILE", [])), 2)
        self.assertEqual(len(by_rule.get("O19-ACL-NOT-IN-MANIFEST", [])), 1)
        self.assertEqual(len(by_rule.get("O19-DUP-XML-ID", [])), 1)
        # Only BrandNew and SqlView should trigger O19-MISSING-ACL (not ExtendedWithName/MyWiz/MyMixin/Unregistered).
        acl_msgs = sorted(f.message for f in by_rule.get("O19-MISSING-ACL", []))
        self.assertEqual(len(acl_msgs), 2)
        self.assertIn("demo.brand.new", acl_msgs[0])
        self.assertIn("demo.sql.view", acl_msgs[1])
        # Only BrandNew has company_id without an ir.rule.
        self.assertEqual(len(by_rule.get("O19-MISSING-COMPANY-RULE", [])), 1)

        # Changed-only scoping: editing an unrelated clean file must not blame untouched module issues.
        clean_py = _write(mod / "models" / "clean.py", "x = 1\n")
        scoped = lint.lint_module(mod, changed_set={clean_py.resolve()})
        self.assertEqual(scoped, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
