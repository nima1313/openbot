"""One ask per session question (14 Dec 2026): repeats keep their id, answered questions never come back.
Runs where bridge_remote runs (a Mana sandbox with /workspace/mana-studio/config.json); Firebase is stubbed."""
import sys, types, unittest
from pathlib import Path

fake = types.SimpleNamespace(read=lambda *a, **k: None, update=lambda *a, **k: True)
sys.modules["firebase_helper"] = types.SimpleNamespace(firebase=fake)
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridge_remote as B  # noqa: E402


class Asks(unittest.TestCase):
    def setUp(self):
        self.replies = {}
        B.last_ai = lambda chat: self.replies[chat]
        self.rows = {"s1": {"title": "T", "status": "needs-you", "chatId": "c1", "updatedAt": 2000}}
        self.owners = {"s1": ["Trace Engineer"]}

    def asks(self): return B.pending_asks(self.rows, self.owners, set())

    def test_same_question_new_turn_keeps_id(self):
        self.replies["c1"] = ("m1", "Done.\n\nShould I merge PR #4 now?", 1000)
        a = self.asks()[0]["ask"]
        self.replies["c1"] = ("m2", "Checked again.\n\nShould I merge PR #4 now?", 1900)
        self.assertEqual(self.asks()[0]["ask"], a)

    def test_answered_question_is_not_recreated(self):
        self.replies["c1"] = ("m1", "Should I merge PR #4 now?", 1000)
        a = self.asks()[0]["ask"]
        self.rows["s1"]["askAnswered"] = {"ask": a, "kind": "question", "at": 1500}
        self.assertEqual(self.asks(), [])                       # the reply predates the answer
        self.replies["c1"] = ("m2", "Merging needs CI first.\n\nShould I merge PR #4 now?", 1900)
        self.assertEqual(self.asks(), [])                       # same question after the answer: no new ask
        self.replies["c1"] = ("m3", "Merged.\n\nShould I deploy to prod?", 2500)
        self.rows["s1"]["updatedAt"] = 2600
        self.assertEqual(len(self.asks()), 1)                   # a new question after the answer is a real ask

    def test_one_ask_per_session(self):
        self.replies["c1"] = ("m1", "A?\n\nB?", 1000)
        self.assertEqual(len(self.asks()), 1)

    def test_key_ignores_case_and_punctuation(self):
        self.assertEqual(B.question_key("s", "x\n\nShould I MERGE it?"), B.question_key("s", "y\n\nshould i merge it"))
        self.assertNotEqual(B.question_key("s", "Merge?"), B.question_key("t", "Merge?"))


if __name__ == "__main__":
    unittest.main()
