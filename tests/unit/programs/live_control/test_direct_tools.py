"""Voice tools see only configured capabilities and pass through the conversation's policy."""
from openprogram.programs.applications.live_control import direct_tools, jobs
from tests.support.transcript.live_server import live_chat


def test_connected_tools_obey_profile_limits_and_tool_gates(tmp_path, monkeypatch):
    from openprogram.runtime.conversation import model_tools
    from openprogram.runtime.conversation.session_settings import session_config
    from openprogram.runtime.events.tool_gate import register_tool_gate
    from openprogram.runtime.permissions.modes import PermissionRules

    with live_chat(tmp_path) as chat:
        name = "mcp__fixture__lookup"
        tool = chat.tools.tool(name)
        tool._mcp_server = "fixture"
        profile = {"id": "main"}
        monkeypatch.setattr(model_tools, "load_agent_profile", lambda _: profile)
        monkeypatch.setattr(model_tools, "resolve_tools", lambda *a, **kw: [tool, chat.tools.tool("agent")])
        monkeypatch.setattr(session_config, "conversation_permission", lambda _: {
            "permission_mode": "auto", "permission_rules": PermissionRules(allow=[name])})
        discovered = direct_tools.discover(chat.session_id, "")
        assert [row["name"] for row in discovered["tools"]] == [name]

        def run(key):
            job = jobs.Job(id=key, live_id="live", conversation=chat.session_id, text="lookup", direct=(name, {}))
            return direct_tools.execute(job)

        profile["permissions"] = {"deny": [name]}
        hidden = direct_tools.discover(chat.session_id, "查找服务")
        assert not hidden["available_names"] and hidden["tools"] == [] and name not in str(hidden)
        assert not run("denied")[0] and not chat.tools.started[name].is_set()
        del profile["permissions"]
        remove = register_tool_gate(lambda e: "Unavailable for this user" if e.payload["tool"] == name else None)
        try:
            assert not run("gated")[0] and not chat.tools.started[name].is_set()
        finally:
            remove()
        ok, text = run("allowed")
        assert ok and text == f"{name}:ok" and chat.tools.started[name].is_set(), text


def test_bypass_runs_directly_what_auto_would_ask_about(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.session_settings import session_config
    from openprogram.runtime.permissions.modes import PermissionRules

    with live_chat(tmp_path) as chat:
        monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_tools",
                            lambda *_a, **_kw: [chat.tools.tool("bash")])

        def run(mode, **rules):
            monkeypatch.setattr(session_config, "conversation_permission", lambda _: {
                "permission_mode": mode, "permission_rules": PermissionRules(**rules)})
            return direct_tools.execute(jobs.Job(id=f"{mode}{len(rules)}", live_id="live", conversation=chat.session_id,
                                                 text="push", direct=("bash", {"command": "git push --force"})))

        assert not run("auto")[0] and not run("bypass", deny=["bash"])[0]
        assert not chat.tools.started["bash"].is_set()
        assert run("bypass") == (True, "bash:ok")


def test_plan_mode_does_not_allow_direct_writing(tmp_path, monkeypatch):
    from openprogram.runtime.conversation.session_settings import session_config
    from openprogram.runtime.permissions.modes import PermissionRules

    with live_chat(tmp_path) as chat:
        target = tmp_path / "protected.txt"
        monkeypatch.setattr(session_config, "conversation_permission", lambda _: {
            "permission_mode": "plan", "permission_rules": PermissionRules(allow=["write"])})
        job = jobs.Job(id="blocked", live_id="live", conversation=chat.session_id, text="write",
                       direct=("write", {"file_path": str(target), "content": "no"}))
        assert not direct_tools.execute(job)[0]
        assert not target.exists()


def test_voice_discovers_other_registered_tools_without_exposing_dispatchers(tmp_path, monkeypatch):
    from openprogram.runtime.conversation import model_tools
    from openprogram.runtime.conversation.session_settings import session_config
    from openprogram.runtime.permissions.modes import PermissionRules

    with live_chat(tmp_path) as chat:
        names = ["read_conversation", "agent", "tool_search", "computer_use"]
        monkeypatch.setattr(model_tools, "load_agent_profile", lambda _: {"id": "main"})
        monkeypatch.setattr(model_tools, "resolve_tools", lambda *_a, **_kw: [chat.tools.tool(n) for n in names])
        monkeypatch.setattr(session_config, "conversation_permission", lambda _: {
            "permission_mode": "auto", "permission_rules": PermissionRules(allow=names)})
        listing = direct_tools.discover(chat.session_id, "")
        assert [t["name"] for t in listing["tools"]] == ["read_conversation"]
        job = jobs.Job(id="other", live_id="live", conversation=chat.session_id, text="read",
                       direct=("read_conversation", {}))
        assert direct_tools.execute(job) == (True, "read_conversation:ok")
