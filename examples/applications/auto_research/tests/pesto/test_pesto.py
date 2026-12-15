"""paper_decisions and paper_extension with an in-memory paper and scripted roles."""

import json
import subprocess
from pathlib import Path

import pytest

from openprogram import script_roles

from auto_research.tasks.pesto import decisions, extension, graph

TEX = r"""\documentclass{article}
\title{Sparse Probes}
\begin{document}
\begin{abstract}
We study sparse probes on frozen features and report lower loss.
\end{abstract}
\section{Introduction}
Earlier probes use a dense linear layer over all features \cite{a}.

Dense probes overfit when the features are redundant.

\section{Method}
We add a group penalty to the probe weights, as below.
\begin{equation}
L = \ell + \lambda \|w\|_{2,1}
\end{equation}
The penalty is annealed over the first ten epochs.

\section{Experiments}
We train on ten seeds with a fixed feature extractor.
\begin{table}
\caption{Validation loss of each probe.}
\begin{tabular}{lr}
\toprule
dense & 0.50 \\
sparse & 0.40 \\
\bottomrule
\end{tabular}
\end{table}

The gain comes from dropping redundant feature groups.

Our study covers only linear probes on one dataset.
\end{document}
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "train.py").write_text("lr = 0.1\nprint(lr)\n")
    (repo / "evaluate.py").write_text("SECRET = 'grader'\n")
    monkeypatch.setattr(graph, "get_work", lambda work, out, notes: {
        "kind": "latex", "files": {"main.tex": TEX}, "main": "main.tex", "tex": TEX, "id": work,
        "url": f"https://arxiv.org/abs/{work}"})
    monkeypatch.setattr(decisions, "WORKERS", 1)
    return repo


def test_icml_title_is_read():
    assert graph.venue_title(r"\icmltitlerunning{Short} \icmltitle{A \textbf{Long} Title}") == "A Long Title"
    assert graph.venue_title("no title here") == ""


def node(nid, role, blocks, deps=()):
    return {"id": nid, "role": role, "summary": f"{nid} summary", "blocks": blocks, "depends_on": list(deps)}


def mini_graph(blocks):
    """The mapper's reply for TEX, found by text so that it does not depend on block numbers."""
    def at(text):
        return next(b["id"] for b in blocks if text in b["text"])
    return {"nodes": [
        node("sum", "contribution_summary", [at("We study sparse probes")]),
        node("prior", "prior_work", [at("Earlier probes")]),
        node("gap", "gap", [at("Dense probes overfit")], ["prior", "ghost"]),
        node("over", "method_overview", [at("group penalty"), at("lambda")], ["gap"]),
        node("detail", "method_detail", [at("annealed")], ["over"]),
        node("setup", "experiment_setup", [at("ten seeds")], ["detail"]),
        node("result", "experiment_result", [at("Table 1")], ["setup"]),
        node("why", "analysis", [at("redundant feature groups")], ["result"]),
        node("limit", "limitation", [at("only linear probes")], ["why"]),
    ]}


def blocks_of():
    return graph.read_paper("2401.00001", None, [])["blocks"]


def test_paper_is_read_in_order_with_equations_and_table_rows(project):
    blocks = blocks_of()
    texts = [b["text"] for b in blocks]
    assert any("lambda" in t for t in texts)
    table = next(t for t in texts if t.startswith("Table 1:"))
    assert "sparse & 0.40" in table and "toprule" not in table
    assert blocks[0]["section"] == "Abstract" and blocks[-1]["section"] == "3 Experiments"


