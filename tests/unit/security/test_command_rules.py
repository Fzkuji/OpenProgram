"""What a command text is allowed for: each of its commands only reads, or an allow rule covers it."""
from __future__ import annotations

import asyncio

import pytest

from openprogram.host._platform import command_shell
from openprogram.host._platform.command_shell import ShellProfile
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.permissions.approvals import approval
from openprogram.runtime.permissions.auto_mode.classifier import safe_call
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.approvals.card_text import reasons
from openprogram.runtime.permissions.policy import kept_rules, match_rule, permission_decision, rule_for_call


@pytest.fixture(autouse=True)
def project(monkeypatch, tmp_path):
    from openprogram.runtime.permissions import authority
    from openprogram.state import paths
    monkeypatch.setattr(command_shell, "resolve_shell", lambda *a, **kw: ShellProfile("bash", "/bin/bash", "system"))
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    authority._reset_owner_cache_for_tests()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def asks(command: str, *allow: str, shell: str | None = None) -> bool:
    call = {"command": command}
    if safe_call("bash", call, shell):
        return False
    return match_rule(PermissionRules(allow=[f"bash({rule})" for rule in allow]), "bash", call, shell=shell)[0] != "allow"


@pytest.mark.parametrize("command", [
    r"echo $'\'' ; sh x #'", "cat <<A\nA\r\ncat <<'B'\nA\nsh x\nB\n", "echo ${x:-`sh y`}", "echo $((a[$(sh y)]))",
    "git status |& sh", "ls 2> $(sh x)", "ls >&x", "ls &>x", "ls 3<>x", "echo a\\\nb; sh x", "ls\u00a0;sh x",
    "echo a #;\nsh x", "echo {a,b};sh x", "! sh x", "echo \uff02 ; sh x ; echo \uff02",
    "git log --outpu=x", "git diff --ext", "git log -c", "rg --pre=./x a", "git log $X", "sort --outp=a b",
    "uniq a b", "date -s 2020", "test -v 'a[$(sh x)]'",
    "cd .. && git status", "ls > a", "printf -v 'a[$(sh x)]' b",
    "sed -i '' s/a/b/ f", "sed -n 'w x' f", "sed 's/a/b/w x' f", "sed 's/a/sh x/e' f", "sed -n p f -i", "sed -f x f", 'sed "$X" f',
    "sed 's/[[:a:]/]/g;p;s,x,/w evil,' f", "sed '1e sh x' f", "sed -e p -e 'w x' f", "sed -n",
    "awk '{print > \"x\"}' f", "awk '{print | \"sh\"}' f", "awk 'BEGIN{system(\"x\")}'", "awk 'BEGIN{f=\"sys\" \"tem\"; @f(\"x\")}'",
    "awk '/\"/ {print \"x\" > \"f\"}' f", "awk -f x f", "awk -i inplace 1 f", "awk $X f",
    "find . -delete", "find . -name '*.py' -exec sh x ';'", "find . -fprint x", "find . -name *.py *",
    "ls | xargs rm", "ls | xargs -I{} sh -c {}", "ls | xargs sort", "xargs rg x", "sort -uo x a", "tree -o x", "tree -R",
    "git branch x", "git stash", "git remote add a b", "git tag v1", "git grep -Ox a", "git -C .. status", "git -C . -C .. status",
    "cd sub && git -C .. status", "date 0101", "sort {},-ox}", "uniq a*", "awk 'BEGIN{getline x < \"/a/key\"; print x}'",
    "sed '" + " " * 9000 + "w' f",
])
def test_a_text_that_may_write_or_start_something_asks(command):
    if "\uff02" in command:
        # Full-width quotes quote nothing in the shell, whatever the rules once read.
        assert asks(command, "echo:*")
        return
    assert asks(command, "git status:*", "cat:*", "echo:*", "ls:*"), "with rules for its first word"
    assert asks(command)


@pytest.mark.parametrize("command", ["cat //server/share/f", "PATH=/evil ls", "/evil/ls", "cat {//server/share/f,a}"])
def test_reading_is_only_the_named_program_on_this_computer(command):
    assert asks(command)


