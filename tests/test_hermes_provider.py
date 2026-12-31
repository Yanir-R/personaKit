import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

from personakit.model import Decider, Evidence, Memory, State
from personakit.store import Store

PLUGIN = Path(__file__).resolve().parent.parent / "integrations" / "hermes" / "plugin" / "__init__.py"
spec = importlib.util.spec_from_file_location("hermes_personakit_plugin", PLUGIN)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def memory(text, quote="said so"):
    return Memory(text=text, category="communication", evidence=(Evidence("s", 0, quote),))


class ProviderTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = Path(self.dir.name) / "store.db"
        with Store(self.db) as store:
            self.approved = memory("You prefer direct feedback without pep talk.")
            self.unreviewed = memory("You deploy the website with wrangler pages.")
            self.hidden = memory("You are planning a career change quietly.")
            for m in (self.approved, self.unreviewed, self.hidden):
                store.add(m)
            store.set_state(self.approved.id, State.APPROVED, Decider.OWNER)
            store.set_state(self.hidden.id, State.RESTRICTED, Decider.OWNER)
        self.provider = plugin.PersonaKitProvider(self.db)
        self.provider.initialize("s1")

    def test_available_only_with_a_store(self):
        self.assertTrue(self.provider.is_available())
        missing = plugin.PersonaKitProvider(Path(self.dir.name) / "none.db")
        self.assertFalse(missing.is_available())
        self.assertIn("No PersonaKit store", missing.unavailable_reason())

    def test_unreviewed_memories_are_used_and_labelled(self):
        block = self.provider.prefetch("how do I deploy the website with wrangler")
        self.assertIn("You deploy the website with wrangler pages. (unconfirmed)", block)
        self.assertEqual(self.provider.recall_status().count, 1)

    def test_approved_memory_has_no_label_and_restricted_is_never_sent(self):
        block = self.provider.prefetch("give me direct feedback, skip the pep talk, and my career change")
        self.assertIn("- You prefer direct feedback without pep talk.\n", block + "\n")
        self.assertNotIn("(unconfirmed)", block.split("\n")[1])
        self.assertNotIn("career change", block)

    def test_trivial_prompt_and_no_match_add_nothing(self):
        self.assertEqual(self.provider.prefetch("/new"), "")
        self.assertEqual(self.provider.prefetch(""), "")
        self.assertEqual(self.provider.prefetch("zebra quantum"), "")
        self.assertIsNone(self.provider.recall_status())

    def test_a_memory_is_not_repeated_until_the_session_switches(self):
        question = "deploy the website with wrangler"
        self.assertIn("wrangler", self.provider.prefetch(question))
        self.assertEqual(self.provider.prefetch(question), "")
        self.provider.on_session_switch("s2")
        self.assertIn("wrangler", self.provider.prefetch(question))

    def test_a_broken_store_never_breaks_the_turn(self):
        broken = plugin.PersonaKitProvider(Path(self.dir.name))  # a directory, not a store file
        broken.initialize("s1")
        with self.assertLogs(plugin.logger, "WARNING"):
            self.assertEqual(broken.prefetch("deploy the website"), "")

    def test_tools_read_and_propose(self):
        names = {t["name"] for t in self.provider.get_tool_schemas()}
        self.assertEqual(names, {"personakit_read", "personakit_propose"})
        read = json.loads(self.provider.handle_tool_call("personakit_read", {"question": "deploy website wrangler"}))
        self.assertTrue(read["memories"])
        proposed = json.loads(self.provider.handle_tool_call(
            "personakit_propose", {"text": "You like short answers.", "quote": "keep it short"}))
        self.assertTrue(proposed["stored"])
        self.assertEqual(proposed["state"], "unconfirmed")
        with self.assertRaises(NotImplementedError):
            self.provider.handle_tool_call("other", {})

    def test_a_non_primary_agent_cannot_propose(self):
        sub = plugin.PersonaKitProvider(self.db)
        sub.initialize("s2", agent_context="subagent")
        out = json.loads(sub.handle_tool_call("personakit_propose", {"text": "You like tea.", "quote": "tea"}))
        self.assertEqual(out, {"stored": False, "reason": "not_primary_agent"})

    def test_register_hands_over_a_provider_and_the_command(self):
        got, commands = [], []

        class Ctx:
            def register_memory_provider(self, provider):
                got.append(provider)

            def register_command(self, name, handler, **kwargs):
                commands.append((name, handler))

        plugin.register(Ctx())
        self.assertEqual(got[0].name, "personakit")
        self.assertEqual(commands[0][0], "memories")
        self.assertEqual(commands[0][1].__self__, got[0])

    def test_register_works_when_the_agent_has_no_command_surface(self):
        class Ctx:
            def register_memory_provider(self, provider):
                pass

        plugin.register(Ctx())

    def test_the_command_decides_for_the_owner_and_keeps_its_list(self):
        listing = self.provider.handle_command("")
        self.assertIn("unreviewed", listing)
        self.assertIn("Approved 1", self.provider.handle_command("approve 1"))
        with Store(self.db) as store:
            states = {m.state for m in store.list()}
        self.assertIn(State.APPROVED, states)

    def test_the_command_reports_a_broken_store_instead_of_raising(self):
        broken = plugin.PersonaKitProvider(Path(self.dir.name))
        with self.assertLogs(plugin.logger, "WARNING"):
            self.assertIn("not available", broken.handle_command(""))

    def test_nudge_fires_once_a_day_when_enough_wait(self):
        with Store(self.db) as store:
            for i in range(3):
                store.add(memory(f"You like extra thing {i}."))
        first = self.provider.prefetch("anything about wrangler deploys")
        self.assertIn("PersonaKit note:", first)
        self.assertIn("/memories", first)
        self.assertNotIn("PersonaKit note:", self.provider.prefetch("anything about wrangler deploys"))
        marker = self.provider._nudge_file()
        old = marker.stat().st_mtime - 2 * 24 * 3600
        import os
        os.utime(marker, (old, old))
        self.assertIn("PersonaKit note:", self.provider.prefetch("anything about wrangler deploys"))

    def test_no_nudge_when_few_wait(self):
        self.assertNotIn("PersonaKit note:", self.provider.prefetch("deploy the website with wrangler"))
        

if __name__ == "__main__":
    unittest.main()
