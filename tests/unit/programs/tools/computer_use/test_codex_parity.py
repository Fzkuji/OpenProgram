"""What the user's browsers return as page changes, the connected tools named for an application, and code
interpreters kept across runs."""
from __future__ import annotations

from types import SimpleNamespace

from openprogram.programs.tools.computer_use.computer_use.providers.browser import snapshot_changes, tabs
from openprogram.programs.tools.computer_use.computer_use.providers.browser.user import UserBrowser
from openprogram.programs.tools.computer_use.computer_use.routing import connectors

_PAGE = """- generic [ref=e1]:
  - navigation [ref=e2]:
    - link "Home" [ref=e3]:
      - /url: /
    - link "Mail" [ref=e4]:
      - /url: /mail
  - main [ref=e5]:
    - heading "Inbox" [level=1] [ref=e6]
    - list [ref=e7]:
      - listitem [ref=e8]: one
      - listitem [ref=e9]: two
  - contentinfo [ref=e10]: a footer long enough that the outline has some weight to it
  - complementary [ref=e11]:
    - paragraph [ref=e12]: a sidebar that is also long enough to make the changes the shorter text"""


def _answer(outline: str, url: str = "https://mail.example/") -> str:
    return f"### Page state\n- Page URL: {url}\n- Page Title: Mail\n- Page Snapshot:\n```yaml\n{outline}\n```\n"


def test_changes_keep_the_changed_lines_in_place_and_fold_what_was_seen():
    after = _PAGE.replace("listitem [ref=e9]: two", "listitem [ref=e9]: two (read)").replace(
        "      - listitem [ref=e8]: one\n", "      - listitem [ref=e8]: one\n      - listitem [ref=e13]: new\n")
    shown = snapshot_changes.changes(_PAGE, after)
    assert shown is not None
    lines = shown.splitlines()
    assert "  - ref=e2 [unchanged]" in lines and "  - ref=e10 [unchanged]" in lines
    assert "      - <changed> listitem [ref=e13]: new" in lines
    assert "      - <changed> listitem [ref=e9]: two (read)" in lines
    assert "    - list [ref=e7]:" in lines
    assert snapshot_changes.changes(_PAGE, _PAGE) == ""


def test_the_whole_outline_comes_back_without_an_earlier_one_or_when_most_of_it_changed():
    assert snapshot_changes.changes("", _PAGE) is None
    assert snapshot_changes.changes("- generic [ref=e1]: other", _PAGE) is None


def _browser():
    extension = SimpleNamespace(label=lambda name: "Chrome", engine=lambda name: "chromium",
                                ExtensionBrowser=SimpleNamespace(page_url=lambda text: "", page_title=lambda text: ""))
    return UserBrowser(SimpleNamespace(extension=extension), "chrome")


def test_the_users_browser_answers_with_what_changed_since_that_agent_last_saw_the_tab(monkeypatch):
    monkeypatch.setattr(tabs, "_seen", {})
    browser = _browser()
    row = {"id": "tk1", "url": "https://mail.example/", "title": "Mail"}
    seen = (("chat", "chrome", "agent"), False)
    first, *_ = browser._answer({"ok": True, "result": _answer(_PAGE)}, row, "", seen=seen)
    assert "Page Snapshot:" in first
    after = _PAGE.replace("listitem [ref=e9]: two", "listitem [ref=e9]: two (read)")
    second, *_ = browser._answer({"ok": True, "result": _answer(after)}, row, "", seen=seen)
    assert "Page changes since you last saw it" in second and "<changed> listitem [ref=e9]" in second
    # Another agent has seen nothing yet; full=true and a new address bring the whole page.
    other, *_ = browser._answer({"ok": True, "result": _answer(after)}, row, "",
                                seen=(("chat", "chrome", "other"), False))
    whole, *_ = browser._answer({"ok": True, "result": _answer(after)}, row, "", seen=(seen[0], True))
    moved, *_ = browser._answer({"ok": True, "result": _answer(after, "https://mail.example/2")},
                                {**row, "url": "https://mail.example/2"}, "", seen=seen)
    assert all("Page Snapshot:" in text for text in (other, whole, moved))


def test_a_connected_server_is_named_once_for_the_application_it_matches(monkeypatch):
    from openprogram.extensions.mcp import registry as mcp
    import openprogram.host.runtime_facts as facts
    monkeypatch.setattr(connectors, "_told", set())
    monkeypatch.setattr(mcp, "server_status", lambda: [
        {"name": "slack", "enabled": True, "ready": True, "registered_tool_names": ["slack_post", "slack_read"]},
        {"name": "google-drive", "enabled": True, "ready": True, "registered_tool_names": ["drive_find"]},
        {"name": "outlook-mail", "enabled": True, "ready": False, "registered_tool_names": ["mail_send"]}])
    monkeypatch.setattr(facts, "allowed_tool_names", lambda: {"slack_post", "drive_find"})
    said = connectors.note("chat", "Slack")
    assert "slack (slack_post)" in said and "slack_read" not in said
    assert connectors.note("chat", "Slack") == ""
    # A vendor word alone never matches, and a server that is not ready is not named.
    assert connectors.note("chat", "Google Chrome") == ""
    assert connectors.note("chat", "Microsoft Outlook") == ""
