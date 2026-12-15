"""bestpaper_writing with the writer scripted: edits on an existing abstract and
introduction, a draft of a missing introduction, and the skill's checker."""

import json
import subprocess
from pathlib import Path

import pytest

from openprogram import script_roles

from auto_research.tasks.bestpaper import apply_edit
from auto_research.tasks.bestpaper import workflow as wf

ABSTRACT = (r"Video generation has attracted increasing attention in recent years. We present FlowCache, which reuses "
            r"attention keys across denoising steps \cite{ho2020}. It is 2.1$\times$ faster than the baseline on UCF-101 "
            r"while keeping FVD within 3 points.")
INTRO = (r"Diffusion models generate realistic videos \cite{ho2020}. Each frame is denoised for many steps, and every "
         r"step recomputes attention over all tokens, so generation is slow at high resolution and long durations." "\n\n"
         r"We observe that attention keys change little between neighbouring steps. FlowCache stores the keys of one "
         r"step and refreshes only the tokens whose values drift, and it is 2.1$\times$ faster on UCF-101.")
METHOD = (r"FlowCache keeps a cache of keys per layer. At each step it measures the drift of every token and refreshes "
          r"the tokens above a threshold, see Eq.~\ref{eq:drift}.")


def main_tex(intro=True):
    return ("\\documentclass{article}\n\\begin{document}\n\\begin{abstract}\n" + ABSTRACT + "\n\\end{abstract}\n"
            + ("\\section{Introduction}\n" + INTRO + "\n" if intro else "")
            + "\\section{Method}\n" + METHOD + "\n\\end{document}\n")


@pytest.fixture
def paper(tmp_path):
    repo = tmp_path / "paper"
    (repo / "workflow").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "workflow" / "rules.json").write_text(json.dumps({"main_tex": "main.tex"}))
    (repo / "main.tex").write_text(main_tex())
    (repo / "refs.bib").write_text("@inproceedings{ho2020,\n  title={Denoising Diffusion Probabilistic Models},\n}\n")
    (repo / "workflow" / "claims.md").write_text("# Claims\nApproved: yes\n\nC1: FlowCache makes video diffusion "
                                                 "2.1x faster on UCF-101 at the same FVD.\nRQ: RQ1\n")
    (repo / "workflow" / "evidence.csv").write_text("id,claim,statement,source,script\n"
                                                    "E1,C1,2.1x speedup and FVD within 3 points,results/speed.csv,\n")
    return repo


def intake(status="present"):
    return [{"field": "task", "draft": "video generation", "status": status},
            {"field": "insight", "draft": "", "status": "missing"}]


def revision(*edits, questions=("关键漂移阈值是怎么选的？",)):
    return {"paper_type": "L1", "motivation": "cost", "intake": intake(),
            "edits": [dict(zip(("paragraph", "rule", "old", "new", "why"), e)) for e in edits],
            "questions": list(questions)}


def exemplar_words():
    text = wf.exemplar_bank()[0]["text"]
    return " ".join(text.split()[:8])


def run(paper, replies, **kw):
    with script_roles({wf.writer: replies}) as calls:
        out = json.loads(wf.bestpaper_writing(str(paper), **kw))
    return out, calls


