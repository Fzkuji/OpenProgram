"""A paper as a dependency graph of passages, and the context/answer pairs PESTO's
fixed rules select from it. Plain code, no model calls.

The roles and the rules are those of PESTO (arXiv 2612.15445, section 3.2 and appendix
"Constructing question-answer pairs from paper graphs"). The paper names the rules and
their query types but prints no code; where it leaves the roles of a rule open, the
choice is the one its worked examples show (noted at RULES).
"""

import re

from auto_research.tasks.deepread import structure
from auto_research.tasks.deepread.source import get_work

ROLES = ("background", "prior_work", "motivation", "problem_statement", "gap", "key_insight", "hypothesis",
         "contribution_summary", "method_overview", "method_detail", "experiment_setup", "experiment_result",
         "analysis", "limitation", "future_direction")
OPERATIONS = {
    "direction_to_idea": "研究方向 → 想法",
    "literature_to_gap": "已有工作 → 空白",
    "gap_to_method": "问题或空白 → 方法",
    "method_to_experiments": "方法 → 实验",
    "results_to_analysis": "结果 → 分析",
    "method_to_critique": "方法 → 批评",
    "critique_to_fix": "批评 → 改进",
    "mixed_context": "跨阶段",
}
TABLE = re.compile(r"\\begin\{((?:wrap|sideways)?table)(\*?)\}(.*?)\\end\{\1\2\}", re.S)
MAX_TABLE = 6_000


def read_paper(work: str, out, notes: list[str]) -> dict:
    """The work as {id, url, title, blocks}: its paragraphs, captions and display
    equations in reading order, each {id, section, text}. Table rows follow their caption.
    blocks is empty when nothing could be read."""
    got = get_work(work, out, notes)
    paper = {"id": got.get("id") or work, "url": got.get("url", ""), "title": "", "blocks": []}
    if not got["kind"]:
        return paper
    doc = structure.document(got)
    paper["title"] = doc["title"] or venue_title(got.get("tex", ""))
    names = {s["id"]: f"{s['number']} {s['title']}".strip() for s in doc["sections"]}
    items = {p["id"]: p for p in doc["paragraphs"]} | {d["id"]: d for d in doc["displays"]}
    rows = table_rows(got.get("tex", "")) if got["kind"] == "latex" else {}
    if got["kind"] == "pdf":
        notes.append("read from the PDF: equations are not available and tables may be scrambled")
    for key in doc.get("order") or list(items):
        item = items[key]
        text = item.get("text") or item.get("latex", "")
        number = re.match(r"Table (\d+):", text) if item.get("kind") == "caption" else None
        if number and rows.get(number.group(1)):
            text += "\n" + rows[number.group(1)]
        paper["blocks"].append({"id": key, "section": names.get(item["section"], ""), "text": text})
    return paper


def venue_title(tex: str) -> str:
    """The title of a template with its own command for it, such as ICML's \\icmltitle."""
    m = re.search(r"\\[a-z]+title\*?\s*(?=\{)", tex)
    return structure.plain(structure.expand(structure.group(tex, m.end())[0], structure.macros(tex))) if m else ""


def table_rows(tex: str) -> dict[str, str]:
    """The source rows of each captioned table, by the number LaTeX gives it."""
    out, n = {}, 0
    for m in TABLE.finditer(structure.body_of(tex)):
        if "\\caption" not in m.group(3):
            continue
        n += 1
        body = re.search(r"\\begin\{(tabular[x*]?|tabulary)\}(.*?)\\end\{\1\}", m.group(3), re.S)
        if body:
            text = re.sub(r"\\(?:toprule|midrule|bottomrule|hline|cmidrule(?:\([^)]*\))?\{[^}]*\})", " ", body.group(2))
            out[str(n)] = " ".join(text.split())[:MAX_TABLE]
    return out


def shown(blocks: list[dict]) -> list[dict]:
    """The blocks grouped by section, as the models read them."""
    out: list[dict] = []
    for b in blocks:
        if not out or out[-1]["section"] != b["section"]:
            out.append({"section": b["section"], "blocks": []})
        out[-1]["blocks"].append({"id": b["id"], "text": b["text"]})
    return out


def build(reply: dict, blocks: list[dict]) -> tuple[list[dict], list[str]]:
    """The mapper's nodes as a DAG over the paper's passages, and what was repaired.
    A block belongs to the first node naming it; unknown blocks, empty nodes, dependencies
    on unknown nodes and dependencies closing a cycle are dropped."""
    known = {b["id"]: b for b in blocks}
    place = {b["id"]: i for i, b in enumerate(blocks)}
    nodes, taken, renamed, notes = [], set(), {}, []
    for raw in reply["nodes"]:
        ids = [i for i in dict.fromkeys(raw["blocks"]) if i in known and i not in taken]
        if not ids or raw["id"] in renamed:
            notes.append(f"node {raw['id']} holds no passage of its own and was dropped")
            continue
        taken.update(ids)
        ids.sort(key=place.get)
        renamed[raw["id"]] = f"c{len(nodes) + 1:02d}"
        nodes.append({"id": renamed[raw["id"]], "role": raw["role"], "summary": raw["summary"].strip(), "blocks": ids,
                      "text": "\n\n".join(known[i]["text"] for i in ids), "raw": raw["depends_on"]})
    parents: dict[str, list[str]] = {n["id"]: [] for n in nodes}
    lost = cycles = 0
    for n in nodes:
        for dep in dict.fromkeys(n.pop("raw")):
            p = renamed.get(dep)
            if p is None or p == n["id"]:
                lost += 1
            elif reaches(parents, p, n["id"]):
                cycles += 1
            else:
                parents[n["id"]].append(p)
        n["depends_on"] = parents[n["id"]]
    left = [b["id"] for b in blocks if b["id"] not in taken]
    if lost:
        notes.append(f"{lost} dependencies named an unknown passage and were dropped")
    if cycles:
        notes.append(f"{cycles} dependencies closed a cycle and were dropped")
    if left:
        notes.append(f"{len(left)} passages are in no node: {', '.join(left[:20])}")
    return nodes, notes


