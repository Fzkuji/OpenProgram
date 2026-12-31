"""Author preferences, public writing guidance and project configuration."""

CHAT = "Author's requirements"
IAB = "IAB camera-ready email"
PROJECT = "Paper configuration"
GUIDES = "Writing guides"

PHASES = [
    ("1. Process: plan, draft, check, write in", [
        (CHAT, "-", "Plan card (purpose, evidence, limits) approved before a section is written", "built-in",
         "auto_research blocks paper_check of a section without an approved card; the reviewer reads each paragraph against it."),
        (CHAT, "-", "Plans and claims are shown to the author in Chinese", "built-in",
         "auto_research's next-step instructions require it."),
        (CHAT, "-", "Changes are made in a draft copy and shown as a red/green PDF", "auto", ("diff",)),
        (CHAT, "-", "Fixes that are checked and correct are written in and committed without asking", "built-in",
         "Author's rule of 2026-10-31; run.json records every stage of the check."),
    ]),
    ("2. Integrity: sources, numbers, references", [
        (CHAT, "-", "Review new results against the evidence", "auto", ("numbers",)),
        (PROJECT, "-", "Citations resolve to bibliography entries", "auto", ("cite-keys",)),
    ]),
    ("3. Structure: what each part must say", [
        (CHAT, "-", "Preserve motivation and organize related work by problem", "review", (37,)),
        (CHAT, "-", "Method subsections open with the challenge and its motivation, citing one or two works", "review", (34,)),
        (CHAT, "-", "Each result paragraph runs why, setup, finding, meaning, limits; figures cited in passing",
         "review", (33,)),
        (CHAT, "-", "Results discuss results; one figure per paragraph; no filler", "review", (5, 7, 8, 11)),
        (CHAT, "-", "The text follows the approved plan card of its section", "review", (31,)),
        (CHAT, "-", "No groupings, framing or qualifiers the evidence does not contain", "review", (32,)),
        (CHAT, "-", "The paper's own writing rules (writing_rules in workflow/rules.json)", "review", (35,)),
    ]),
    ("4. Wording: the author's sentence rules", [
        (CHAT, "-", "Do not open with \"Table X reports\" or \"Figure X shows\"", "auto", ("opening",)),
        (CHAT, "-", "Point first; plain words; short sentences", "review", (1, 2, 3)),
        (CHAT, "-", "Short sentences; at most two commas", "auto", ("commas",)),
        (CHAT, "-", "No whether, although, despite, rather than, instead of", "auto", ("wording", "opener")),
        (CHAT, "-", "No contrasts, colons or dashes to explain", "review", (12,)),
        (CHAT, "-", "Say what the method does, not what it is not (\"we do not use X\")", "auto", ("negation",)),
        (CHAT, "-", "Rejected terms: branches, 359, 99%, version; preferred: iteration, base model", "auto",
         ("term", "term-preferred")),
        (CHAT, "-", "No SOTA", "auto", ("sota",)),
        (CHAT, "-", "Bold only key words", "auto", ("bold",)),
        (CHAT, "-", "At most four \\paragraph headings per section", "auto", ("paragraph-count",)),
    ]),
    ("5. Expression: public writing guides", [
        (GUIDES, "-", "No words that models overuse (delve, pivotal, showcase, crucial, ...)", "auto", ("ai-words",)),
        (GUIDES, "-", "No significance hype (paves the way, sheds light on, bridges the gap)", "auto", ("hype",)),
        (GUIDES, "-", "No empty intensifiers or vague hedges (very, extensive experiments, somewhat)", "auto", ("intensifier",)),
        (GUIDES, "-", "No boilerplate emphasis or filler (it is worth noting, in order to)", "auto", ("boilerplate",)),
        (GUIDES, "-", "Plain copulas: is, are, has instead of serves as, stands as", "auto", ("copula",)),
        (GUIDES, "-", "Action in the verb, not in a nominalization", "auto", ("nominalization",)),
        (GUIDES, "-", "Verbs no stronger than the evidence (prove, guarantee, significantly)", "auto", ("overclaim",)),
        (GUIDES, "-", "No generic opening (In recent years, With the rapid development)", "auto", ("formulaic-opener",)),
        (GUIDES, "-", "\"This\" followed by a noun", "auto", ("vague-this",)),
        (GUIDES, "-", "Sentences of at most 30 words", "auto", ("long-sentence",)),
        (GUIDES, "-", "No chains of Moreover/Furthermore; no three sentences with the same opening", "auto",
         ("connectives", "repeated-opener")),
        (GUIDES, "-", "Subject near verb; known context first, new information last", "review", (21,)),
        (GUIDES, "-", "Action in verbs; one term per concept", "review", (22, 23)),
        (GUIDES, "-", "Claim strength matches evidence; calibrated hedges only", "review", (24, 30)),
        (GUIDES, "-", "Sentences connect; paragraphs support the section claim", "review", (25,)),
        (GUIDES, "-", "Specific opening sentences and contributions", "review", (26, 27)),
        (GUIDES, "-", "Bold labels state the point; captions stand alone", "review", (28, 29)),
    ]),
    ("6. Figures and tables", [
        (CHAT, "-", "Original figures and content are not deleted", "auto", ("removed", "deleted")),
        (CHAT, "-", "Figures and tables at the top of the page", "auto", ("placement",)),
        (CHAT, "-", "Figures in their natural form: no bar chart where a table exists, continuous iteration data "
                    "not binned, subfigure letters via LaTeX, legend markers of one size", "manual",
         "Look at every figure in draft.pdf."),
        (CHAT, "-", "No custom font size inside tables", "auto", ("table-font",)),
        (CHAT, "-", "All models in one table; no model names or marks after method names; numeric columns "
                    "centered; headers capitalized and bold", "manual", "Look at every table in draft.pdf."),
        (CHAT, "-", "Table caption above, figure caption below", "auto", ("caption-position",)),
        (CHAT, "-", "Captions carry no numbers, model names or pointers to other parts", "auto",
         ("caption-numbers", "caption-model", "caption-content")),
    ]),
    ("7. LaTeX form", [
        (CHAT, "-", "No placeholders, TBD, red notes or guessed content", "auto", ("placeholder",)),
        (CHAT, "-", "Last line of paragraphs, list items and captions longer than half a line", "auto", ("last-line",)),
        (CHAT, "-", "No overfull lines or broken references", "auto", ("overfull", "references")),
    ]),
    ("8. Layout and submission", [
        (PROJECT, "-", "Compile all configured documents", "auto", ("build", "appendix-build")),
        (IAB, "-", "Main text at most five pages", "auto", ("pages",)),
        (IAB, "-", "Camera-ready style, workshop title, no line numbers", "auto", ("format",)),
        (IAB, "-", "Agent Behavior Analysis section kept", "auto", ("format",)),
        (IAB, "-", "All authors and affiliations", "auto", ("authors",)),
    ]),
]

# One row per item: (phase, source, number, requirement, how, detail), in checking order.
CHECKLIST = [(phase, *row) for phase, rows in PHASES for row in rows]

# A phase is named by its number: "4" is "4. Wording: the author's sentence rules".
PHASE_IDS = {name.split(".", 1)[0]: name for name, _ in PHASES}


def select(phases: str = "") -> list[tuple]:
    """The checklist rows of the chosen phases ("3,4" or empty for all), in checking order."""
    chosen = [p.strip() for p in phases.split(",") if p.strip()]
    unknown = [p for p in chosen if p not in PHASE_IDS]
    if unknown:
        raise ValueError(f"unknown phase {', '.join(unknown)}; phases are " +
                         "; ".join(PHASE_IDS.values()))
    names = {PHASE_IDS[p] for p in chosen} or set(PHASE_IDS.values())
    return [row for row in CHECKLIST if row[0] in names]


def checks_of(rows) -> set[str]:
    """The deterministic check names the rows read."""
    return {name for row in rows if row[4] == "auto" for name in row[5]}


def rules_of(rows) -> set[int]:
    """The writing rule numbers the rows send to the reviewer."""
    return {n for row in rows if row[4] == "review" for n in row[5]}
