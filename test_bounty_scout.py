"""Offline tests for Bounty Scout. Run: python3 -m unittest -v"""
import json
import os
import sys
import types
import unittest

import bounty_scout as bs

FIXTURE_HTML = """<html><head><title>Test Challenge</title>
<script>var x = "$999,999 noise";</script></head>
<body><h1>Win $1,000</h1><p>Deadline December 27, 2026. Open to 18+.</p>
</body></html>"""


class TestTools(unittest.TestCase):
    def setUp(self):
        os.environ.pop("SENTRY_DSN", None)
        self.tracer = bs.Tracer("test")
        self.listing = {"slug": "test", "name": "Test", "url": "https://example.invalid/"}

    def test_tokenizer_counts(self):
        self.assertEqual(bs.count_tokens("hello world"), 2)
        self.assertGreater(bs.count_tokens(FIXTURE_HTML), 10)

    def test_extract_fields_ignores_script_noise(self):
        fields = bs.tool_extract_fields(self.tracer, self.listing, FIXTURE_HTML)
        self.assertEqual(fields["prize_usd"], 1000)
        self.assertIn("December 27", fields["deadline_text"])

    def test_score_v1_crashes_on_missing_prize_v2_tolerates(self):
        fields = {"prize_usd": None, "deadline_text": None}
        with self.assertRaises(ValueError):
            bs.tool_score_listing(self.tracer, self.listing, fields, "v1")
        self.assertEqual(
            bs.tool_score_listing(self.tracer, self.listing, fields, "v2"), 0.0)
        broken = [s for s in self.tracer.spans if s["status"] == "error"]
        self.assertEqual(len(broken), 1)
        self.assertEqual(broken[0]["attributes"]["error.type"], "ValueError")

    def test_model_call_span_carries_token_usage(self):
        reply = bs.model_call(self.tracer, self.listing, "Prize $1,000 by December 27")
        chat = [s for s in self.tracer.spans if s["op"] == "gen_ai.chat"][0]
        self.assertGreater(chat["attributes"]["gen_ai.usage.input_tokens"], 0)
        self.assertGreater(chat["attributes"]["gen_ai.usage.output_tokens"], 0)
        self.assertIn("1000", reply)


class TestSentryWiring(unittest.TestCase):
    def test_dsn_env_sends_spans_to_sdk(self):
        sent = {"spans": [], "flushed": False, "init": None}

        class FakeSpan:
            def set_attribute(self, k, v):
                sent["spans"][-1]["attrs"][k] = v

            def set_status(self, s):
                pass

        class FakeCM:
            def __init__(self, name, attributes):
                sent["spans"].append({"name": name, "attrs": dict(attributes)})

            def __enter__(self):
                return FakeSpan()

            def __exit__(self, *a):
                return False

        fake = types.ModuleType("sentry_sdk")
        fake.init = lambda **kw: sent.update(init=kw)
        fake.start_span = lambda name=None, attributes=None, **kw: FakeCM(name, attributes or {})
        fake.flush = lambda timeout=None: sent.update(flushed=True)
        sys.modules["sentry_sdk"] = fake
        os.environ["SENTRY_DSN"] = "https://public@example.invalid/1"
        try:
            tracer = bs.Tracer("v2")
            with tracer.span("gen_ai.chat", "chat mock-extractive-v1",
                             {"gen_ai.operation.name": "chat"}) as span:
                span.set_attribute("gen_ai.usage.input_tokens", 42)
            tracer.flush()
        finally:
            os.environ.pop("SENTRY_DSN", None)
            sys.modules.pop("sentry_sdk", None)
        self.assertEqual(sent["init"]["release"], "bounty-scout@v2")
        self.assertEqual(sent["spans"][0]["attrs"]["sentry.op"], "gen_ai.chat")
        self.assertEqual(sent["spans"][0]["attrs"]["gen_ai.usage.input_tokens"], 42)
        self.assertTrue(sent["flushed"])


class TestExperiment(unittest.TestCase):
    """v1 vs v2 on the same snapshots: v2 must waste strictly less."""

    @classmethod
    def setUpClass(cls):
        os.environ.pop("SENTRY_DSN", None)
        cls.v1 = bs.run_agent("v1", live=False)["summary"]
        cls.v2 = bs.run_agent("v2", live=False)["summary"]

    def test_v2_uses_fewer_tokens_calls_and_fetches(self):
        self.assertLess(self.v2["input_tokens_est"], self.v1["input_tokens_est"])
        self.assertLess(self.v2["model_calls"], self.v1["model_calls"])
        self.assertLess(self.v2["fetch_calls"], self.v1["fetch_calls"])
        self.assertLess(self.v2["broken_tool_calls"], self.v1["broken_tool_calls"])

    def test_trace_files_written_with_span_tree(self):
        for v in ("v1", "v2"):
            data = json.loads((bs.TRACE_DIR / f"{v}.json").read_text())
            ops = {s["op"] for s in data["spans"]}
            self.assertEqual(ops, {"gen_ai.invoke_agent", "gen_ai.chat",
                                   "gen_ai.execute_tool"})


if __name__ == "__main__":
    unittest.main()
