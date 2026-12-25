"""`openprogram dev`: the development instance beside the official App."""
from __future__ import annotations

import sys
import time

from openprogram.host._platform.language import tr


def _short(value: str | None) -> str:
    return value[:10] if value else "-"


#: The deploy's steps with their Chinese, and the line of refresh-dev-instance.sh each one starts with.
_STEPS = {
    "Get the commit": "获取提交", "Check the docs": "检查文档", "Build": "构建", "Check the behaviour": "检查行为",
    "Check the speed": "检查速度", "Install beside the running version": "安装新版本，与运行中的版本并存", "Put the App together": "组装 App",
    "Replace the App": "替换 App", "Take the new files over": "接管新文件", "Restart the Worker": "重启 Worker",
}
_STARTS = (("building Web assets", "Build"), ("running the offline Harness checks", "Check the behaviour"),
           ("running the scenario gate", "Check the speed"),
           ("wheel built", "Install beside the running version"), ("putting the App together", "Put the App together"),
           ("installing the App", "Replace the App"),
           ("the running dev worker takes over", "Take the new files over"),
           ("restarting the dev worker", "Restart the Worker"))
#: From these on, what runs is being replaced.
_SWITCHING = ("Replace the App", "Take the new files over", "Restart the Worker")
#: ``dev_instance.DEPLOY_CHECKS`` in Chinese.
_CHECKS_ZH = {
    "harness": "切换开发版运行时之前的离线 Harness 回归测试",
    "performance": "交互场景与打包体积上限；失败会停止部署",
    "docs": "上次部署以来的文档问题；只报告，不停止部署",
    "gate": "上次部署以来没有测试记录的提交；只报告，不停止部署",
    "uncommitted": "在检出中运行脚本时，拒绝有未提交改动的检出",
}


def _step(name: str) -> str:
    return tr(name, _STEPS[name])


def _health(healthy: object) -> str:
    return tr("healthy", "正常") if healthy else tr("unhealthy", "异常")


def _deploy(instances, ref: str) -> int:
    """``dev deploy`` for a person: the steps in place, the build's output in a log."""
    from openprogram.interfaces.cli import terminal

    tail: list[str] = []

    def line(text: str) -> None:
        tail[:] = [*tail[-11:], text]
        if steps.current == _step("Get the commit"):
            steps.start(_step("Check the docs"))
        stamp = text.partition("] ")[2] if text.startswith("[dev refresh ") else ""
        for start, name in _STARTS:
            if stamp.startswith(start):
                steps.start(_step(name))

    with terminal.Steps([_step(name) for name in _STEPS]) as steps:
        steps.start(_step("Get the commit"), ref)
        try:
            revision = instances.deploy_dev(ref, on_line=line)
        except BaseException as exc:
            steps.finish(False, tr("stopped", "已停止") if isinstance(exc, KeyboardInterrupt) else "")
            if not isinstance(exc, instances.InstanceError):
                raise
            error = str(exc)
        else:
            steps.finish(True)
            error = ""
    took = terminal.clock(time.monotonic() - steps.started)
    if error:
        touched = any(_step(name) in steps.state for name in _SWITCHING)
        print("\n" + "\n".join(f"  {text}" for text in tail if text.strip()) + "\n")
        terminal.say("failed", error if touched or not tail
                     else tr(f"{error}. The development instance was not switched.", f"{error}。开发版没有切换。"),
                     detail=tr(f"Full log: {instances.deploy_log()}", f"完整日志：{instances.deploy_log()}") if tail else "")
        return 1
    print()
    terminal.say("done", tr(f"The development instance runs {_short(revision)} at http://127.0.0.1:{instances.DEV_PORT}: "
                            f"{_restarted(instances, revision)}",
                            f"开发版正在运行 {_short(revision)}，地址 http://127.0.0.1:{instances.DEV_PORT}："
                            f"{_restarted(instances, revision)}"), detail=took)
    return 0