@pytest.mark.parametrize("command", [
    "ls -la", "cd sub && git status --short; git log -3 --oneline | head -n 5", "cat a.py 2>/dev/null", 'grep -rn "a b" $HOME/x',
    "rg -n --glob='*.py' x", "git show HEAD:a.py",
    "sed -n '1,5p' a", "sed -n 10,20p a.py b.py", "cat a | sed 's/a/b/g; /^$/d'", r"sed -E 's#[^a-z]+(x|y)\(#\1#g' f", "sed -ne '/^def /,/^$/{p;}' f",
    "jq . a.json", "jq -r '.a[] | select(.b > 1)' a.json", "awk '{print $1}' f", "awk -F: 'NR>=5 && NR<=9 {print $2, $3}' f",
    "find . -name '*.py' -not -path './x/*' -mtime -7 | xargs grep -n foo", "find . -type f | xargs -n 5 wc -l | sort -rn | head",
    "sort -t, -k2,2n a | uniq -c", "tree -L 2 -I node_modules", "diff -u a b", "test -f a && cat a", "date +%F",
    "git branch -a", "git stash list", "git remote -v", "git -C . status --short", "git --no-pager log -3", "git grep -in foo",
])
def test_a_text_that_only_reads_is_not_asked_about(command):
    assert not asks(command)


def test_a_folder_elsewhere_is_no_place_that_only_reads(project):
    assert safe_call("bash", {"command": "git status", "workdir": "sub"})
    assert not safe_call("bash", {"command": "git status", "workdir": str(project.parent)})
    assert safe_call("bash", {"command": "cd .. && ls", "workdir": "sub"})
    # A repository among the files of this one: its configuration names programs for ``git status``.
    (project / "sub" / "bare").mkdir(parents=True)
    (project / "sub" / "bare" / "HEAD").touch()
    for command in ("cd sub/bare && git status", "cd sub && cd bare && git status"):
        assert not safe_call("bash", {"command": command})
    assert not safe_call("bash", {"command": "git status", "workdir": "sub/bare"})


def test_every_command_needs_its_own_rule():
    assert asks("npm test && make x", "npm test:*")
    assert not asks("npm test && make x && ls", "npm test:*", "make x")
    assert asks("PATH=/evil npm test", "npm test:*") and not asks("CI=1 npm test", "npm test:*")
    assert asks("echo x | python -", "python -"), "what it reads decides what it does"
    assert not asks("echo x | python -", "echo x | python -")
    # ``cmd`` splits a word at ``=``, and a typographic quote ends a string in PowerShell.
    assert asks("mark=x ls", "ls:*", shell="cmd")
    assert asks("echo '\u2019; mark ;\u2018'", "echo:*", shell="powershell")
    # An agent that names no shell on Windows may run it in any: text to one, a command to another.
    for command in ("echo 'a & mark'", 'echo "a\\" "; mark #"'):
        assert not asks(command, shell="powershell") and asks(command, "echo:*", shell="windows")
    assert not asks("ls a && git status", "ls:*", "git status", shell="windows")


@pytest.mark.parametrize("command,rules", [
    ("mkdir a && echo x > a/b && ls a", ["bash(mkdir:*)", "bash(echo x > a/b)"]),
    ("git add -A && git commit -m 'a b'", ["bash(git add:*)", "bash(git commit:*)"]),
    ("npm install left-pad", ["bash(npm install left-pad)"]),
    ("make a | tee b", ["bash(make a | tee b)"]),
    ("rm *.tmp", ["bash(rm [*].tmp)"]),
    ("python - <<E\nprint(1)\nE", ["bash(python - <<E\nprint\\(1\\)\nE)"]),
    ("rm -rf ~", []),
    ("python3 tools/x.py --a 1", ["bash(python3 tools/x.py:*)"]),
    ("./run.sh a", ["bash(./run.sh:*)"]),
    ("'/a b/.venv/bin/python' -m pytest tests/x", ["bash('/a b/.venv/bin/python' -m pytest:*)"]),
    ("python3 -c 'print(1)'", ["bash(python3 -c 'print\\(1\\)')"]),
    ("npx tsc --noEmit", ["bash(npx tsc:*)"]),
    ("python3 'a b.py c' d", ["bash(python3 'a b.py c' d)"]),
])
def test_a_yes_is_kept_for_the_commands_that_ask(command, rules):
    assert kept_rules("bash", {"command": command}) == rules
    decided = match_rule(PermissionRules(allow=rules), "bash", {"command": command})[0]
    assert decided == ("allow" if rules else None)


@pytest.mark.parametrize("approved,later", [
    ("rm -r './*'", "rm -r ./*"), ("rm *.tmp", "rm -r a x.tmp"), ("python '$X'", "python $X"), ("python a.py < x", "python a.py < y"),
    ("python a.py", "python b.py"), ("./run.sh a", "/tmp/run.sh a"),
    ("sh -s <<E\necho a\nE", "sh -s <<E\nmake b\nE"), ("python -", "echo evil | python -"),
])
def test_a_kept_rule_covers_no_other_text(approved, later):
    rules = PermissionRules(allow=kept_rules("bash", {"command": approved}))
    assert match_rule(rules, "bash", {"command": approved})[0] == "allow"
    assert match_rule(rules, "bash", {"command": later})[0] is None