def test_graph_is_repaired_into_a_dag(project):
    blocks = blocks_of()
    reply = mini_graph(blocks)
    reply["nodes"][1]["depends_on"] = ["why"]                      # closes a cycle prior -> ... -> why
    reply["nodes"].append(node("again", "gap", reply["nodes"][0]["blocks"]))    # a block already taken
    nodes, notes = graph.build(reply, blocks)
    assert [n["id"] for n in nodes] == [f"c{i:02d}" for i in range(1, 10)]
    assert nodes[1]["depends_on"] == ["c08"] and nodes[2]["depends_on"] == ["c02"]
    assert nodes[7]["depends_on"] == []                            # the edge that closed the cycle is gone
    assert any("cycle" in n for n in notes) and any("unknown passage" in n for n in notes)
    assert any(n.startswith("node again") for n in notes)


def plain(nid, role, deps=()):
    return {"id": nid, "role": role, "depends_on": list(deps), "summary": "", "text": ""}


def selected(nodes, operation):
    return [(p["context"], p["answer"]) for p in graph.pairs(nodes) if p["operation"] == operation]


def test_rules_select_local_pairs_and_fall_back():
    nodes = [plain("m", "motivation"), plain("w1", "prior_work"), plain("w2", "prior_work"), plain("g1", "gap", ["w1"]),
             plain("g2", "gap"), plain("b", "background"), plain("o", "method_overview", ["g1"]),
             plain("d1", "method_detail", ["o", "b"]), plain("d2", "method_detail", ["o"]), plain("h", "hypothesis"),
             plain("s1", "experiment_setup"), plain("s2", "experiment_setup"),
             plain("r1", "experiment_result", ["s1", "h"]), plain("r2", "experiment_result", ["s1"]),
             plain("a1", "analysis", ["r1"]), plain("a2", "analysis"), plain("l", "limitation"),
             plain("f", "future_direction"), plain("c", "contribution_summary")]
    assert selected(nodes, "direction_to_idea") == [(["m"], ["o"])]
    assert selected(nodes, "literature_to_gap") == [(["w1"], ["g1"])]
    assert selected(nodes, "gap_to_method") == [(["m", "g1", "g2"], ["o"]), (["m", "g1", "g2", "o"], ["d1"]),
                                                (["m", "g1", "g2", "o"], ["d2"])]
    assert selected(nodes, "method_to_experiments") == [(["o", "d1", "d2"], ["s1", "s2", "r1", "r2"]),
                                                        (["s1"], ["r1", "r2"])]
    assert selected(nodes, "results_to_analysis") == [(["r1"], ["a1"]), (["r1", "r2"], ["a2"])]
    assert selected(nodes, "method_to_critique") == [(["o", "d1", "d2"], ["l"])]
    assert selected(nodes, "critique_to_fix") == [(["o", "d1", "d2", "l"], ["f"])]
    assert selected(nodes, "mixed_context") == [(["b"], ["d1"]), (["h"], ["r1"]), (["r1", "r2"], ["l", "f"]),
                                                (["m", "g1", "g2"], ["c"])]
    without = [{**n, "depends_on": []} for n in nodes]
    assert selected(without, "literature_to_gap") == [(["w1", "w2"], ["g1", "g2"])]
    ops = [p["operation"] for p in graph.spread(graph.pairs(nodes), 8)]
    assert sorted(ops) == sorted(graph.OPERATIONS)                 # one of each kind before a second of any


QA = {"question": "Which limits remain when a dense probe reads redundant features?",
      "reference_answer": ["The dense probe overfits.", "The features are redundant."]}
RUBRIC = {"criteria": [{"aspect": "key idea", "criterion": f"Does the response state point number {i} clearly?"}
                       for i in range(1, 11)]}


def marks(ids, passed):
    return {"verdicts": [{"id": i, "satisfied": i in passed} for i in ids]}


IDS = [f"r{i}" for i in range(1, 11)]


