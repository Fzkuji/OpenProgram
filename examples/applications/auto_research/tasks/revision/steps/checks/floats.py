"""Author preferences for figures and tables."""

import re

from ...rules import latex as latex_rules
from ...rules import writing
from ..prepare.source import body, floats, main_body
from .base import finding


def placement(paper) -> list[dict]:
    """Floats in the main body sit at the top of the page. The appendix is free."""
    found = []
    for item in floats(main_body(paper.draft_flat)):
        option = (item["placement"] or "").replace(" ", "")
        if option not in latex_rules.TOP_PLACEMENTS:
            name = item["label"] or item["kind"]
            found.append(finding("FAIL", "placement", f"{name} uses [{option or 'default'}]; figures and tables go at the top ([t])."))
    return found


def caption_content(paper) -> list[dict]:
    """Captions name what is shown: no numbers, model names or pointers to other parts."""
    found = []
    for item in floats(paper.draft_flat):
        text = re.sub(r"\\(?:ref|label|cite[pt]?)\{[^}]*\}|\\[a-zA-Z]+\*?", " ", item["caption"])
        text = re.sub(r"^\s*\([a-z]\)\s*", "", text)
        name = item["label"] or item["kind"]
        if re.search(r"\d", text):
            found.append(finding("WARN", "caption-numbers", f"{name}: caption carries numbers; state them in the text: {text[:80]}…"))
        models = [m for m in writing.CAPTION_MODEL_NAMES if re.search(r"\b" + re.escape(m) + r"\b", text)]
        if models:
            found.append(finding("WARN", "caption-model", f"{name}: caption names a model ({', '.join(models)}); name the role instead."))
        pointers = [p for p in writing.CAPTION_POINTERS if p.lower() in text.lower()]
        if pointers:
            found.append(finding("WARN", "caption-content", f"{name}: caption points elsewhere ({', '.join(pointers)}); captions stand alone."))
    return found


def caption_position(paper) -> list[dict]:
    """Table captions above the table, figure captions below the figure."""
    found = []
    for m in re.finditer(r"\\begin\{(table|figure)\*?\}(.*?)\\end\{\1\*?\}", body(paper.draft_flat), re.S):
        kind, block = m.group(1), m.group(2)
        label = (re.findall(r"\\label\{([^}]+)\}", block) or [kind])[0]
        cap = block.find("\\caption")
        content = re.search(r"\\begin\{tabular|\\includegraphics|\\input|\\begin\{tikzpicture|\\resizebox", block)
        if cap < 0 or not content:
            continue
        if kind == "table" and cap > content.start():
            found.append(finding("FAIL", "caption-position", f"{label}: table caption goes above the table"))
        if kind == "figure" and cap < content.start():
            found.append(finding("FAIL", "caption-position", f"{label}: figure caption goes below the figure"))
    return found


def removed(paper) -> list[dict]:
    """Original figures and tables stay unless the author approved removing them."""
    found = []
    draft = floats(paper.draft_flat)
    draft_labels = {f["label"] for f in draft}
    draft_graphics = {g for f in draft for g in f["graphics"]}
    for item in floats(paper.base_flat):
        gone = [g for g in item["graphics"] if g not in draft_graphics]
        name = item["label"] or ", ".join(item["graphics"]) or item["kind"]
        if name in paper.approved_removals:
            continue
        if item["label"] and item["label"] not in draft_labels:
            found.append(finding("FAIL", "removed", f"Original {item['kind']} {name} was removed."))
        elif gone:
            found.append(finding("FAIL", "removed", f"Original graphics removed from {name}: {', '.join(gone)}"))
    return found


def tables(paper) -> list[dict]:
    """Keep the default table font size."""
    found = []
    for m in re.finditer(r"\\begin\{table\*?\}.*?\\end\{table\*?\}", body(paper.draft_flat), re.S):
        block = m.group(0)
        label = (re.findall(r"\\label\{([^}]+)\}", block) or ["table"])[0]
        for size in re.findall(r"\\(small|footnotesize|scriptsize|tiny)\b", block):
            found.append(finding("WARN", "table-font", f"{label}: \\{size} changes the table font size"))
    return found


CHECKS = [placement, caption_content, caption_position, removed, tables]