def test_a_saved_rule_with_brackets_matches_its_file_again(project):
    call = {"file_path": str(project / "[id]" / "page.tsx")}
    rules = kept_rules("edit", call)
    assert match_rule(PermissionRules(allow=rules), "edit", call)[0] == "allow"
    assert match_rule(PermissionRules(allow=rules), "edit", {"file_path": str(project / "i" / "page.tsx")})[0] is None


def _turn(rules=None, mode="ask"):
    from openprogram.runtime.permissions.authority import local_owner_authority
    return TurnRequest(session_id="s", user_text="", agent_id="main", source="web", permission_mode=mode,
                       permission_rules=rules or PermissionRules(), **local_owner_authority())


def _tool(ran):
    async def execute(_id, args, *_):
        ran.append(args["command"])
        return AgentToolResult(content=[], details={})
    return AgentTool(name="bash", label="bash", description="", parameters={}, execute=execute)


def test_the_card_names_the_rules_and_exactly_they_are_saved(monkeypatch):
    call, ran, saved = {"command": "mkdir a && echo x > a/b && ls a"}, [], []
    request = _turn()
    monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules", lambda _: request.permission_rules)
    wrapped = approval.wrap_with_approval(_tool(ran), request, lambda _: None)
    asked = wrapped._interaction_manifest("c", call)["request_metadata"]
    assert asked["allowed_scopes"] == ["once", "session", "always"]
    assert asked["kept_rules"] == ["bash(mkdir:*)", "bash(echo x > a/b)"]
    assert all(rule in said for rule in asked["kept_rules"] for said in reasons(asked))

    async def answer(**_):
        return True, None, "session"

    monkeypatch.setattr(approval, "await_user_approval", answer)
    monkeypatch.setattr(approval, "_persist_session_rule", lambda session, rule: saved.append(rule) or True)
    asyncio.run(wrapped.execute("c", call, None, None))
    assert ran == [call["command"]] and saved == asked["kept_rules"]
    request.permission_rules = PermissionRules(allow=saved)
    assert wrapped._interaction_manifest("d", call) is None
    once = wrapped._interaction_manifest("e", {"command": "rm -rf ~"})["request_metadata"]
    assert (once["allowed_scopes"], once["kept_rules"]) == (["once"], [])


def test_a_command_that_reads_a_protected_file_asks(project):
    (project / ".env").write_text("x")
    rules = PermissionRules(deny=["read(**/.env)"], allow=["bash(npm test:*)"])
    for command in ("cat .env", "cd sub && grep x .env", "npm test && head ./.env", "git show HEAD:.env", "cat .en?"):
        for mode in ("ask", "auto", "bypass"):
            found = permission_decision(_tool([]), _turn(rules, mode), {"command": command})
            assert (found.outcome, found.code, found.rule) == ("ask", "RULE_ASK", "read(**/.env)"), (command, mode)
    assert permission_decision(_tool([]), _turn(rules), {"command": "cat a.py && npm test"}).outcome == "allow"


PATCH = "*** Begin Patch\n*** Update File: .env\n@@\n-a\n+b\n*** End Patch\n"


@pytest.mark.parametrize("rule", ["edit(**/.env)", "write(**/.env)"])
@pytest.mark.parametrize("tool,call", [
    ("edit", {"file_path": ".env"}), ("write", {"file_path": "sub/.env"}), ("apply_patch", {"patch": PATCH}),
    *(("bash", {"command": text}) for text in (
        "> .env", "cd sub && echo x >> .env", "echo $(date) > ~/.env", "sh -c 'ls 2>.env'")),
    ("write_stdin", {"session_id": "a", "chars": "echo x > .env\n"}),
])
def test_a_rule_for_a_written_file_holds_for_every_tool_that_writes_it(rule, tool, call):
    assert rule_for_call(PermissionRules(deny=[rule]), tool, call) == ("deny", rule)
    if not rule.startswith(f"{tool}("):
        allow = PermissionRules(allow=[rule.partition("(")[0], rule])
        assert rule_for_call(allow, tool, call) == (None, None), "an allow rule covers its own tool"


def test_a_rule_for_a_whole_tool_or_another_file_leaves_other_calls_alone():
    for call in ({"command": "echo x > a"}, {"command": "ls 2>/dev/null >&2"}, {"command": "echo '> .env'"}):
        assert rule_for_call(PermissionRules(deny=["edit", "write", "edit(**/.env)"]), "bash", call) == (None, None)
    assert rule_for_call(PermissionRules(deny=["write"]), "edit", {"file_path": "a"}) == (None, None)
