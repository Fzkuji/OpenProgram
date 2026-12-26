"""The connection methods commands run through, ``ssh``, ``wsl`` and ``docker``, as machine kinds.

Their settings, check, labels and the refusal of an SSH target that is this
computer. How commands run through them is ``openprogram.host.backend``'s
(``SHELLS``); the kinds registry loads this module (``kinds._load``).
"""
from __future__ import annotations

import subprocess
import sys

from openprogram.host._platform.language import Both
from openprogram.host.backend import wsl
from openprogram.host.backend import DEFAULT_DOCKER_IMAGE
from openprogram.host.backend.mesh import MeshExecutionBackend
from openprogram.host.backend.ssh import SshBackend
from openprogram.host.machines import here
from openprogram.host.machines.kinds import Kind, KindError, register


def _docker_settings(settings: dict) -> dict:
    return {**settings, "image": str(settings.get("image") or "").strip() or DEFAULT_DOCKER_IMAGE}


def _connected(lines: list[str]) -> Both:
    """The machine answered, with the folder it answered from."""
    folder = f" · {lines[-1]}" if lines else ""
    return Both("Connected" + folder, "已连接" + folder)


def _check_ssh(machine) -> tuple[bool, str]:
    backend = SshBackend(machine.connection.get("target"), machine.connection.get("workdir"))
    result = backend.run("pwd; uname -s 2>/dev/null || true", timeout=20)
    if result.exit_code == 0:
        lines = result.stdout.strip().splitlines()
        if len(lines) > 1 and (system := here.system_name(lines[-1])):
            from openprogram.host.machines import note_host
            note_host(machine.id, system=system)
            lines.pop()
        return True, _connected(lines)
    return False, result.stderr.strip()[:500] or Both(f"ssh exited {result.exit_code}", f"ssh 以退出码 {result.exit_code} 结束")


def _check_wsl(machine) -> tuple[bool, str]:
    """Whether the distribution is installed and, while it runs, answers.

    A stopped distribution counts as connected and stays stopped: these checks
    repeat, and each would start the virtual machine again. The first command
    in it starts it.
    """
    distro = str(machine.connection.get("distro"))
    reason = wsl.unavailable(distro)
    if reason:
        return False, reason
    from openprogram.host.machines import note_host
    note_host(machine.id, system="linux")
    if not wsl.is_running(distro):
        return True, Both("Installed; starts when it is used", "已安装，使用时启动")
    result = wsl.WslBackend(distro, machine.connection.get("workdir")).run("pwd", timeout=20)
    if result.exit_code == 0:
        return True, _connected(result.stdout.strip().splitlines())
    if result.timed_out:
        return False, Both("the distribution did not answer within 20s", "发行版在 20 秒内没有响应")
    return False, result.stderr.strip()[:500] or Both(f"wsl.exe exited {result.exit_code}",
                                                      f"wsl.exe 以退出码 {result.exit_code} 结束")


def _admit_wsl(settings: dict) -> None:
    reason = wsl.unavailable(str(settings.get("distro") or ""))
    if reason:
        raise KindError(reason)


def _wsl_where(settings: dict) -> str:
    """The distribution, with the folder a conversation starts in when one is set."""
    distro, workdir = str(settings.get("distro") or ""), str(settings.get("workdir") or "")
    return f"{distro}:{workdir}" if distro and workdir else distro


#: Offered on Windows only, where ``wsl.exe`` is.
WSL = Kind(
    name="wsl", label="WSL distribution", label_zh="WSL 发行版",
    settings={
        "type": "object",
        "description": "Commands and files of a conversation are in a Linux distribution on this computer.",
        "x-zh": {"description": "对话的命令和文件在这台电脑的一个 Linux 发行版里。"},
        "properties": {
            "distro": {"type": "string", "title": "Distribution", "pattern": r"^[A-Za-z0-9_][A-Za-z0-9._-]*$",
                       "description": "A name that wsl --list shows",
                       "x-zh": {"title": "发行版", "description": "wsl --list 显示的名称"},
                       "examples": ["Ubuntu"]},
            "workdir": {"type": "string", "title": "Linux folder", "pattern": r"^[/~]",
                        "description": "The folder in it where choosing a project folder starts",
                        "x-zh": {"title": "Linux 文件夹", "description": "在发行版里选择项目文件夹时的起始路径"},
                        "examples": ["~/work"]},
        },
        "required": ["distro"],
    },
    check=_check_wsl, admit=_admit_wsl, where=_wsl_where)


def wsl_distributions_to_add() -> list[str]:
    """Installed distributions that no configured machine reaches, the default one first."""
    from openprogram.host.machines import list_machines
    names = wsl.distributions()
    if not names:
        return []
    taken = {str(machine.connection.get("distro")).casefold()
             for machine in list_machines() if machine.method == "wsl" and machine.connection}
    return [name for name in names if name.casefold() not in taken]


def _check_docker(machine) -> tuple[bool, str]:
    try:
        proc = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except FileNotFoundError:
        return False, Both("Docker is not installed (docker CLI not on PATH)", "没有安装 Docker（PATH 中没有 docker 命令）")
    except subprocess.TimeoutExpired:
        return False, Both("Docker did not answer within 20s", "Docker 在 20 秒内没有响应")
    if proc.returncode != 0:
        return False, proc.stderr.strip()[:500] or Both("Docker is not running", "Docker 没有运行")
    version, image = proc.stdout.strip(), machine.connection.get("image")
    return True, Both(f"Docker {version} · image {image}", f"Docker {version} · 镜像 {image}")


