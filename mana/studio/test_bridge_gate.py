"""mana_studio account side (14 Dec 2026): model/effort gate, set-model, handoff, event capsule.
Runs in a Mana sandbox (bridge_remote reads /workspace/mana-studio/config.json); Firebase, sending and the Studio API are stubbed."""
import io, json, sys, types, unittest
from contextlib import redirect_stdout
from pathlib import Path


class FB:
    def __init__(self): self.data = {}; self.updates = []
    def read(self, path, **k):
        v = self.data
        for p in path.split("/"):
            if not isinstance(v, dict): return None
            v = v.get(p)
        return json.loads(json.dumps(v)) if v is not None else None
    def _put(self, path, val):
        parts = path.split("/"); v = self.data
        for p in parts[:-1]: v = v.setdefault(p, {})
        v[parts[-1]] = val
    def update(self, path, patch, **k):
        self.updates.append((path, dict(patch)))
        for kk, val in patch.items(): self._put(path + "/" + kk, val)
        return True
    write = lambda self, path, val, **k: self._put(path, val)


fb = FB()
sys.modules["firebase_helper"] = types.SimpleNamespace(firebase=fb)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_remote as B  # noqa: E402

B.send_as = lambda sid, text, agent: {"ok": True, "sent": text}
B.projects = lambda: {"trace-cloud": {"slug": "trace-cloud", "name": "trace", "dir": "/w/trace", "machine": "cloud"}}
B.api = lambda *a, **k: {"sessions": {}}
B.last_ai = lambda chat: ("m9", "Merged PR #9.", 1)


def call(fn, args):
    buf = io.StringIO()
    with redirect_stdout(buf): fn(args)
    return json.loads(buf.getvalue())


class Gate(unittest.TestCase):
    def test_matrix(self):
        self.assertTrue(B.gate_check("anthropic/claude-sonnet-5-5", "medium")["ok"])
        self.assertTrue(B.gate_check("anthropic/claude-opus-5-5", "high")["ok"])
        r = B.gate_check("anthropic/claude-opus-5-5", "max")
        self.assertEqual((r["ok"], r["approval"]), (False, "needed")); self.assertIn("needs Nima's yes: effort max", r["error"])
        self.assertEqual(B.gate_check("openai/gpt-6.3-astra", "high")["approval"], "needed")
        self.assertEqual(B.gate_check("anthropic/claude-fable-5-2", "high")["approval"], "needed")
        self.assertNotIn("approval", B.gate_check("openai/gpt-6-luna", "high"))         # refused, not gated
        self.assertFalse(B.gate_check("anthropic/claude-sonnet-5-5", "turbo")["ok"])
        ok = B.gate_check("anthropic/claude-fable-5-2", "max", {"by": "nima", "ref": "card1"})
        self.assertTrue(ok["ok"]); self.assertEqual(ok["approval"]["by"], "nima")
        self.assertFalse(B.gate_check("anthropic/claude-fable-5-2", "max", {"by": "Trace Engineer"})["ok"])


class Start(unittest.TestCase):
    def setUp(self): fb.data.clear(); fb.updates.clear()
    def test_start_free_with_effort(self):
        r = B.start_session({"agent": "Trace Engineer", "project": "trace-cloud", "title": "CI fix", "brief": "b",
                             "model": "anthropic/claude-sonnet-5-5", "effort": "medium"})
        self.assertTrue(r["ok"]); row = fb.read(B.APP + "/data/sessions/" + r["session"])
        self.assertEqual((row["model"], row["effort"]), ("anthropic/claude-sonnet-5-5", "medium"))
    def test_start_gated_needs_yes_and_creates_nothing(self):
        r = B.start_session({"agent": "X", "project": "trace-cloud", "title": "t", "brief": "b", "model": "anthropic/claude-fable-5-2"})
        self.assertEqual(r["approval"], "needed"); self.assertEqual(fb.data, {})
    def test_start_gated_with_yes_records_approval(self):
        r = B.start_session({"agent": "X", "project": "trace-cloud", "title": "t", "brief": "b", "model": "anthropic/claude-opus-5-5",
                             "effort": "max", "approval": {"by": "nima", "ref": "c9"}})
        row = fb.read(B.APP + "/data/sessions/" + r["session"])
        self.assertEqual((row["effort"], row["modelApproval"]["ref"]), ("max", "c9"))
    def test_account_default_xhigh_is_not_gated(self):
        fb._put(B.APP + "/data/config/defaultEffort", "xhigh")
        r = B.start_session({"agent": "X", "project": "trace-cloud", "title": "t", "brief": "b"})
        self.assertTrue(r["ok"]); self.assertEqual(r["effort"], "high")