def test_decisions_refine_the_rubric_and_score_the_panel(project, monkeypatch):
    # The scripted replies are handed out in call order.
    monkeypatch.setattr(decisions, "together", lambda jobs: [fn(*args) for fn, args in jobs])
    refined = {"criteria": [
        {"id": "r1", "action": "revise", "criterion": "Does the response name overfitting on redundant features?"},
        {"id": "r3", "action": "keep", "criterion": "Does the response state point number 3 clearly?"},
        {"id": "r4", "action": "revise", "criterion": "Does the response go beyond what response 2 said?"}]}
    with script_roles({
        decisions.mapper: [mini_graph(blocks_of())], decisions.writer: [QA], decisions.rubric_writer: [RUBRIC],
        decisions.answerer: ["Overfitting.", "Cost."],
        # r1 passes for both, r2 tells them apart, r3 to r10 fail for both
        decisions.judge: [marks(IDS, {"r1", "r2"}), marks(IDS, {"r1"}), marks(["r1"], {"r1"}), marks(["r1"], set())],
        decisions.refiner: [refined],
    }) as calls:
        result = json.loads(decisions.paper_decisions(str(project), "2401.00001", panel="x:big, x:small", count="1"))
    assert result["status"] == "PASS_WITH_NOTES" and result["worked_out"] == 1 and result["pairs"] > 1
    assert result["scores"]["x:big"]["all"] == 0.2 and result["scores"]["x:small"]["all"] == 0.0
    question = json.loads(Path(result["questions"]).read_text().splitlines()[0])
    assert question["rubric"][0]["criterion"] == "Does the response name overfitting on redundant features?"
    assert len(question["rubric"]) == 10 and question["context"] and question["answer"]
    assert question["reference_answer"] == "The dense probe overfits.\n\nThe features are redundant."
    answers = json.loads(Path(result["answers"]).read_text())[0]
    assert answers["revised"] == ["r1"] and answers["refused"][0]["id"] == "r4"
    assert answers["answers"][0]["score_first"] == 0.2 and answers["answers"][1]["score_first"] == 0.1
    report = Path(result["report"]).read_text()
    assert "x:big" in report and "（已修订）" in report and "能区分不同回答的条目从 1 条变为 2 条" in report
    refine = calls[decisions.refiner][0].text
    assert "Overfitting." in refine and "x:big" not in refine                              # the refiner does not learn who answered


def test_a_failed_question_is_a_note_and_bad_input_raises(project):
    with script_roles({decisions.mapper: [mini_graph(blocks_of())], decisions.writer: [QA],
                       decisions.rubric_writer: [RUBRIC], decisions.answerer: [""]}):
        result = json.loads(decisions.paper_decisions(str(project), "2401.00001", panel="x:big", count="1"))
    assert result["status"] == "FAIL" and any("was dropped" in n for n in result["notes"])
    for bad in ({"count": "0"}, {"count": "some"}, {"panel": "a,b,c,d,e,f"}):
        with pytest.raises(ValueError):
            decisions.paper_decisions(str(project), "2401.00001", **bad)


def candidates(stage, **extra):
    return {"candidates": [{"title": f"{stage} {i}", "proposal": f"{stage} proposal number {i} in detail",
                            "rationale": f"because of reason {i}", **extra} for i in range(1, 17)]}


CRITERIA = [{"metric": "accuracy", "better": "higher", "margin": 0.02, "why": "the claim"},
            {"metric": "loss", "better": "lower", "margin": -0.01, "why": "must not get worse"}]


def choice(n):
    return {"number": n, "reason": "最有依据"}


def fill(path, base, ours):
    data = json.loads(Path(path).read_text())
    data["baseline"], data["extension"] = base, ours
    Path(path).write_text(json.dumps(data))