def reaches(parents: dict[str, list[str]], start: str, goal: str) -> bool:
    """Whether goal is start or one of its ancestors."""
    todo, seen = [start], set()
    while todo:
        n = todo.pop()
        if n == goal:
            return True
        if n not in seen:
            seen.add(n)
            todo += parents[n]
    return False


# The roles of each rule. "idea" is the method overview with the key insight, as in the
# Flow Matching example (motivation -> method overview); critique_to_fix takes limitations
# with the method as context and future directions as answer, as in the miniCTX example.
DIRECTION = ("problem_statement", "motivation")
IDEA = ("key_insight", "method_overview")
METHOD = ("method_overview", "method_detail")


def pairs(nodes: list[dict]) -> list[dict]:
    """Every (context, answer) pair the rules select, in the rules' order: {id, operation,
    rule, context, answer}. No sampling; a pair with an empty side is not emitted, and the
    same selection is emitted once per operation."""
    found: list[dict] = []

    def of(*roles):
        return [n["id"] for n in nodes if n["role"] in roles]
    role = {n["id"]: n["role"] for n in nodes}

    def add(operation, rule, context, answer):
        context = [c for c in context if c not in answer]
        key = (operation, tuple(context), tuple(answer))
        if context and answer and all((p["operation"], tuple(p["context"]), tuple(p["answer"])) != key for p in found):
            found.append({"id": f"p{len(found) + 1:03d}", "operation": operation, "rule": rule,
                          "context": context, "answer": list(answer)})

    def parents(node, *roles):
        return [p for p in node["depends_on"] if role[p] in roles]

    def children(nid, *roles):
        return [n["id"] for n in nodes if nid in n["depends_on"] and n["role"] in roles]

    add("direction_to_idea", "paper", of(*DIRECTION), of(*IDEA))
    # literature to gap: each gap with its prior-work parents; all prior work when no local pair exists
    local = [(parents(n, "prior_work"), [n["id"]]) for n in nodes if n["role"] == "gap"]
    if any(c for c, _ in local):
        for context, answer in local:
            add("literature_to_gap", "local", context, answer)
    else:
        add("literature_to_gap", "fallback", of("prior_work"), of("gap"))
    # problem or gap to method: the overview, and each component when the paper has several
    add("gap_to_method", "paper", of(*DIRECTION, "gap"), of("method_overview") or of("method_detail"))
    details = of("method_detail")
    if len(details) > 1:
        for d in details:
            add("gap_to_method", "component", of(*DIRECTION, "gap", "method_overview"), [d])
    # method to experiments: the whole design, and each setup with the results that depend on it
    add("method_to_experiments", "paper", of(*METHOD), of("experiment_setup", "experiment_result"))
    for s in of("experiment_setup"):
        add("method_to_experiments", "local", [s], children(s, "experiment_result"))
    # results to analysis: each analysis with its result parents, else with every result
    for n in nodes:
        if n["role"] == "analysis":
            own = parents(n, "experiment_result")
            add("results_to_analysis", "local" if own else "fallback", own or of("experiment_result"), [n["id"]])
    add("method_to_critique", "paper", of(*METHOD), of("limitation"))
    add("critique_to_fix", "paper", of("limitation", *METHOD), of("future_direction"))
    # mixed context: the four cross-stage rules
    background = set(of("background"))
    add("mixed_context", "background to method detail", of("background"),
        [n["id"] for n in nodes if n["role"] == "method_detail" and background & set(n["depends_on"])])
    for h in of("hypothesis"):
        add("mixed_context", "hypothesis to result", [h], children(h, "experiment_result"))
    add("mixed_context", "results to limitations and future directions", of("experiment_result"),
        of("limitation", "future_direction"))
    add("mixed_context", "direction or gap to contribution", of(*DIRECTION, "gap"), of("contribution_summary"))
    return found


def spread(found: list[dict], count: int) -> list[dict]:
    """The first count pairs taking one of each operation in turn; all of them when count is 0."""
    if not count or len(found) <= count:
        return found
    queues = [[p for p in found if p["operation"] == op] for op in OPERATIONS]
    out: list[dict] = []
    while len(out) < count:
        for q in queues:
            if q and len(out) < count:
                out.append(q.pop(0))
    return sorted(out, key=lambda p: p["id"])


__all__ = ["OPERATIONS", "ROLES", "build", "pairs", "read_paper", "shown", "spread"]
