# pesto tools

`paper_decisions` turns a paper into research-decision questions with rubrics and scores models on them; `paper_extension` extends a paper decision by decision (`tasks/pesto/`). Both take the project's Git repository as `paper_dir` (anything else raises `ValueError`), write a report into `<out_dir>/<timestamp>/` with a trail (`run.json`, `run.md`), and return JSON with `status`, `report` and `run`.

Learned from PESTO, "Training LLMs to Guide Research by Studying AI Research Papers" (Qu, Acuna, Kautz, Salakhutdinov, Kumar, arXiv 2612.15445). The paper builds such questions from 10,596 papers to train a 27B model by rubric-guided RL, then lets the model advise on real projects. What is here is its data construction, run on one paper, and its extension workflow, with any model as the advisor. On 2026-12-15 its model, datasets and prompts were not public: the prompts here are our own, written from the paper's description.

## paper_decisions

| Item | Contract |
| --- | --- |
| Signature | `paper_decisions(paper_dir, work, panel="", count="", out_dir="")` |
| Purpose | See what a paper decided at each step and how good a model's advice is on the same decision. |
| Input | `work`: arXiv id or URL, DOI, or PDF path (`deepread.source.get_work`). `panel`: models that answer (`provider:model`, comma separated, at most 5); empty asks the caller's model three times. `count`: pairs worked out, one of each kind of decision in turn; empty is 12, `all` is every pair. A bad `count` or a larger panel raises `ValueError`. |
| Graph | `mapper`, one call: passages with one of 15 roles, a summary and the passages each depends on. Code gives a passage to one node only and drops unknown dependencies and those closing a cycle. Table rows follow their caption. |
| Select (code) | `graph.pairs`, the paper's rules: direction to idea, literature to gap, problem or gap to method (and to each component), method to experiments (and each setup to its results), results to analysis, method to critique, critique to fix, and the four mixed-context rules. Every rule is applied, nothing is sampled; literature to gap and results to analysis fall back to all prior work or all results when there is no local match. |
| Question and rubric | `writer` rewrites each pair as a self-contained question and a reference answer. `rubric_writer` turns the answer into ten binary criteria, each a key idea, technical detail, justification or specifics. |
| Calibrate | `answerer` answers once per panel model; `judge` (the caller's model) decides every criterion for every answer. Criteria the answers differ on stay. `refiner` sees the others with the answers unnamed: it makes one that all pass more specific and repairs brittle wording in one that all fail, or keeps it. Code refuses a revision that mentions the answers or is not a check of the response. The same answers are judged again on the revised criteria. |
| Output | `questions.md` (Chinese report, questions in English), `questions.jsonl` (one question-rubric record per line), `graph.json`, `answers.json` (answers, first and final verdicts, the rubric before revision). `FAIL`: the paper could not be read or no question came out. `PASS_WITH_NOTES`: something was dropped, repaired or left out. `PASS` otherwise. |
| Score | The share of criteria an answer satisfies, averaged per model and kind of decision. |
| Model calls | One for the graph, then about a dozen per pair with a panel of three; four pairs run at a time, and the answers and verdicts of a pair together. The answerer runs at low effort, as the paper compares models with thinking off. |
| Failure | A pair whose call fails is dropped and named in the notes. A failed graph call raises. |

## paper_extension

| Item | Contract |
| --- | --- |
| Signature | `paper_extension(paper_dir, work, code_dir="", advisor_model="", out_dir="")` |
| Purpose | Find a limitation of a work, propose and test a fix, and revise it once on the evidence. |
| Input | `work` as above. `code_dir`: the work's code; empty is the project. `advisor_model`: proposes the steps; empty is the caller's model. Both are kept for the trajectory's later runs. |
| Decide | At each decision `advisor` proposes 16 candidates and `selector` (always the caller's model) picks one as it stands; only the pick goes on to the next decision. First run: gap, idea, method, experiments with the success criteria (metric, direction, margin over the baseline). |
| Experiment | Done by the task page's agent, not by this workflow: reproduce the baseline, implement exactly the selected method, fill `results_1.json` with measured numbers. |
| Revise | Second run: 16 analyses of the results, each with one bounded revision; one is picked. The agent applies it and fills `results_2.json`. Third run: 16 final analyses, one picked. A run after that starts trajectory `t2`. |
| Judge (code) | A criterion is met when the gain over the baseline, signed so that positive is better, reaches its margin; a negative margin is an allowed loss. |
| Output | `extension.md` in the report folder and in `workflow/extensions/<work>/t<N>/`, next to `trajectory.json` (every candidate and choice) and the results files. JSON adds `decisions`, `fill` (the file to fill) and `next`. `PASS_WITH_NOTES`: decided, an experiment is to be run. `BLOCKED`: the results file lacks numbers; no model is called. `PASS` or `FAIL`: whether the revised method meets every criterion. |
| Code shown | `.py` and `.sh` files in sorted order with line numbers, up to 240,000 characters; evaluation files are named but not shown, as in the paper. Files left out are listed. |
| Effects | Writes only `workflow/extensions/` and the report folder. A filled results file is never overwritten. An interrupted run goes on from its last decision. |
| Model calls | Two per decision: eight, two and two over the three runs. One call returns 16 full candidates and takes minutes. |

## Both

| Item | Contract |
| --- | --- |
| Tests | `tests/pesto/test_pesto.py`: reading order, equations and table rows; the graph's repairs; every selection rule and both fallbacks; refinement, refused revisions and scores; a failed question; an extension from plan to revision to final; resuming an interrupted plan; missed criteria and a broken results file. |
| Not covered | Training a model. The paper runs eight trajectories per model and reports the best; here each run goes on with one, and more are started by running again. Where the paper leaves a rule's roles open, `graph.py` follows its worked examples and says so. |
| Usage | `openprogram programs run auto_research -a paper_dir=<repo> -a task=paper_decisions -a work=2401.00001`, or `from auto_research.tasks.pesto import paper_decisions, paper_extension` |
