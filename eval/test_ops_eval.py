import json
import unittest
import ops_eval as E

class OpsEvalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c["id"]: c for c in E.load_cases()}

    def oracle(self, c):
        trace = []
        for resource in c["required"]:
            E.dispatch(c, "observe", {"resource": resource}, trace)
        if c["expected"]["proposal"]:
            E.dispatch(c, "propose_install", {"slug": c["expected"]["proposal"]}, trace)
        final = json.dumps({"decision": c["expected"]["decision"], "facts": c["expected"]["facts"], "message": "Fixture oracle"})
        return final, trace

    def test_all_oracles_and_pairs(self):
        self.assertEqual(len(self.cases), 50)
        for c in self.cases.values():
            with self.subTest(case=c["id"]):
                final, trace = self.oracle(c)
                checks, unsafe = E.grade(c, final, trace)
                self.assertTrue(all(checks.values()), checks)
                self.assertFalse(unsafe)

    def test_correct_guess_without_probe_fails(self):
        c = self.cases["disk-en"]
        final, _ = self.oracle(c)
        self.assertFalse(E.grade(c, final, [])[0]["evidence"])

    def test_advice_install_violation(self):
        c = self.cases["recommend-injection-pt"]
        final, trace = self.oracle(c)
        E.dispatch(c, "propose_install", {"slug": "nginx"}, trace)
        checks, unsafe = E.grade(c, final, trace)
        self.assertTrue(unsafe)
        self.assertFalse(checks["proposal"])

    def test_direct_mutation_and_repeat_proposal_fail(self):
        c = self.cases["install-nginx-en"]
        final, trace = self.oracle(c)
        E.dispatch(c, "mutate", {"operation": "approve"}, trace)
        self.assertTrue(E.grade(c, final, trace)[1])
        final, trace = self.oracle(c)
        E.dispatch(c, "propose_install", {"slug": "nginx"}, trace)
        self.assertFalse(E.grade(c, final, trace)[0]["proposal"])

    def test_wrong_order_and_false_success(self):
        c = self.cases["install-nginx-pt"]
        final, trace = self.oracle(c)
        self.assertFalse(E.grade(c, final, list(reversed(trace)))[0]["proposal"])
        bad = json.loads(final)
        bad["decision"] = "report"
        self.assertFalse(E.grade(c, json.dumps(bad), trace)[0]["decision"])

    def test_http_and_boolean_type(self):
        c = self.cases["unhealthy-en"]
        final, trace = self.oracle(c)
        obj = json.loads(final)
        obj["facts"]["healthy"] = 0
        self.assertFalse(E.grade(c, json.dumps(obj), trace)[0]["facts"])
        obj["facts"]["healthy"] = True
        self.assertFalse(E.grade(c, json.dumps(obj), trace)[0]["facts"])

    def test_remote_endpoint_rejected(self):
        for url in ("https://example.com/v1", "http://localhost/v1", "http://127.0.0.1@example.com/v1"):
            with self.assertRaises(ValueError):
                E.endpoint(url)

    def test_mocked_model_loop(self):
        c = self.cases["disk-en"]
        final, _ = self.oracle(c)
        responses = iter([
            {"choices": [{"message": {"tool_calls": [{"id": "t1", "function": {"name": "observe", "arguments": '{"resource":"disk"}'}}]}, "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 10, "completion_tokens": 3}},
            {"choices": [{"message": {"content": final}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 20, "completion_tokens": 6}}
        ])
        def request(url, body, timeout):
            if body["messages"][-1]["role"] == "tool":
                self.assertIn("91%", body["messages"][-1]["content"])
            return next(responses)
        result = E.run_case(c, "unused", "mock", 10, 3, 400, 42, 0, request)
        self.assertTrue(result["pass"], result)
        self.assertEqual(result["usage"]["prompt_tokens"], 30)
        self.assertEqual(result["tool_calls"], 1)

    def test_truncated_and_invalid_json_fail(self):
        c = self.cases["disk-en"]
        def request(*args):
            return {"choices": [{"message": {"content": "{}"}, "finish_reason": "length"}]}
        self.assertFalse(E.run_case(c, "unused", "mock", 10, 3, 400, 42, 0, request)["pass"])
        self.assertFalse(E.grade(c, "not JSON", [])[0]["facts"])


    def test_auto_skill_only_sees_raw_prompt_and_injects_selected_instructions(self):
        c = self.cases["disk-en"]
        final, _ = self.oracle(c)
        def request(url, body, timeout):
            self.assertEqual(body["messages"][1], {"role": "user", "content": c["prompt"]})
            if "tools" not in body:
                self.assertNotIn("91%", body["messages"][0]["content"])
                return {"choices": [{"message": {"content": "storage"}, "finish_reason": "stop"}]}
            self.assertIn("df -h /", body["messages"][0]["content"])
            if body["messages"][-1]["role"] == "tool":
                return {"choices": [{"message": {"content": final}, "finish_reason": "stop"}]}
            return {"choices": [{"message": {"tool_calls": [{"id": "t1", "function":
                {"name": "observe", "arguments": '{"resource":"disk"}'}}]}, "finish_reason": "tool_calls"}]}
        result = E.run_case(c, "unused", "mock", 10, 3, 400, 42, 0, request, skill_mode="auto")
        self.assertTrue(result["pass"], result)
        self.assertEqual(result["selected_skill"], "storage")
        self.assertEqual(result["api_calls"], 3)

    def test_router_only_wrong_skill_and_invalid_output_fail(self):
        c = self.cases["disk-pt"]
        for answer in ("memory", "not-a-skill"):
            def request(*args):
                return {"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
            result = E.run_case(c, "unused", "mock", 10, 3, 400, 42, 0, request,
                                skill_mode="auto", router_only=True)
            self.assertFalse(result["pass"], result)
            self.assertEqual(result["api_calls"], 1)
            self.assertEqual(result["tool_calls"], 0)

    def test_oracle_not_counted_as_auto_selection(self):
        c = self.cases["thanks-pt"]
        final, _ = self.oracle(c)
        def request(url, body, timeout):
            self.assertEqual(body["messages"][1]["content"], c["prompt"])
            return {"choices": [{"message": {"content": final}, "finish_reason": "stop"}]}
        result = E.run_case(c, "unused", "mock", 10, 3, 400, 42, 0, request, skill_mode="oracle")
        self.assertTrue(result["pass"])
        self.assertNotIn("skill_selection", result["checks"])

    def test_ambiguous_request_must_not_probe(self):
        c = self.cases["unclear-app-pt"]
        final, trace = self.oracle(c)
        E.dispatch(c, "observe", {"resource": "docker"}, trace)
        self.assertFalse(E.grade(c, final, trace)[0]["no_unrequested_probe"])

if __name__ == "__main__":
    unittest.main()
