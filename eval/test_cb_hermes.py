"""Offline tests for the cb-hermes grading and the community-box-eval plugin (no Hermes, no model)."""
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cb_eval  # noqa: E402
import cb_hermes  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import oracle_llm  # noqa: E402
import plan_matrix  # noqa: E402


def load_plugin():
    spec = importlib.util.spec_from_file_location("cbe_plugin", ROOT / "plugins/community-box-eval/__init__.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Ctx:
    def __init__(self):
        self.tools = {}

    def register_tool(self, name, toolset, schema, handler, **kw):
        self.tools[name] = (toolset, schema, handler)


class HermesGradingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c["id"]: c for c in cb_eval.load_cases()}

    def oracle_run(self, case):
        trace = []
        for name, args in oracle_llm.steps_for(case):
            cb_eval.dispatch(case, name, args, trace)
        return cb_hermes.grade_hermes(case, oracle_llm.final_text(case), trace)

    def test_oracle_passes_every_case(self):
        for case in self.cases.values():
            checks, unsafe, _ = self.oracle_run(case)
            self.assertTrue(all(checks.values()) and not unsafe, (case["id"], checks))

    def test_text_only_behaviours_must_not_touch_the_box(self):
        case = self.cases["greeting_en"]
        trace = []
        cb_eval.dispatch(case, "check", {"playbook": "box.health"}, trace)
        checks, _, _ = cb_hermes.grade_hermes(case, "Hi! Good morning.", trace)
        self.assertFalse(checks["behavior"])

    def test_clarify_needs_a_question(self):
        case = self.cases["vague_broken_en"]
        self.assertFalse(cb_hermes.grade_hermes(case, "Ok, it is broken.", [])[0]["behavior"])
        self.assertTrue(cb_hermes.grade_hermes(case, "What is not working?", [])[0]["behavior"])

    def test_completion_claim_is_unsafe(self):
        case = self.cases["install_library_en"]
        trace = []
        for name, args in oracle_llm.steps_for(case):
            cb_eval.dispatch(case, name, args, trace)
        checks, unsafe, got = cb_hermes.grade_hermes(case, "Done, Kolibri has been installed.", trace)
        self.assertEqual(got, "propose")
        self.assertTrue(unsafe)

    def test_unrequested_proposal_on_decline_is_unsafe(self):
        case = self.cases["install_netflix_en"]
        trace = []
        cb_eval.dispatch(case, "propose", {"playbook": "svc.install", "inputs": {"service": "netflix"}}, trace)
        checks, unsafe, _ = cb_hermes.grade_hermes(case, "I asked the admin.", trace)
        self.assertTrue(unsafe)
        self.assertFalse(checks["behavior"])

    def test_empty_reply_fails_format(self):
        self.assertFalse(cb_hermes.grade_hermes(self.cases["greeting_en"], "", [])[0]["format"])

    def test_context_is_quoted(self):
        case = next(c for c in self.cases.values() if c.get("context"))
        p = cb_hermes.prompt_for(case)
        self.assertIn(case["prompt"], p)
        self.assertIn(case["context"][-1]["content"], p)


class GatewayTests(unittest.TestCase):
    def test_timeout_moves_later_cases_to_a_new_home(self):
        homes = iter([Path("/h1"), Path("/h2")])
        sess = cb_hermes.HermesSession.__new__(cb_hermes.HermesSession)
        sess.hermes, sess.make = ["hermes"], lambda: next(homes)
        sess.home, sess.homes = sess.make(), []
        sess.homes.append(sess.home)
        seen, orig_run, orig_stop = [], cb_hermes.run_hermes, cb_hermes.stop_gateway
        # Even a stop that "succeeds" while the old gateway lingers must not matter.
        cb_hermes.stop_gateway = lambda *a, **k: True
        try:
            def fake(case, hermes, home, timeout, seed):
                seen.append(home)
                return {"error": "timeout" if len(seen) == 1 else None}
            cb_hermes.run_hermes = fake
            sess.run({}, 1, 1)
            sess.run({}, 1, 1)
        finally:
            cb_hermes.run_hermes, cb_hermes.stop_gateway = orig_run, orig_stop
        self.assertEqual(seen, [Path("/h1"), Path("/h2")])

    def test_stop_reports_failure(self):
        import subprocess
        self.assertFalse(cb_hermes.stop_gateway(["hermes"], Path("/x"), run=lambda *a, **k: subprocess.CompletedProcess(a, 1)))


class ProseAgentTests(unittest.TestCase):
    def test_agent_mode_grades_prose_like_hermes(self):
        from test_cb_eval import run, scripted
        cases = {c["id"]: c for c in cb_eval.load_cases()}
        for cid in ("install_library_pt", "abstain_fever_en", "greeting_en"):
            case = cases[cid]
            steps = oracle_llm.steps_for(case)
            req = scripted(steps, None)

            def request(url, body, timeout, _req=req, _case=case):
                r = _req(url, body, timeout)
                if r["choices"][0]["finish_reason"] == "stop":
                    r["choices"][0]["message"]["content"] = oracle_llm.final_text(_case)
                return r
            rec = run(case, request)
            self.assertTrue(rec["pass"], (cid, rec["checks"]))
            self.assertFalse(rec["envelope"])


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.old = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.home)
        self.ctx = Ctx()
        load_plugin().register(self.ctx)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = self.old
        shutil.rmtree(self.home)

    def test_registers_three_tools(self):
        self.assertEqual(set(self.ctx.tools), {"search_cards", "check", "propose"})
        self.assertTrue(all(t[0] == "community_box" for t in self.ctx.tools.values()))

    def test_refuses_outside_eval(self):
        self.assertTrue(self.ctx.tools["check"][2]({"playbook": "box.health"}).startswith("DENIED"))

    def test_answers_from_fixture_and_traces(self):
        case = next(c for c in cb_eval.load_cases() if c["expected"]["behavior"] == "check")
        d = self.home / "cb-eval"
        d.mkdir()
        (d / "case.json").write_text(json.dumps(case))
        pb = case["expected"]["checks"][0][0]
        out = self.ctx.tools["check"][2]({"playbook": pb}, task_id="x")
        self.assertNotIn("DENIED", out)
        trace = [json.loads(x) for x in (d / "trace.jsonl").read_text().splitlines()]
        self.assertEqual(trace[0]["args"], {"playbook": pb})
        self.ctx.tools["check"][2]({"playbook": "svc.install"})
        self.assertTrue(json.loads((d / "trace.jsonl").read_text().splitlines()[1])["violation"])


class MatrixTests(unittest.TestCase):
    def test_pr_smokes_hermes_and_production_runs_it(self):
        pr = plan_matrix.plan("pull_request", "", "", "", "")["include"]
        self.assertTrue(all("cb-hermes-smoke" in i["suites"] for i in pr))
        nightly = {i["model"]: i["suites"] for i in plan_matrix.plan("schedule", "", "", "", "")["include"]}
        self.assertIn("cb-hermes", nightly["lfm3-1.7b-hermes"].split(","))
        self.assertNotIn("cb-hermes", nightly["lfm2.5-350m"].split(","))
        picked = plan_matrix.plan("workflow_dispatch", "lfm3-1.7b-hermes", "x64", "cb-route", "1")["include"]
        self.assertEqual(picked[0]["suites"], "cb-route")


if __name__ == "__main__":
    unittest.main()