def ssh_host(target: str) -> str:
    """The host an SSH target names: ``user@host``, ``ssh://user@host:port`` or a bare host."""
    text = str(target or "").strip()
    if text.lower().startswith("ssh://"):
        from urllib.parse import urlsplit
        return urlsplit(text).hostname or ""
    return text.rsplit("@", 1)[-1].strip("[]")


def _ssh_port(target: str) -> int | None:
    """The port an ``ssh://`` target names, or None."""
    if not target.lower().startswith("ssh://"):
        return None
    from urllib.parse import urlsplit
    try:
        return urlsplit(target).port
    except ValueError:
        return None


def _admit_ssh(settings: dict) -> None:
    target = str(settings.get("target") or "")
    if _ssh_port(target) not in (None, 22):
        # Another port is another sshd: on a loopback address, a virtual machine or a container whose port is
        # forwarded here, each with its own operating system.
        return
    if here.is_this_computer(ssh_host(target)):
        raise KindError(Both(f"Refused: the SSH target {target} is this computer, which is built in and runs "
                             "commands without being added as a machine.",
                             f"已拒绝：SSH 目标 {target} 就是这台电脑。这台电脑是内置的，不添加为机器也能运行命令。"))


def _check_mesh(machine) -> tuple[bool, str]:
    conn = machine.connection or {}
    nid = str(conn.get("node_id") or "").strip()
    pid = str(conn.get("project_id") or "default").strip() or "default"
    if not nid:
        return False, Both("mesh peer node_id is not configured", "没有设置对端的 node_id")
    result = MeshExecutionBackend(
        node_id=nid,
        project_id=pid,
        route=conn.get("route") or None,
        token=conn.get("token") or None,
        timeout_s=10.0,
    ).run("pwd", timeout=10.0)
    if result.exit_code == 0:
        return True, _connected(result.stdout.strip().splitlines())
    return False, result.stderr.strip()[:500] or Both(f"mesh exited {result.exit_code}",
                                                      f"mesh 以退出码 {result.exit_code} 结束")


def _ssh_where(settings: dict) -> str:
    """The host, with the folder a conversation starts in when one is set: ``me@devbox:/srv/app``."""
    target, workdir = str(settings.get("target") or ""), str(settings.get("workdir") or "")
    return f"{target}:{workdir}" if target and workdir else target


def _register_methods() -> None:
    register(Kind(
        name="ssh", label="SSH host", label_zh="SSH 主机",
        settings={
            "type": "object",
            "description": "Uses your ssh config and keys; password prompts are not supported.",
            "x-zh": {"description": "使用你的 ssh 配置和密钥；不支持输入密码。"},
            "properties": {
                "target": {"type": "string", "title": "SSH target", "pattern": r"^[^-\s]\S*$",
                           "description": "user@host, or a host from ~/.ssh/config",
                           "x-zh": {"title": "SSH 目标", "description": "user@host，或 ~/.ssh/config 里的主机"},
                           "examples": ["me@devbox"]},
                "workdir": {"type": "string", "title": "Remote folder", "pattern": r"^[/~]",
                            "description": "The absolute remote folder where choosing a project folder starts",
                            "x-zh": {"title": "远程文件夹", "description": "在这台机器上选择项目文件夹时的起始绝对路径"},
                            "examples": ["/home/me/work"]},
            },
            "required": ["target"],
        },
        check=_check_ssh, admit=_admit_ssh, where=_ssh_where))
    if sys.platform == "win32":
        register(WSL)
    register(Kind(
        name="docker", label="Docker container", label_zh="Docker 容器",
        settings={
            "type": "object",
            "description": "Each conversation gets its own container; the conversation's folders are mounted "
                           "at the same paths.",
            "x-zh": {"description": "每个对话有自己的容器；对话的文件夹挂载在相同路径。"},
            "properties": {
                "image": {"type": "string", "title": "Image", "pattern": r"^[^-\s]\S*$",
                          "description": "The Docker image each conversation's container starts from",
                          "x-zh": {"title": "镜像", "description": "每个对话的容器所用的 Docker 镜像"},
                          "default": DEFAULT_DOCKER_IMAGE, "examples": [DEFAULT_DOCKER_IMAGE]},
            },
        },
        check=_check_docker, normalize=_docker_settings,
        where=lambda settings: str(settings.get("image") or DEFAULT_DOCKER_IMAGE)))
    register(Kind(
        name="mesh",
        label="Paired Mesh Computer",
        label_zh="已配对协同电脑",
        paired=True,
        settings={
            "type": "object",
            "description": "Executes commands and project files on a paired OpenProgram peer over direct HTTP or E2EE relay.",
            "x-zh": {"description": "通过直连或端到端加密中继在已配对的 OpenProgram 电脑上协同执行命令与读写文件。"},
            "properties": {
                "node_id": {
                    "type": "string",
                    "title": "Peer node ID",
                    "x-zh": {"title": "节点 ID", "description": "已配对协同电脑的节点标识"},
                },
                "project_id": {
                    "type": "string",
                    "title": "Project ID",
                    "default": "default",
                    "x-zh": {"title": "项目 ID", "description": "远端电脑上的共享项目 ID"},
                },
                "route": {
                    "type": "string",
                    "title": "Direct origin",
                    "x-zh": {"title": "直连地址", "description": "可选的对端 HTTP(S) 源地址"},
                },
            },
            "required": ["node_id"],
        },
        check=_check_mesh,
        where=lambda s: f"mesh://{s.get('node_id', '')}/{s.get('project_id', 'default')}"))


_register_methods()
