"""`openprogram dev`: the development instance beside the official App."""
from __future__ import annotations

import sys


def _short(value: str | None) -> str:
    return value[:10] if value else "-"


def _cmd_dev(args) -> int:
    from openprogram.operations.worker import dev_instance as instances

    try:
        if args.dev_verb == "deploy":
            revision = instances.deploy_dev(args.ref)
            print(f"development instance now serves {_short(revision)} "
                  f"at http://127.0.0.1:{instances.DEV_PORT}")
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
