import tempfile
import unittest
from pathlib import Path

from personakit import chatreview
from personakit.model import Decider, Evidence, Memory, State
from personakit.store import Store


def make(store, n):
    ids = []
    for i in range(n):
        m = Memory(text=f"You like thing number {i}.", category="other", evidence=(Evidence("s", i, f"q{i}"),))
        store.add(m)
        ids.append(m.id)
    return ids


class ChatReviewTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(Path(self.dir.name) / "s.db")
        self.addCleanup(self.store.close)
        self.ids = make(self.store, 7)
        self.session = chatreview.Session()

    def run_(self, text):
        return chatreview.handle(self.store, self.session, text)

    def state(self, i):
        return self.store.get(self.ids[i]).state

    def test_show_lists_a_page_and_the_rest(self):
        out = self.run_("")
        self.assertIn("7 unreviewed", out)
        self.assertIn("1. You like thing number 0.", out)
        self.assertIn("5. You like thing number 4.", out)
        self.assertNotIn("thing number 5", out)
        self.assertIn("2 more unreviewed", out)

    def test_approve_by_number_uses_the_list_just_shown(self):
        self.run_("")
        out = self.run_("approve 1 3")
        self.assertIn("Approved 2. 5 still unreviewed", out)
        self.assertEqual((self.state(0), self.state(1), self.state(2)), (State.APPROVED, State.UNCONFIRMED, State.APPROVED))
        self.assertEqual(self.store.get(self.ids[0]).decided_by, Decider.OWNER)

    def test_numbers_need_a_list_and_must_be_in_range(self):
        self.assertIn("Run /memories first", self.run_("approve 1"))
        self.run_("")
        self.assertIn("1 to 5", self.run_("approve 9"))
        self.assertIn("1 to 5", self.run_("approve x"))
        self.assertIn("at least one", self.run_("approve"))
        self.assertTrue(all(self.state(i) == State.UNCONFIRMED for i in range(7)))

    def test_approve_all_covers_every_unreviewed_memory_and_can_be_undone(self):
        out = self.run_("approve all")
        self.assertIn("Approved 7. 0 still unreviewed", out)
        self.assertTrue(all(self.state(i) == State.APPROVED for i in range(7)))
        self.assertIn("Put 7 back", self.run_("undo"))
        self.assertTrue(all(self.state(i) == State.UNCONFIRMED for i in range(7)))
        self.assertIsNone(self.store.get(self.ids[0]).decided_by)
        self.assertEqual(self.run_("undo"), "Nothing to undo.")

    def test_undo_leaves_memories_that_moved_on(self):
        self.run_("approve all")
        self.store.set_state(self.ids[0], State.RESTRICTED, Decider.OWNER)
        self.assertIn("Put 6 back", self.run_("undo"))
        self.assertEqual(self.state(0), State.RESTRICTED)

    def test_restrict_and_hide_need_numbers(self):
        self.assertIn("Only approve", self.run_("restrict all"))
        self.run_("")
        self.run_("restrict 1")
        self.run_("hide 1")
        self.assertEqual(self.state(0), State.RESTRICTED)
        self.assertEqual(self.state(1), State.ARCHIVED)

    def test_forget_asks_first(self):
        self.run_("")
        out = self.run_("forget 2")
        self.assertIn("deletes 1 memory", out)
        self.assertIn("/memories forget 2 confirm", out)
        self.assertIsNotNone(self.store.get(self.ids[1]))
        self.assertIn("Forgot 1", self.run_("forget 2 confirm"))
        self.assertIsNone(self.store.get(self.ids[1]))

    def test_nothing_to_review_help_and_unknown(self):
        self.run_("approve all")
        self.assertIn("Nothing to review", self.run_("next"))
        self.assertIn("/memories approve all", self.run_("help"))
        self.assertIn("did not understand", self.run_("dance"))


if __name__ == "__main__":
    unittest.main()
