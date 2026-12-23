"""`openprogram dev`: the development instance beside the official App."""
from __future__ import annotations

import sys
import time


def _short(value: str | None) -> str:
    return value[:10] if value else "-"


#: The deploy's steps, and the line of refresh-dev-instance.sh each one starts with.
_STEPS = ("Get the commit", "Check the docs", "Build", "Check the behaviour", "Check the speed", "Install beside the running version",
          "Put the App together", "Replace the App", "Take the new files over", "Restart the Worker")
_STARTS = (("building Web assets", "Build"), ("running the offline Harness checks", "Check the behaviour"),
           ("running the scenario gate", "Check the speed"),
           ("wheel built", "Install beside the running version"), ("putting the App together", "Put the App together"),
           ("installing the App", "Replace the App"),
           ("the running dev worker takes over", "Take the new files over"),
           ("restarting the dev worker", "Restart the Worker"))
#: From these on, what runs is being replaced.
_SWITCHING = _STEPS[_STEPS.index("Replace the App"):]


def _deploy(instances, ref: str) -> int:
    """``dev deploy`` for a person: the steps in place, the build's output in a log."""
    from openprogram.interfaces.cli import terminal

    tail: list[str] = []

    def line(text: str) -> None:
        tail[:] = [*tail[-11:], text]
        if steps.current == _STEPS[0]:
            steps.start(_STEPS[1])
        stamp = text.partition("] ")[2] if text.startswith("[dev refresh ") else ""
        for start, name in _STARTS:
            if stamp.startswith(start):
                steps.start(name)

    with terminal.Steps(list(_STEPS)) as steps:
        steps.start(_STEPS[0], ref)
        try:
            revision = instances.deploy_dev(ref, on_line=line)
        except BaseException as exc:
            steps.finish(False, "stopped" if isinstance(exc, KeyboardInterrupt) else "")
            if not isinstance(exc, instances.InstanceError):
                raise
            error = str(exc)
        else:
            steps.finish(True)
            error = ""
    took = terminal.clock(time.monotonic() - steps.started)
    if error:
        touched = any(name in steps.state for name in _SWITCHING)
        print("\n" + "\n".join(f"  {text}" for text in tail if text.strip()) + "\n")
        terminal.say("failed", error if touched or not tail
                     else f"{error}. The development instance was not switched.",
                     detail=f"Full log: {instances.deploy_log()}" if tail else "")
        return 1
    print()
    terminal.say("done", f"The development instance runs {_short(revision)} at http://127.0.0.1:{instances.DEV_PORT}: "
                 f"{_restarted(instances, revision)}", detail=took)
    return 0


def _restarted(instances, revision: str) -> str:
    """What the deploy of ``revision`` restarted and why; the script of an older commit does not say."""
    result = instances.last_deploy() or {}
    return str(result.get("summary")) if result.get("revision") == revision else "its Worker restarted"


def _deploy_json(instances, ref: str) -> int:
    """``dev deploy --json``: the result alone on stdout, the build's output in the log."""
    try:
        revision = instances.deploy_dev(ref, on_line=lambda _line: None)
    except instances.InstanceError as exc:
        print(instances.as_json({"ok": False, "error": str(exc), "log": str(instances.deploy_log())}))
        return 1
    result = instances.last_deploy() or {}
    print(instances.as_json({"ok": True, **(result if result.get("revision") == revision else {"revision": revision})}))
    return 0


