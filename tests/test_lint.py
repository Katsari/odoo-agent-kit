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


if __name__ == "__main__":
    unittest.main(verbosity=2)
