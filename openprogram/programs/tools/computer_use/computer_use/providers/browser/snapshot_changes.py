"""What changed on a page of the user's own browser since an agent last saw it.

The user's browsers answer every step with the whole page outline (a YAML
block after ``### Snapshot`` from Playwright MCP, after ``- Page Snapshot:``
from the AppleScript page scripts and the Firefox agent). OpenProgram's own browser returns
what changed instead, in Playwright's incremental form; this module gives the
user's browsers the same form, worked out here from two whole outlines:

- an element whose ref and whole subtree read as before is one line,
  ``- ref=e5 [unchanged]``;
- an element that is new or whose own line changed starts with
  ``<changed>``;
- an element whose own line is the same but something inside it changed is
  shown, so the changed lines keep their place in the page.

Removed elements are not listed, as in Playwright's form: their refs no
longer answer. The whole outline is returned instead when there is no earlier
one, when the address changed, or when the changes would not be shorter.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_BLOCK = re.compile(r"((?:- Page Snapshot:|### Snapshot)\n```yaml\n)(.*?)(\n```)", re.S)
_REF = re.compile(r"\[ref=(\w+)\]")
# The changes are used only while they are at most this share of the whole outline.
_SHORTER = 0.7


@dataclass
class _Node:
    line: str
    depth: int
    children: list["_Node"] = field(default_factory=list)

    @property
    def ref(self) -> str:
        match = _REF.search(self.line)
        return match.group(1) if match else ""

    def text(self) -> str:
        return "\n".join([self.line, *(child.text() for child in self.children)])


def _parse(outline: str) -> list[_Node]:
    """The outline's lines as a tree by their indentation; a line that is not an item continues the one before."""
    roots: list[_Node] = []
    stack: list[_Node] = []
    for raw in outline.split("\n"):
        stripped = raw.lstrip(" ")
        depth = (len(raw) - len(stripped)) // 2
        if not stripped.startswith("- ") and stack:
            stack[-1].line += "\n" + raw
            continue
        node = _Node(raw, depth)
        while stack and stack[-1].depth >= depth:
            stack.pop()
        (stack[-1].children if stack else roots).append(node)
        stack.append(node)
    return roots


def _seen(roots: list[_Node]) -> tuple[dict[str, str], dict[str, str]]:
    """Each ref's whole subtree and its own line, as last seen."""
    subtrees: dict[str, str] = {}
    lines: dict[str, str] = {}

    def walk(node: _Node) -> None:
        if node.ref:
            subtrees[node.ref] = node.text()
            lines[node.ref] = node.line.strip()
        for child in node.children:
            walk(child)
    for root in roots:
        walk(root)
    return subtrees, lines


def _render(node: _Node, subtrees: dict[str, str], lines: dict[str, str], out: list[str]) -> None:
    indent = "  " * node.depth
    ref = node.ref
    if ref and subtrees.get(ref) == node.text():
        out.append(f"{indent}- ref={ref} [unchanged]")
        return
    own = node.line.strip()
    changed = not ref or lines.get(ref) != own
    if changed and ref:
        out.append(f"{indent}- <changed> {own[2:]}")
    else:
        out.append(node.line)
    if changed and not ref:
        # An element without a ref (a link's /url, a text line) is shown with all it holds.
        out.extend(child.text() for child in node.children)
        return
    for child in node.children:
        _render(child, subtrees, lines, out)


def changes(previous: str, current: str) -> str | None:
    """``current`` as what changed since ``previous``; ``None`` when the whole outline should be shown."""
    if not previous:
        return None
    if previous == current:
        return ""
    subtrees, lines = _seen(_parse(previous))
    out: list[str] = []
    for root in _parse(current):
        _render(root, subtrees, lines, out)
    text = "\n".join(out)
    if len(text) > len(current) * _SHORTER:
        return None
    return text


def outline(text: str) -> str | None:
    """The page outline a step's answer carries, else ``None``."""
    match = _BLOCK.search(text)
    return match.group(2) if match else None


def replace(text: str, shown: str) -> str:
    """``text`` with its outline block replaced by ``shown`` under the changes heading."""
    def put(match: re.Match) -> str:
        return f"- Page changes since you last saw it ([unchanged] stands for parts you have seen):\n```yaml\n{shown or '(nothing on the page changed)'}{match.group(3)}"
    return _BLOCK.sub(put, text, count=1)


__all__ = ["changes", "outline", "replace"]
