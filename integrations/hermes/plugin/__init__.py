"""PersonaKit memory provider for Hermes-style agents (a `MemoryProvider` plugin).

Install by copying this directory to `$HERMES_HOME/plugins/personakit/`, then select it with
`memory.provider: personakit`. It runs next to the agent's own built-in memory and never replaces or
edits it. Everything stays on your machine: it reads and writes the one PersonaKit store file.

What it does each turn: asks PersonaKit for the few memories that match what you just wrote and adds
them to the turn, memories you have not reviewed included, labelled "unconfirmed". It never approves,
restricts or forgets anything. Only you do that, in `personakit review`.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

try:
    from agent.memory_provider import MemoryProvider, RecallStatus, is_trivial_prompt
except ImportError:  # outside the agent (tests, tooling): the same small contract, enough to run the logic
    from abc import ABC, abstractmethod

    class MemoryProvider(ABC):  # type: ignore[no-redef]
        @property
        @abstractmethod
        def name(self) -> str: ...

        @abstractmethod
        def is_available(self) -> bool: ...

        @abstractmethod
        def initialize(self, session_id: str, **kwargs) -> None: ...

        @abstractmethod
        def get_tool_schemas(self) -> list[dict[str, Any]]: ...

    class RecallStatus:  # type: ignore[no-redef]
        def __init__(self, provider_label: str, count: int, glyph: str = "") -> None:
            self.provider_label, self.count, self.glyph = provider_label, count, glyph

    def is_trivial_prompt(text: str | None) -> bool:  # type: ignore[no-redef]
        stripped = (text or "").strip()
        return not stripped or stripped.startswith("/")

logger = logging.getLogger(__name__)

PREFETCH_LIMIT = 5
NUDGE_MIN_PENDING = 3
NUDGE_EVERY_SECONDS = 24 * 3600
MAX_QUERY_CHARS = 1000
HEADER = "What the owner has said before that may matter here (unconfirmed items may be wrong):"

SYSTEM_BLOCK = (
    "PersonaKit holds memories the owner can read and correct. Relevant ones are added to each turn, "
    "marked unconfirmed when the owner has not reviewed them. Use them as hints, not facts. "
    "To suggest a new memory, call personakit_propose with the owner's own words as the quote. "
    "If a turn carries a line starting with 'PersonaKit note:', mention it once, briefly, in your own words."
)

READ_SCHEMA = {
    "name": "personakit_read",
    "description": "Look up what the owner has said that is relevant to one focused question. "
    "Use when the turn's context did not already cover it, or when you need the owner's own words (include_evidence).",
    "parameters": {
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "context": {"type": "string", "description": "What you are about to do."},
            "include_evidence": {"type": "boolean"},
        },
        "required": ["question"],
    },
}

PROPOSE_SCHEMA = {
    "name": "personakit_propose",
    "description": "Suggest a memory about the owner. It is stored unconfirmed until they review it.",
    "parameters": {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "quote": {"type": "string", "description": "The owner's own words that support it."},
            "category": {"type": "string"},
        },
        "required": ["text", "quote"],
    },
}


def default_db() -> Path:
    return Path(os.environ.get("PERSONAKIT_DB") or Path.home() / ".personakit" / "store.db")


def format_block(response: dict[str, Any]) -> tuple[str, int]:
    """The text added to a turn, and how many memories it holds. Entries only sent earlier are skipped."""
    lines = []
    for item in response.get("memories", []):
        if item.get("seen") or not item.get("text"):
            continue
        mark = "" if item.get("confirmed") else " (unconfirmed)"
        lines.append(f"- {item['text']}{mark}")
    return ("\n".join([HEADER, *lines]) if lines else ""), len(lines)


class PersonaKitProvider(MemoryProvider):
    def __init__(self, db_path: str | Path | None = None, limit: int = PREFETCH_LIMIT) -> None:
        self._db = Path(db_path) if db_path else default_db()
        self._limit = limit
        self._seen: set[str] = set()
        self._writes_allowed = True
        self._status: RecallStatus | None = None
        self._hooks = None
        self._review = None

    @property
    def name(self) -> str:
        return "personakit"

    def is_available(self) -> bool:
        try:
            import personakit  # noqa: F401
        except ImportError:
            return False
        return self._db.exists()

    def unavailable_reason(self) -> str:
        try:
            import personakit  # noqa: F401
        except ImportError:
            return "PersonaKit is not installed in this environment: pip install -e <path to the personaKit checkout>"
        return f"No PersonaKit store at {self._db}: run `personakit sweep` first, or set PERSONAKIT_DB."

    def initialize(self, session_id: str, **kwargs) -> None:
        self._writes_allowed = kwargs.get("agent_context", "primary") == "primary"
        self._seen = set()

    def system_prompt_block(self) -> str:
        return SYSTEM_BLOCK

    def _plugin_hooks(self):
        from personakit import plugins

        if self._hooks is None:
            self._hooks = plugins.load()
        return self._hooks

    def _read(self, question: str, **options: Any) -> dict[str, Any]:
        from personakit import mcp_server
        from personakit.store import Store

        hooks = self._plugin_hooks()
        with Store(self._db) as store:
            return mcp_server.read_memories(
                store, question[:MAX_QUERY_CHARS], relevance=hooks.relevance, select=hooks.select,
                client="hermes", **options,
            )

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        self._status = None
        if is_trivial_prompt(query):
            return ""
        try:
            response = self._read(query, limit=self._limit, seen=self._seen)
        except Exception as exc:  # a broken store must never break the turn
            logger.warning("PersonaKit recall skipped: %s", exc)
            return ""
        block, count = format_block(response)
        if count:
            self._status = RecallStatus("PersonaKit", count)
        nudge = self._nudge()
        return "\n\n".join(part for part in (block, nudge) if part)

    def _nudge_file(self) -> Path:
        return self._db.with_name(self._db.name + ".nudged")

    def _nudge(self) -> str:
        """One short line, at most once a day, when enough memories wait for the owner's review."""
        try:
            marker = self._nudge_file()
            if marker.exists() and time.time() - marker.stat().st_mtime < NUDGE_EVERY_SECONDS:
                return ""
            from personakit import chatreview
            from personakit.store import Store

            with Store(self._db) as store:
                waiting = chatreview.pending_count(store)
            if waiting < NUDGE_MIN_PENDING:
                return ""
            marker.touch()
            return (
                f"PersonaKit note: {waiting} memories are not reviewed yet. "
                "The owner can type /memories to approve them in a few taps."
            )
        except Exception as exc:
            logger.debug("PersonaKit nudge skipped: %s", exc)
            return ""

    def handle_command(self, raw_args: str) -> str:
        """The owner's /memories command. Runs without the model, so only the owner can decide."""
        try:
            from personakit import chatreview
            from personakit.store import Store

            if self._review is None:
                self._review = chatreview.Session()
            with Store(self._db) as store:
                return chatreview.handle(store, self._review, raw_args or "")
        except Exception as exc:
            logger.warning("PersonaKit review failed: %s", exc)
            return f"PersonaKit review is not available: {exc}"

    def recall_status(self) -> RecallStatus | None:
        return self._status

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [READ_SCHEMA, PROPOSE_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs) -> str:
        from personakit import mcp_server
        from personakit.store import Store

        if tool_name == "personakit_read":
            result = self._read(
                str(args.get("question", "")), context=str(args.get("context", "")),
                include_evidence=bool(args.get("include_evidence")), seen=self._seen,
            )
        elif tool_name == "personakit_propose":
            if not self._writes_allowed:
                result = {"stored": False, "reason": "not_primary_agent"}
            else:
                with Store(self._db) as store:
                    result = mcp_server.propose_memory(
                        store, str(args.get("text", "")), str(args.get("quote", "")), str(args.get("category", "other")),
                    )
        else:
            raise NotImplementedError(f"Provider personakit does not handle tool {tool_name}")
        return json.dumps(result, ensure_ascii=False)

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "", reset: bool = False,
                          rewound: bool = False, **kwargs) -> None:
        # After a reset, a rewind or a compaction the assistant may no longer hold what was sent: send it again.
        self._seen = set()


def register(ctx) -> None:
    provider = PersonaKitProvider()
    ctx.register_memory_provider(provider)
    register_command = getattr(ctx, "register_command", None)
    if register_command is not None:
        register_command(
            "memories", handler=provider.handle_command, args_hint="[approve all | approve 1 3 | undo]",
            description="Review PersonaKit memories: approve, restrict, hide or forget, from the chat.",
        )
