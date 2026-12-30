# `openprogram/state/messages/`

> What a stored reply carries: the attachment marker lexicon, reply text, task blocks, provider searches, the state of a call, what is said of a failed reply; and the state of a conversation.

## Files in this directory

- **`attachment_markers.py`** — Chat attachments: the one marker lexicon, read and written in both directions
- **`call_state.py`** — The state of a tool call: the one reading of what is recorded of it, and its words
- **`conversation_state.py`** — The state a conversation is in: the one rule for it, and its words
- **`failure_text.py`** — What a person reads of a failed reply: one sentence, in English and Chinese
- **`provider_markers.py`** — Strip model-emitted Private Use Area control markers from display text
- **`provider_search.py`** — How a search the provider ran itself, and the sources of a text, are kept in a reply
- **`reply_text.py`** — A reply's flat text: its text passages, read in order
- **`task_blocks.py`** — Which task and step each block of a reply belongs to

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