def _cmd_dev(args) -> int:
    from openprogram.operations.worker import dev_instance as instances

    try:
        if args.dev_verb == "deploy":
            from openprogram.interfaces.cli import terminal

            if args.json:
                return _deploy_json(instances, args.ref)
            if terminal.can_animate(sys.stdout):
                return _deploy(instances, args.ref)
            revision = instances.deploy_dev(args.ref)
            print(f"development instance now serves {_short(revision)} "
                  f"at http://127.0.0.1:{instances.DEV_PORT}: {_restarted(instances, revision)}")
            return 0
        if args.dev_verb == "checks":
            checks = (instances.set_deploy_check(args.check, args.state == "on")
                      if args.check and args.state else instances.deploy_checks())
            if args.json:
                print(instances.as_json(checks))
                return 0
            for name, on in checks.items():
                if args.check in (None, "all", name):
                    print(f"{name:<12} {'on ' if on else 'off'}  {instances.DEPLOY_CHECKS[name]}")
            return 0
        if args.dev_verb == "open":
            session_id = getattr(args, "session", None)
            if getattr(args, "app", False):
                instances.open_dev_app(session_id)
                suffix = f" at session {session_id}" if session_id else ""
                print(f"opened {instances.DEV_APP_PATH}{suffix}")
                return 0
            import subprocess
            import webbrowser
            url = instances.auth_url(session_id)
            # `open` hands the link to the default browser without echoing it.
            if sys.platform == "darwin":
                subprocess.run(["open", url], check=True)
            else:
                webbrowser.open(url)
            suffix = f" at session {session_id}" if session_id else ""
            print(f"opened the development instance, signed in (port {instances.DEV_PORT}){suffix}")
            return 0
        if args.dev_verb == "copy-models":
            result = instances.copy_models()
            print(f"copied the keys of {len(result['copied'])} provider(s) to the development instance")
            if result["oauth_not_copied"]:
                print("OAuth logins are not shared (their refresh tokens rotate); sign in to these "
                      "again in the development instance if you need them:")
                for name in result["oauth_not_copied"]:
                    print(f"  {name}")
            print("restart the development worker to load them: openprogram --profile dev restart")
            return 0
        if args.dev_verb == "auth-url":
            print(instances.auth_url(getattr(args, "session", None)))
            return 0
        if args.dev_verb == "live":
            action = getattr(args, "live_action", "start")
            as_json = bool(getattr(args, "json", False))
            if action == "start":
                info = instances.start_live_ui(port=getattr(args, "port", instances.DEV_LIVE_PORT))
            elif action == "stop":
                info = instances.stop_live_ui()
            else:
                info = instances.live_ui_status()
            if as_json:
                print(instances.as_json(info))
                return 0
            if action == "stop":
                print(
                    f"live-ui stopped (pid {info['pid']})"
                    if info.get("stopped")
                    else "live-ui was not running"
                )
            elif info.get("active"):
                health = "healthy" if info.get("healthy") else "unhealthy"
                print(
                    f"live-ui on {info['url']} (pid {info['pid']}, {health}) "
                    f"-> http://127.0.0.1:{instances.DEV_PORT}"
                )
                print(f"watching {info['web_dir']} (log: {info['log_path']})")
            else:
                print("live-ui off (serving static _frontend export)")
            return 0
        value = instances.status()
        if getattr(args, "json", False):
            print(instances.as_json(value))
            return 0
        stable, dev = value["stable"], value["dev"]
        live_ui = value.get("live_ui") or {}
        print(f"stable  release {stable['version'] or '-'}  :{stable['port']} "
              f"{'healthy' if stable['healthy'] else 'down'}")
        print(f"dev     {_short(dev['deployed_revision'])}  branch {dev['branch']}={_short(dev['branch_revision'])}  "
              f":{dev['port']} {'healthy' if dev['healthy'] else 'down'}")
        if live_ui.get("active"):
            health = "healthy" if live_ui.get("healthy") else "unhealthy"
            print(f"live-ui on   {live_ui['url']} (pid {live_ui['pid']}, {health})  {live_ui['web_dir']}")
        else:
            print("live-ui off  (run `openprogram dev live start` for instant HMR)")
        pending = value["undeployed"]
        if pending:
            print(f"\n{len(pending)} commit(s) on {dev['branch']} not deployed yet:")
            for item in pending[:20]:
                print(f"  {item['sha'][:10]}  {item['subject']}")
        return 0
    except instances.InstanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