def test_revises_abstract_and_introduction_with_exact_edits(paper):
    replies = [
        revision(("A1", "boilerplate", "Video generation has attracted increasing attention in recent years.",
                  "Generating a minute of video still takes an hour on one GPU.", "去掉套话，用具体代价开头。"),
                 ("A1", "results", "while keeping FVD within 3 points", "while keeping FVD within 3 points on 10 sets",
                  "新数字。"),
                 ("A1", "rhythm", "We present FlowCache", "We present FlowCache — a cache", "破折号。"),
                 ("A1", "gap", "text the paper never had", "x", "编造。")),
        revision(("I2", "insight", "We observe that attention keys change little between neighbouring steps.",
                  exemplar_words() + " keys.", "照抄。"),
                 ("I1", "credit", r"Diffusion models generate realistic videos \cite{ho2020}.",
                  "Diffusion models generate realistic videos.", "删引用。"),
                 ("I2", "rhythm", "FlowCache stores the keys of one step",
                  "FlowCache therefore stores the keys of one step", "连接词。")),
    ]
    out, calls = run(paper, replies)
    assert len(calls[wf.writer]) == 2
    ctx = calls[wf.writer][0].text
    assert "Best-Paper Writing" in ctx and "has attracted increasing attention" in ctx and "boilerplate opening" in ctx
    assert "FlowCache makes video diffusion" in ctx and "ho2020" in ctx and "2.1x speedup" in ctx
    assert "never copy six or more consecutive words" in ctx
    assert out["status"] == "FAIL" and out["errors"] >= 1 and out["missing"] == []
    assert any("boilerplate opening" in p for p in out["problems"])
    record = json.loads(Path(out["bestpaper"]).read_text())
    assert record["dropped"] == {"new numbers": 1, "adds a dash": 1, "old text not in the paragraph": 1,
                                 "copies an exemplar": 1, "citations, references or math changed": 1}
    abstract = record["sections"][0]
    assert abstract["kind"] == "abstract" and abstract["counts"]["ERROR"] >= 1 and abstract["after"]["ERROR"] == 0
    assert abstract["paper_type"] == "L1" and abstract["intake"][1]["status"] == "missing"
    assert out["proposals"] == 2 and out["exact_edits"] == 2
    edits = json.loads(Path(out["edits"]).read_text())["edits"]
    assert set(edits[0]) == {"id", "file", "section", "kind", "quote", "replacement", "problem"}
    assert all(apply_edit(str(paper), e) for e in edits)
    text = (paper / "main.tex").read_text()
    assert "Generating a minute of video" in text and "FlowCache therefore stores" in text
    report = Path(out["report"]).read_text()
    assert "## 摘要（Abstract）" in report and "套话和 AI 腔" in report and "关键漂移阈值" in report
    assert "| 洞见 | — | 缺 |" in report and "CC BY 4.0" in report and "SKILL.md" in report


def test_drafts_a_missing_introduction_without_touching_the_paper(paper):
    (paper / "main.tex").write_text(main_tex(intro=False))
    before = (paper / "main.tex").read_text()
    tex = (r"Video diffusion models \cite{ho2020} denoise every frame many times. FlowCache is 2.1$\times$ faster "
           r"on UCF-101 \cite{unknown2024} and 37\% cheaper. [TODO: cite the closest caching work]")
    replies = [revision(), {"paper_type": "L1", "motivation": "cost", "intake": intake(), "tex": tex,
                            "questions": ["最接近的工作是哪篇？"]}]
    out, calls = run(paper, replies)
    assert "has no text for this section yet" in calls[wf.writer][1].text
    assert out["status"] == "FAIL" and out["missing"] == ["introduction"]
    draft = Path(out["drafts"]["introduction"])
    assert draft.read_text().startswith("Video diffusion models") and (paper / "main.tex").read_text() == before
    record = json.loads(Path(out["bestpaper"]).read_text())
    d = record["sections"][1]["draft"]
    assert d["unknown_keys"] == ["unknown2024"] and d["unsupported_numbers"] == ["37"] and d["todos"] == 1
    report = Path(out["report"]).read_text()
    assert "论文里还没有这一节" in report and "`unknown2024`" in report and "37" in report


def test_named_section_and_unknown_section(paper):
    out, calls = run(paper, [revision(), revision(), revision()], section="Meth")
    assert len(calls[wf.writer]) == 3 and "references/method.md" in calls[wf.writer][2].text
    record = json.loads(Path(out["bestpaper"]).read_text())
    assert [s["kind"] for s in record["sections"]] == ["abstract", "introduction", "method"]
    with pytest.raises(ValueError, match="no section titled"):
        wf.bestpaper_writing(str(paper), section="Related Work")


def test_checker_on_clean_text_and_dash_is_an_error(tmp_path):
    clean = wf.check_text(tmp_path, "abstract", "We present FlowCache, which reuses attention keys across steps "
                                                "and is 2.1 times faster than recomputing them on UCF-101.")
    assert not [i for i in clean if i["level"] == "ERROR"]
    dashed = wf.check_text(tmp_path, "abstract", "We present FlowCache — a cache that reuses attention keys "
                                                 "across steps and is 2.1 times faster on UCF-101.")
    assert any(i["level"] == "ERROR" and i["message"].startswith("dash in the text") for i in dashed)
    assert wf.kind_of("4 Experiments") == "experiments" and wf.kind_of("Introduction") == "introduction"
