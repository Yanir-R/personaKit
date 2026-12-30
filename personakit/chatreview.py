"""Review from a chat: the same owner decisions as `personakit review`, in a few short messages.

The owner types a command; no model is involved, so an assistant can never decide for the owner.
Each command returns text to show. `Session` remembers the last list shown (so "approve 2" means
what the owner just saw) and the last bulk decision (so it can be undone). It lives in memory only.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from personakit import review
from personakit.model import Decider, Memory, State
from personakit.store import Store

PAGE = 5
HELP = (
    "/memories                 show the next unreviewed memories\n"
    "/memories approve all     approve every unreviewed memory\n"
    "/memories approve 1 3     approve those from the list\n"
    "/memories restrict 2      never share it with assistants\n"
    "/memories hide 2          stop sharing it for now\n"
    "/memories forget 2        delete it (asks you to confirm)\n"
    "/memories undo            undo your last approve, restrict or hide"
)
ACTIONS = {"approve": State.APPROVED, "restrict": State.RESTRICTED, "hide": State.ARCHIVED}
DONE = {"approve": "Approved", "restrict": "Restricted", "hide": "Hidden"}


@dataclass
class Session:
    shown: list[str] = field(default_factory=list)  # ids of the last list, in the order shown
    last: tuple[State, list[str]] | None = None  # state set by the last bulk decision, and the ids


def handle(store: Store, session: Session, raw: str) -> str:
    words = raw.lower().split()
    if not words or words[0] in ("next", "list", "show"):
        return _show(store, session)
    if words[0] in ("help", "-h", "--help"):
        return HELP
    if words[0] == "undo":
        return _undo(store, session)
    if words[0] == "forget":
        return _forget(store, session, words[1:])
    if words[0] in ACTIONS:
        return _decide(store, session, words[0], words[1:])
    return f"I did not understand that.\n{HELP}"


def pending_count(store: Store) -> int:
    return store.counts()[State.UNCONFIRMED.value]


def _show(store: Store, session: Session) -> str:
    total = pending_count(store)
    if total == 0:
        session.shown = []
        return "Nothing to review: every memory has been looked at."
    batch = review.pending(store, PAGE)
    session.shown = [m.id for m in batch]
    lines = [f"{i}. {m.text}" for i, m in enumerate(batch, start=1)]
    more = total - len(batch)
    tail = f"\n{more} more unreviewed." if more > 0 else ""
    return (
        f"{total} unreviewed. They are used already, marked unconfirmed.\n" + "\n".join(lines) + tail +
        "\nReply: /memories approve all | approve 1 3 | restrict 2 | hide 2 | forget 2 | next"
    )


def _decide(store: Store, session: Session, action: str, args: list[str]) -> str:
    state = ACTIONS[action]
    if args == ["all"]:
        if action != "approve":
            return "Only approve works on all of them. For the others, name numbers from the list."
        ids = [m.id for m in store.list(states=[State.UNCONFIRMED])]
    else:
        memories, problem = _chosen(store, session, args)
        if problem:
            return problem
        ids = [m.id for m in memories]
    changed = []
    for memory_id in ids:
        try:
            store.set_state(memory_id, state, Decider.OWNER)
            changed.append(memory_id)
        except KeyError:
            continue
    session.last = (state, changed) if changed else session.last
    if args != ["all"]:
        session.shown = [i for i in session.shown if i not in changed]
    left = pending_count(store)
    return f"{DONE[action]} {len(changed)}. {left} still unreviewed. /memories undo reverses this."


def _chosen(store: Store, session: Session, args: list[str]) -> tuple[list[Memory], str]:
    if not session.shown:
        return [], "Run /memories first, so the numbers mean something."
    ids: list[str] = []
    for token in args:
        if not token.isdigit() or not 1 <= int(token) <= len(session.shown):
            return [], f"Use numbers from the list, 1 to {len(session.shown)}."
        if session.shown[int(token) - 1] not in ids:
            ids.append(session.shown[int(token) - 1])
    memories = [m for m in (store.get(i) for i in ids) if m is not None]
    return memories, "" if memories else "Name at least one number."


def _forget(store: Store, session: Session, args: list[str]) -> str:
    confirm = bool(args) and args[-1] == "confirm"
    memories, problem = _chosen(store, session, args[:-1] if confirm else args)
    if problem:
        return problem
    if not confirm:
        numbers = " ".join(args)
        return f"This deletes {len(memories)} memory and its quotes for good. To go ahead: /memories forget {numbers} confirm"
    for m in memories:
        store.forget(m.id)
    session.shown = [i for i in session.shown if i not in {m.id for m in memories}]
    return f"Forgot {len(memories)}. {pending_count(store)} still unreviewed."


def _undo(store: Store, session: Session) -> str:
    if session.last is None:
        return "Nothing to undo."
    state, ids = session.last
    restored = sum(store.unconfirm(i, state) for i in ids)
    session.last = None
    return f"Put {restored} back to unreviewed."