def test_extension_goes_from_plan_to_revision_to_final(project):
    def run(**kw):
        return json.loads(extension.paper_extension(str(project), "arXiv:2401.00001", **kw))
    plan = [candidates(s) for s in ("gap", "idea", "method")] + [candidates("experiments", criteria=CRITERIA)]
    with script_roles({extension.advisor: plan, extension.selector: [choice(n) for n in (3, 1, 16, 2)]}) as calls:
        first = run(advisor_model="x:pesto")
    assert first["status"] == "PASS_WITH_NOTES"
    assert first["decisions"] == {"gap": "gap 3", "idea": "idea 1", "method": "method 16", "experiments": "experiments 2"}
    folder = project / "workflow" / "extensions" / "2401.00001" / "t1"
    assert Path(first["trajectory"]) == folder and first["fill"] == str(folder / "results_1.json")
    asked = [c.text for c in calls[extension.advisor]]
    seen = asked[0]
    assert "lr = 0.1" in seen and "SECRET" not in seen and "Reserved evaluation code" in seen
    assert "gap 3" in asked[1] and "gap 4" not in asked[1]            # only the chosen gap goes on
    report = Path(first["report"]).read_text()
    assert "比基线提高至少 0.02" in report and "比基线上升不超过 0.01" in report

    with script_roles({}):                                         # no numbers yet: no model is asked
        waiting = run()
    assert waiting["status"] == "BLOCKED" and any("extension.accuracy" in n for n in waiting["notes"])

    fill(folder / "results_1.json", {"accuracy": 0.80, "loss": 0.50}, {"accuracy": 0.83, "loss": 0.60})
    with script_roles({extension.advisor: [candidates("revision", revision="clip the factor to five")],
                       extension.selector: [choice(5)]}):
        second = run()
    assert second["status"] == "PASS_WITH_NOTES" and second["fill"] == str(folder / "results_2.json")
    assert "x:pesto" in str(json.loads(Path(second["run"]).read_text())["roles"])    # the first run's advisor goes on
    assert json.loads((folder / "results_2.json").read_text())["baseline"] == {"accuracy": 0.80, "loss": 0.50}
    assert "| loss | 0.5 | 0.6 | -0.1 | 否 |" in Path(second["report"]).read_text()

    fill(folder / "results_2.json", {"accuracy": 0.80, "loss": 0.50}, {"accuracy": 0.82, "loss": 0.51})
    with script_roles({extension.advisor: [candidates("final")], extension.selector: [choice(1)]}):
        last = run()
    assert last["status"] == "PASS" and last["fill"] == ""
    assert extension.current(project, "2401.00001v2")[0].name == "t2"


def test_interrupted_plan_goes_on_and_missed_criteria_fail(project):
    with script_roles({extension.advisor: [candidates("gap")], extension.selector: [choice(1)]}):
        with pytest.raises(Exception):  # noqa: B017  the script ends after the first decision
            extension.paper_extension(str(project), "2401.00001")
    with script_roles({extension.advisor: [candidates("idea"), candidates("method"),
                                           candidates("experiments", criteria=CRITERIA)],
                       extension.selector: [choice(1)] * 3}):
        result = json.loads(extension.paper_extension(str(project), "2401.00001"))
    assert list(result["decisions"]) == ["gap", "idea", "method", "experiments"]
    folder = Path(result["trajectory"])
    state = json.loads((folder / "trajectory.json").read_text())
    rows = extension.judged(state, {"baseline": {"accuracy": 0.8, "loss": 0.5},
                                    "extension": {"accuracy": 0.81, "loss": 0.4}})
    assert [r["met"] for r in rows] == [False, True]
    (folder / "results_1.json").write_text("{broken")
    blocked = json.loads(extension.paper_extension(str(project), "2401.00001"))
    assert blocked["status"] == "BLOCKED" and "could not be read" in blocked["notes"][0]


def test_work_ids_share_one_folder():
    assert {extension.slug(w) for w in ("2401.00001", "arXiv:2401.00001v3", "https://arxiv.org/abs/2401.00001")} == {
        "2401.00001"}
    assert extension.slug("https://doi.org/10.1109/cvpr.2016.90") == "10.1109-cvpr.2016.90"
    assert extension.slug("/tmp/My Paper.pdf") == "My-Paper"
