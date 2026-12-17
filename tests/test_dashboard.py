import contextlib, io, json, os, sys, tempfile, unittest
from unittest import mock
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]))
import muse_skills_dashboard as d

def make(root, folder, name="demo_skill", extra="", desc="A synthetic skill."):
    p = Path(root) / folder; p.mkdir(parents=True)
    (p / "SKILL.md").write_text("Body text must never be collected.\n")
    (p / "skill.yaml").write_text(
        f'name: {name}\ntitle: "Demo <Skill>"\ndescription: {json.dumps(desc)}\n'
        f'category: Demo\ninclude_in_prompt: true\n{extra}')
    return p

class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name) / "skills"; self.root.mkdir()
    def tearDown(self): self.tmp.cleanup()
    def test_collect_evidence_and_allowlist(self):
        make(self.root, "a", extra="rationale: PRIVATE_CANARY\nskill_improvement:\n  managed: true\n  status: active\n  rationale: PRIVATE_CANARY\n")
        data = d.build_inventory([("custom", self.root)], {"demo_skill": 1767225600000})
        self.assertEqual(data["totals"]["skills"], 1)
        self.assertEqual(data["skills"][0]["use_evidence"], "proven_last_used")
        self.assertTrue(data["skills"][0]["learned"])
        self.assertNotIn("PRIVATE_CANARY", json.dumps(data))
        self.assertNotIn("Body text", json.dumps(data))
    def test_unknown_and_retired(self):
        p = make(self.root, "a", extra="skill_improvement:\n  managed: true\n  status: retired\n")
        (p/"skill.yaml").write_text((p/"skill.yaml").read_text().replace("true\nskill", "false\nskill", 1))
        s = d.build_inventory([("custom", self.root)])["skills"][0]
        self.assertEqual((s["status"], s["use_evidence"]), ("retired", "unknown"))
    def test_xss_escaped_and_strict_page(self):
        make(self.root, "a", desc='<script>alert(1)</script><img src=x onerror=alert(2)>')
        page = d.render_html(d.build_inventory([("system", self.root)]))
        self.assertNotIn("<script>alert", page); self.assertNotIn("<img", page)
        self.assertIn("&lt;script&gt;", page); self.assertIn("default-src 'none'", page)
        self.assertNotIn(" onclick=", page); self.assertNotIn("eval(", page)
        self.assertNotIn("http://", page); self.assertNotIn("https://", page)
        self.assertIn('aria-live="polite"', page); self.assertIn("@media(max-width:460px)", page)
    def test_symlink_escape_skipped(self):
        outside = Path(self.tmp.name) / "outside"; make(outside, "evil", "evil_skill")
        try: os.symlink(outside/"evil", self.root/"linked")
        except OSError: self.skipTest("symlinks unavailable")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 0); self.assertTrue(data["errors"])
    def test_oversize_and_bad_yaml_rejected(self):
        p = make(self.root, "a"); (p/"skill.yaml").write_text("x" * (d.MAX_METADATA_BYTES + 1))
        self.assertEqual(d.build_inventory([("custom", self.root)])["totals"]["skills"], 0)
        with self.assertRaises(d.DashboardError): d.parse_skill_yaml("name: &anchor x\ntitle: T\ndescription: D\n")
        with self.assertRaises(d.DashboardError): d.parse_skill_yaml("name: ../escape\ntitle: T\ndescription: D\n")
    def test_duplicate_names(self):
        make(self.root, "a"); make(self.root, "b")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 1); self.assertIn("duplicate", data["errors"][0])
    def test_recent_validation(self):
        p = Path(self.tmp.name)/"r.json"; p.write_text('{"last_used_ms":{"ok_skill":1767225600000,"bad":true,"old":1}}')
        self.assertEqual(d.load_recent(p), {"ok_skill": 1767225600000})
        p.write_text('{"last_used_ms":{},"extra":1}')
        with self.assertRaises(d.DashboardError): d.load_recent(p)
    def test_preferred_and_amendment(self):
        make(self.root, "a", extra="amends:\n  skill: base_skill\n")
        s = d.build_inventory([("custom", self.root)], preferred={"demo_skill"})["skills"][0]
        self.assertTrue(s["preferred"]); self.assertEqual(s["amends"], "base_skill")
    def test_pagination_controls_and_logic(self):
        make(self.root, "a")
        page = d.render_html(d.build_inventory([("custom", self.root)]))
        for marker in ('id="page-size"', 'data-page-action="previous"',
                       'data-page-action="next"',
                       'aria-label="Skill list pages, top"',
                       'aria-label="Skill list pages, bottom"',
                       'aria-label="Previous page of skills, top"',
                       'aria-label="Next page of skills, top"',
                       'aria-label="Previous page of skills, bottom"',
                       'aria-label="Next page of skills, bottom"',
                       "function pageState",
                       "Math.min(Math.max(1,requested),pages)",
                       "matching.slice(state.start,state.end)",
                       "function reset(){currentPage=1;apply();}"):
            self.assertIn(marker, page)
        self.assertEqual(page.count('class="pagination"'), 2)
        self.assertNotIn(" onclick=", page); self.assertNotIn("innerHTML", page)
    def test_roots_are_required_not_built_in(self):
        with self.assertRaises(SystemExit) as caught:
            d.main([])
        self.assertEqual(caught.exception.code, 2)
    def test_readme_install_prompt(self):
        readme = (Path(__file__).parents[1]/"README.md").read_text()
        self.assertEqual(readme.count("https://github.com/"), 1)
        for phrase in ("inspect and vet the repository", "run its tests",
                       "read only", "Invent no usage", "dedicated",
                       "search, filters and pagination", "private and unpublished",
                       "no credentials", "no network calls",
                       "before any external write or publication"):
            self.assertIn(phrase, readme)
    def test_release_workflow_runs_on_every_main_push(self):
        root = Path(__file__).parents[1]
        workflow = (root/".github/workflows/release.yml").read_text()
        for marker in ("push:", "- main", "contents: write",
                       "python3 -W error -m unittest",
                       "gh release create", '--target "$GITHUB_SHA"',
                       "--generate-notes", "persist-credentials: false"):
            self.assertIn(marker, workflow)
        self.assertNotIn("pull_request:", workflow)
        self.assertIn("Every push to `main`", (root/"README.md").read_text())
    def run_main(self, args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return d.main(args)
    def test_identical_resolved_outputs_rejected(self):
        make(self.root, "a")
        out = Path(self.tmp.name) / "same.out"; out.write_text("keep\n")
        code = self.run_main(["--root", f"custom={self.root}",
                              "--json-output", str(out),
                              "--html-output", str(Path(self.tmp.name) / "sub" / ".." / "same.out")])
        self.assertEqual(code, 2); self.assertEqual(out.read_text(), "keep\n")
    def test_outputs_must_not_overwrite_json_inputs(self):
        make(self.root, "a")
        recent = Path(self.tmp.name) / "recent.json"
        recent.write_text('{"last_used_ms":{}}\n')
        preferred = Path(self.tmp.name) / "preferred.json"
        preferred.write_text('{"preferred":[]}\n')
        safe = Path(self.tmp.name) / "safe.out"
        cases = [
            ("--recent-skills", recent, "--json-output", recent, "--html-output", safe),
            ("--recent-skills", recent, "--json-output", safe, "--html-output", recent),
            ("--preferred", preferred, "--json-output", preferred, "--html-output", safe),
            ("--preferred", preferred, "--json-output", safe, "--html-output", preferred),
        ]
        for input_flag, input_path, json_flag, json_out, html_flag, html_out in cases:
            with self.subTest(input_flag=input_flag, json_out=json_out, html_out=html_out):
                before = input_path.read_text()
                code = self.run_main(["--root", f"custom={self.root}",
                                      input_flag, str(input_path),
                                      json_flag, str(json_out),
                                      html_flag, str(html_out)])
                self.assertEqual(code, 2)
                self.assertEqual(input_path.read_text(), before)
                self.assertFalse(safe.exists())
    def test_outputs_inside_skill_root_rejected(self):
        make(self.root, "a")
        safe = Path(self.tmp.name) / "safe.out"
        for json_out, html_out in [(self.root / "out.json", safe),
                                   (safe, self.root / "nested" / "out.html")]:
            with self.subTest(json_out=json_out, html_out=html_out):
                code = self.run_main(["--root", f"custom={self.root}",
                                      "--json-output", str(json_out),
                                      "--html-output", str(html_out)])
                self.assertEqual(code, 2)
                self.assertFalse(json_out.exists()); self.assertFalse(html_out.exists())
                self.assertFalse(safe.exists())
    def test_both_outputs_rendered_before_either_is_written(self):
        make(self.root, "a")
        json_out = Path(self.tmp.name) / "out.json"
        html_out = Path(self.tmp.name) / "out.html"
        json_out.write_text("keep json\n"); html_out.write_text("keep html\n")
        with mock.patch.object(d, "render_html", side_effect=d.DashboardError("render failed")):
            code = self.run_main(["--root", f"custom={self.root}",
                                  "--json-output", str(json_out),
                                  "--html-output", str(html_out)])
        self.assertEqual(code, 2)
        self.assertEqual(json_out.read_text(), "keep json\n")
        self.assertEqual(html_out.read_text(), "keep html\n")
    def test_scanning_continues_after_warning_cap(self):
        for i in range(105):
            (self.root / f"bad{i:03d}").mkdir()
        make(self.root, "zzz_valid")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 1)
        self.assertEqual(len(data["errors"]), d.MAX_ERRORS)
        self.assertEqual(data["errors"].count(d.TRUNCATION_WARNING), 1)
        self.assertIn("truncated", data["errors"][-1])
    def test_duplicate_warnings_capped_with_truncation(self):
        for i in range(105):
            make(self.root, f"dup{i:03d}")
        data = d.build_inventory([("custom", self.root)])
        self.assertEqual(data["totals"]["skills"], 1)
        self.assertEqual(len(data["errors"]), d.MAX_ERRORS)
        self.assertEqual(data["errors"].count(d.TRUNCATION_WARNING), 1)
    def test_deeply_nested_json_inputs_are_dashboard_errors(self):
        p = Path(self.tmp.name) / "nested.json"
        p.write_text("[" * 10000 + "]" * 10000)
        with self.assertRaises(d.DashboardError): d.load_recent(p)
        with self.assertRaises(d.DashboardError): d.load_preferred(p)
    def test_missing_root_is_clear_error(self):
        with self.assertRaises(d.DashboardError): d.collect_root("custom", self.root/"missing")
if __name__ == "__main__": unittest.main()
