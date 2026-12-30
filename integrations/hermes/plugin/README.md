# PersonaKit memory provider for Hermes-style agents

A `MemoryProvider` plugin. It adds PersonaKit's relevant memories to each turn of an agent that
supports that plugin kind, and lets the agent suggest new ones. It does not replace or change the
agent's own built-in memory.

## Install

1. Install PersonaKit into the agent's Python environment, from a checkout of this repository
   (not `pip install personakit`: that name on PyPI belongs to an unrelated project):
   `pip install -e /path/to/personaKit`
2. Copy this directory: `cp -r integrations/hermes/plugin "$HERMES_HOME/plugins/personakit"`
3. Select it in the agent's config: `memory.provider: personakit`

Off until you do step 3. The store is `$PERSONAKIT_DB`, else `~/.personakit/store.db`.

## What the agent gets

- Each turn that is more than a greeting, up to 5 memories that match what you wrote, **including ones you
  have not reviewed**, marked `(unconfirmed)`. Reviewing is optional and never required for a memory to be used.
- A memory already sent in the session is not repeated. After a reset or a compaction it is sent again.
- `personakit_read` (a focused lookup, optionally with your own words as evidence) and
  `personakit_propose` (suggest a memory; it stays unconfirmed until you review it).

The agent cannot approve, restrict, hide or forget a memory. If the store is missing or broken, the turn
goes on without memories.

## Reviewing from the chat

The plugin adds a `/memories` command that you type yourself. It does not go through the model, so the agent
can never approve for you.

- `/memories` shows the next 5 unreviewed memories.
- `/memories approve all` approves every unreviewed one; `/memories approve 1 3`, `restrict 2` and `hide 2` act on numbers
  from the list; `/memories forget 2` asks you to confirm before it deletes.
- `/memories undo` reverses your last approve, restrict or hide.

Once a day at most, and only when 3 or more memories wait, the agent is told to mention that `/memories` exists.
The time of the last mention is kept in a small file next to the store (`store.db.nudged`).

Plugins named in `PERSONAKIT_PLUGINS` (see `docs/PLUGINS.md`) apply here as they do in `personakit serve`.