def _restarted(instances, revision: str) -> str:
    """What the deploy of ``revision`` restarted and why; the script of an older commit does not say."""
    result = instances.last_deploy() or {}
    return str(result.get("summary")) if result.get("revision") == revision else tr("its Worker restarted", "已重启它的 Worker")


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
            print(tr(f"development instance now serves {_short(revision)} "
                     f"at http://127.0.0.1:{instances.DEV_PORT}: {_restarted(instances, revision)}",
                     f"开发版现在运行 {_short(revision)}，地址 http://127.0.0.1:{instances.DEV_PORT}："
                     f"{_restarted(instances, revision)}"))
            return 0
        if args.dev_verb == "checks":
            checks = (instances.set_deploy_check(args.check, args.state == "on")
                      if args.check and args.state else instances.deploy_checks())
            if args.json:
                print(instances.as_json(checks))
                return 0
            for name, on in checks.items():
                if args.check in (None, "all", name):
                    about = instances.DEPLOY_CHECKS[name]
                    print(f"{name:<12} {tr('on ', '开') if on else tr('off', '关')}  {tr(about, _CHECKS_ZH.get(name, about))}")
            return 0
        if args.dev_verb == "open":
            session_id = getattr(args, "session", None)
            if getattr(args, "app", False):
                instances.open_dev_app(session_id)
                suffix = tr(f" at session {session_id}", f"，对话 {session_id}") if session_id else ""
                print(tr(f"opened {instances.DEV_APP_PATH}{suffix}", f"已打开 {instances.DEV_APP_PATH}{suffix}"))
                return 0
            import subprocess
            import webbrowser
            url = instances.auth_url(session_id)
            # `open` hands the link to the default browser without echoing it.
            if sys.platform == "darwin":
                subprocess.run(["open", url], check=True)
            else:
                webbrowser.open(url)
            suffix = tr(f" at session {session_id}", f"，对话 {session_id}") if session_id else ""
            print(tr(f"opened the development instance, signed in (port {instances.DEV_PORT}){suffix}",
                     f"已打开开发版并登录（端口 {instances.DEV_PORT}）{suffix}"))
            return 0
        if args.dev_verb == "copy-models":
            result = instances.copy_models()
            print(tr(f"copied the keys of {len(result['copied'])} provider(s) to the development instance",
                     f"已将 {len(result['copied'])} 个服务商的密钥复制到开发版"))
            if result["oauth_not_copied"]:
                print(tr("OAuth logins are not shared (their refresh tokens rotate); sign in to these "
                         "again in the development instance if you need them:",
                         "OAuth 登录不共享（刷新令牌会轮换）；如果需要以下服务商，请在开发版中重新登录："))
                for name in result["oauth_not_copied"]:
                    print(f"  {name}")
            print(tr("restart the development worker to load them: openprogram --profile dev restart",
                     "重启开发版的 Worker 以加载它们：openprogram --profile dev restart"))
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
                    tr(f"live-ui stopped (pid {info['pid']})", f"live-ui 已停止（PID {info['pid']}）")
                    if info.get("stopped")
                    else tr("live-ui was not running", "live-ui 没有运行")
                )
            elif info.get("active"):
                health = _health(info.get("healthy"))
                print(
                    tr(f"live-ui on {info['url']} (pid {info['pid']}, {health}) "
                       f"-> http://127.0.0.1:{instances.DEV_PORT}",
                       f"live-ui 正在运行：{info['url']}（PID {info['pid']}，{health}）-> http://127.0.0.1:{instances.DEV_PORT}")
                )
                print(tr(f"watching {info['web_dir']} (log: {info['log_path']})", f"正在监视 {info['web_dir']}（日志：{info['log_path']}）"))
            else:
                print(tr("live-ui off (serving static _frontend export)", "live-ui 已关闭（提供静态 _frontend 导出）"))
            return 0
        value = instances.status()
        if getattr(args, "json", False):
            print(instances.as_json(value))
            return 0
        stable, dev = value["stable"], value["dev"]
        live_ui = value.get("live_ui") or {}
        up, down = tr("healthy", "正常"), tr("down", "未运行")
        print(tr(f"stable  release {stable['version'] or '-'}  :{stable['port']} ",
                 f"稳定版  版本 {stable['version'] or '-'}  :{stable['port']} ") + (up if stable["healthy"] else down))
        print(tr(f"dev     {_short(dev['deployed_revision'])}  branch {dev['branch']}={_short(dev['branch_revision'])}  :{dev['port']} ",
                 f"开发版  {_short(dev['deployed_revision'])}  分支 {dev['branch']}={_short(dev['branch_revision'])}  :{dev['port']} ")
              + (up if dev["healthy"] else down))
        if live_ui.get("active"):
            health = _health(live_ui.get("healthy"))
            print(tr(f"live-ui on   {live_ui['url']} (pid {live_ui['pid']}, {health})  {live_ui['web_dir']}",
                     f"live-ui 已开启  {live_ui['url']}（PID {live_ui['pid']}，{health}）  {live_ui['web_dir']}"))
        else:
            print(tr("live-ui off  (run `openprogram dev live start` for instant HMR)",
                     "live-ui 已关闭（运行 `openprogram dev live start` 启用即时 HMR）"))
        pending = value["undeployed"]
        if pending:
            print(tr(f"\n{len(pending)} commit(s) on {dev['branch']} not deployed yet:",
                     f"\n{dev['branch']} 上有 {len(pending)} 个提交还没部署："))
            for item in pending[:20]:
                print(f"  {item['sha'][:10]}  {item['subject']}")
        return 0
    except instances.InstanceError as exc:
        print(tr(f"error: {exc}", f"错误：{exc}"), file=sys.stderr)
        return 1
