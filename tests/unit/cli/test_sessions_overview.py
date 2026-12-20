"""``openprogram sessions overview``: grouping, states, and how it is drawn."""
from openprogram.interfaces.cli.commands.conversations.overview import Painter
from openprogram.interfaces.cli.terminal import cells, fit
from openprogram.runtime.conversation.overview import overview

NOW = 1_700_000_000.0
PROJECTS = [
    {"id": "home", "name": "Home", "is_default": True, "session_ids": []},
    {"id": "web", "name": "Web", "session_ids": ["a", "c"], "machine_id": "local"},
    {"id": "runs", "name": "Runs", "session_ids": ["b"], "machine_id": "omen"},
]
MACHINES = [{"id": "local", "name": "Mac"}, {"id": "omen", "name": "Omen", "status": {"state": "error"}}]
ROWS = [
    {"id": "a", "title": "甲" * 60, "updated_at": NOW - 60},
    {"id": "b", "title": "Beta", "updated_at": NOW - 10, "machine_id": "omen"},
    {"id": "c", "title": "Gamma", "updated_at": NOW - 7200, "status": "needs_input"},
    {"id": "d", "title": "Delta", "updated_at": NOW - 3 * 86400, "status": "failed", "unread": True},
    {"id": "gone", "title": "Archived", "archived": True, "status": "needs_input"},
    {"id": "empty"},
]


def build(**options):
    return overview(ROWS, PROJECTS, MACHINES, {"a"}, now=NOW, **options)


def test_computers_hold_projects_this_one_first():
    data = build(limit=1)
    assert data["totals"] == {"all": 4, "running": 1, "attention": 2}
    assert [(s["key"], [p["name"] for p in s["projects"]]) for s in data["sections"]] == [
        ("local", ["Web", "Home"]), ("omen", ["Runs"])]
    # Past the limit a row that needs the user still shows.
    assert [r["id"] for r in data["sections"][0]["projects"][0]["rows"]] == ["a", "c"]


def test_filters_and_other_groupings():
    assert [s["key"] for s in build(show="running")["sections"]] == ["local"]
    assert [s["key"] for s in build(group="state")["sections"]] == ["needs_input", "failed", "working", "idle"]
    shown = [r["id"] for s in build(group="date", show="attention", limit=0)["sections"] for r in s["rows"]]
    assert sorted(shown) == ["c", "d"]


def test_lines_fit_the_terminal_whatever_the_script():
    assert cells(fit("甲乙丙丁", 6)) == 6
    for width in (40, 100, 160):
        for group in ("computer", "state", "date"):
            painter = Painter(width, color=False, unicode=True, now=NOW)
            lines = painter.lines({**build(group=group), "machine_names": {"omen": "Omen"}}, live=True)
            assert max(map(cells, lines)) <= width
    text = "\n".join(Painter(160, color=False, unicode=False, now=NOW).lines(build(), live=True))
    assert "not connected" in text and "* " in text
