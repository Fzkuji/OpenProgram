"""The ``help`` tool: read a tool guide by name."""
from __future__ import annotations

from openprogram.programs._authoring import guides
from openprogram.programs._host.runtime import function

_DESC = (
    "Read a tool guide by guide name (`help(\"self_update.prepare\")`) or tool name. "
    "Refusals for missing guides attach the guide."
)


@function(name="help", description=_DESC, toolset=["core"])
def guide_help(name: str = "") -> str:
    """Return a guide's text.

    Args:
        name: Guide or tool name.
    """
    query = (name or "").strip()
    if not query:
        return "[help error] pass a guide or tool name; guides: " + ", ".join(guides.names())
    try:
        return guides.help_text(query)
    except LookupError as exc:
        return f"[help error] {exc}"
