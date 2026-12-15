# Source

Everything in this folder except this file is the `bestpaper-writing` skill of
[Best-Paper-Writing-Skill](https://github.com/gulucaptain/Best-Paper-Writing-Skill), copied
unchanged from commit `f10ba78efb1f9b6c79799acd884e73ef4d4e1145`: `skills/bestpaper-writing/`
without `evals/` and `agents/`, with the repository's `LICENSE` and `PAPER_LIST.md` beside it.

It is licensed under Creative Commons Attribution 4.0 International (`LICENSE`); parts adapted
from Master-cai/Research-Paper-Writing-Skills are MIT (`LICENSE-base-skill`, `NOTICE.md`). The
exemplar sentences in `references/exemplars/` are short quotes of published papers: their
copyright stays with their authors, and they must not be copied into a paper (the task drops
any edit that copies six or more consecutive words of them).

To update, copy the same files from a newer commit and change the commit above. `../workflow.py`
loads `scripts/check_draft.py` and `scripts/style_metrics.py` and reads `SKILL.md`,
`references/*.md` and `references/exemplars/paragraphs.jsonl`; when those change upstream,
check the task's tests.