class SetModel(unittest.TestCase):
    def setUp(self):
        fb.data.clear(); fb.updates.clear()
        fb._put(B.APP + "/data/sessions/s1", {"id": "s1", "model": "anthropic/claude-opus-5-5", "effort": "high"})
    def test_switch_free(self):
        r = call(B.cmd_set_model, {"session": "s1", "model": "anthropic/claude-sonnet-5-5", "effort": "medium"})
        self.assertTrue(r["ok"]); self.assertEqual(r["from"]["model"], "anthropic/claude-opus-5-5")
        self.assertEqual(fb.read(B.APP + "/data/sessions/s1/model"), "anthropic/claude-sonnet-5-5")
    def test_switch_gated_refused_without_yes(self):
        r = call(B.cmd_set_model, {"session": "s1", "effort": "xhigh"})
        self.assertEqual(r["approval"], "needed"); self.assertEqual(fb.updates, [])
    def test_needs_something(self):
        self.assertFalse(call(B.cmd_set_model, {"session": "s1"})["ok"])


class Handoff(unittest.TestCase):
    def setUp(self):
        fb.data.clear(); fb.updates.clear()
        fb._put(B.APP + "/data/sessions/old", {"id": "old", "title": "E2E fixes \u00b7 Trace Engineer", "folder": "trace-cloud",
                                                "chatId": "c1", "status": "review", "receipt": "PR #9 merged",
                                                "model": "anthropic/claude-opus-5-5", "effort": "high",
                                                "todos": {"items": [{"content": "docs", "status": "pending"}]}})
    def test_handoff_starts_new_and_archives_old(self):
        r = call(B.cmd_handoff, {"agent": "Trace Engineer", "session": "old", "brief": "Add console page"})
        self.assertTrue(r["ok"]); self.assertTrue(r["oldArchived"])
        new = fb.read(B.APP + "/data/sessions/" + r["session"])
        self.assertEqual(new["title"], "E2E fixes (cont.) \u00b7 Trace Engineer")
        old = fb.read(B.APP + "/data/sessions/old")
        self.assertEqual((old["handedOffTo"], old["archived"]), (r["session"], True))
    def test_brief_carries_state(self):
        b = B.handoff_brief(fb.read(B.APP + "/data/sessions/old"), "Merged PR #9.", "Add console page", "old")
        for want in ("HANDOFF", "PR #9 merged", "docs", "Add console page"): self.assertIn(want, b)
    def test_running_old_is_not_archived(self):
        B.api = lambda *a, **k: {"sessions": {"old": {"state": "running", "active": 1}}}
        try:
            r = call(B.cmd_handoff, {"agent": "T", "session": "old", "brief": "x"})
        finally:
            B.api = lambda *a, **k: {"sessions": {}}
        self.assertFalse(r["oldArchived"]); self.assertNotIn("archived", fb.read(B.APP + "/data/sessions/old"))


class Capsule(unittest.TestCase):
    def test_session_state_carries_todos_and_pending(self):
        rows = {"s": {"title": "t", "status": "review", "summary": "x", "todos": {"items": [{"content": "a", "status": "in_progress"},
                {"content": "b", "status": "completed"}]}, "lastQuiet": {"job": "j1"}, "model": "m", "effort": "high"}}
        st = B.session_states(rows, ["s"], {"s": {"state": "idle", "pendingResults": 2}})["s"]
        self.assertEqual(st["work"]["pendingResults"], 2)
        self.assertEqual(st["todos"], [{"content": "a", "status": "in_progress"}])
        self.assertEqual(st["lastQuiet"], {"job": "j1"})


if __name__ == "__main__":
    unittest.main()
