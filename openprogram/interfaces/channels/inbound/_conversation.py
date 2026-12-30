"""Inbound-message → agent-session dispatcher.

Each channel backend calls :func:`dispatch_inbound` for every incoming
external message. 该函数协调:

  1. 路由 ``(channel, account_id, peer)`` 到具体 agent (binding / alias)
  2. 算出 session_key (按 agent.session_scope + reset policy)
  3. 加载 / 创建 session (SessionDB)
  4. 跑 agent turn (process_user_turn)
  5. 可选 progress streaming: 实时编辑占位消息显示工具进度
  6. 把消息持久化 + 给 webui WS 推一份

子模块拆分:

  _session_store.py    session 路径、创建、加载、保存、默认标题
  _session_routing.py  session_key 计算 + reset policy
  _broadcast.py        webui WS push

本文件只承担 dispatch_inbound 主流程 + progress streaming state (跟
dispatch 流程紧绑, 不适合拆出去因为需要在 closure 里共享 state).
"""
from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
import logging
import os
import threading
import time
import uuid
from typing import Callable, Iterator, Optional, Sequence

from openprogram.host._platform.language import chinese_of, current, tr
from openprogram.host._platform.language import said as _said
from openprogram.state.messages.failure_text import headline
from openprogram.runtime.events import emit_ws_frame as _emit_ws_frame
from openprogram.runtime.execution.branch_holder import BranchTaken, Claim, take
from openprogram.state.messages.call_state import WORDS, state_of_call
from openprogram.runtime.agent_registry import manager as _agents
from openprogram.interfaces.channels.delivery import _format
from openprogram.interfaces.channels import bindings as _bindings
from openprogram.interfaces.channels._broadcast import (
    broadcast_channel_turn as _broadcast_channel_turn,
    poke_live_webui as _poke_live_webui,
)
from openprogram.interfaces.channels.inbound._attachments import keep_with_conversation
from openprogram.interfaces.channels.inbound._session_routing import (
    apply_reset_policy as _apply_reset_policy,
    current_session_key as _current_session_key,
    session_key_for_agent as _session_key_for_agent,
    start_new_generation,
)
from openprogram.interfaces.channels.inbound._session_store import (
    load_or_init_session as _load_or_init_session,
)


# ---------------------------------------------------------------------------
# Per-session 串行化
# ---------------------------------------------------------------------------

# 同 session 串行队列: session_key → [Lock, refcount]. dispatcher 对同一
# session 的并发 turn 没有锁, 两条消息同时到会交错写库. 锁在 turn 全程
# 持有, 同 session 的下一条消息排队, 不同 session 并行; 引用计数归零时
# 回收表项, 防止长期运行内存无限增长.
_log = logging.getLogger(__name__)

_REPLIES = {
    #: 一轮被 ``/stop`` 停下, 又没有可发的文本时, 占位变成这句.
    "stopped": ("Stopped.", "已停止。"),
    #: 回复只有附件、没有文字时, 占位变成这句.
    "files_sent": ("The files are sent.", "文件已发送。"),
    #: 一轮停在审批或提问上, 请求本身由 _question_bridge 另发一条.
    "waiting": ("⏸ Waiting for your answer to the request below; it goes on after that.", "⏸ 等你处理下面的请求，处理后会继续。"),
    #: 只能在电脑上完成的系统授权.
    "system_access": ("⏸ Open OpenProgram on the computer and grant the system permission; it goes on after that.",
                      "⏸ 需要在电脑上打开 OpenProgram 授予系统权限，授权后会继续。"),
    #: 在别处被暂停.
    "paused": ("⏸ Paused. When it goes on, the reply comes here.", "⏸ 已暂停，继续运行后回复会发到这里。"),
    #: 占位已经发出、轮次还没准入时 worker 要停: 消息留给下次启动.
    "restarting": ("OpenProgram is restarting and answers this message afterwards.", "OpenProgram 正在重启，重启后会回答这条消息。"),
    "busy": ("This conversation is handling another message, so this one was not given to it. Send it again when that has ended.",
             "这个对话正在处理别的消息，这条没有发给它。请等它结束后再发一次。"),
    #: 会话被占着（比如正在加载或搬动）、等不到它时回这句: 消息没进对话, 可以重发.
    "locked": ("This conversation cannot be opened right now, so this message was not given to it. Send it again in a moment.",
               "这个对话暂时打不开，这条没有发给它。请稍后再发一次。"),
    "empty": ("(empty reply)", "（回复为空）"),
}


def fixed_reply(name: str) -> str:
    """One of the fixed replies, in the language of the chat (:mod:`._language`)."""
    return tr(*_REPLIES[name])


def _error_line(e: BaseException) -> str:
    """A failure as a reply: a refusal of OpenProgram itself is a sentence for the sender as it stands."""
    return tr("[error] ", "[错误] ") + (_said(e) if chinese_of(e) else f"{type(e).__name__}: {e}")


_SESSION_LOCKS: OrderedDict[str, list] = OrderedDict()
_SESSION_LOCKS_GUARD = threading.Lock()
_MAX_IDLE_SESSION_LOCKS = 256


def _prune_idle_session_locks_locked() -> None:
    if len(_SESSION_LOCKS) <= _MAX_IDLE_SESSION_LOCKS:
        return
    for key, entry in list(_SESSION_LOCKS.items()):
        if len(_SESSION_LOCKS) <= _MAX_IDLE_SESSION_LOCKS:
            break
        if entry[1] <= 0 and not entry[0].locked():
            _SESSION_LOCKS.pop(key, None)


def _default_session_lock_for(session_key: str) -> threading.Lock:
    with _SESSION_LOCKS_GUARD:
        entry = _SESSION_LOCKS.get(session_key)
        if entry is None:
            entry = [threading.Lock(), 0]
            _SESSION_LOCKS[session_key] = entry
            _prune_idle_session_locks_locked()
        else:
            _SESSION_LOCKS.move_to_end(session_key)
        return entry[0]


_session_lock_for = _default_session_lock_for


@contextmanager
def _acquire_session_lock(
    session_key: str,
    *,
    blocking: bool = True,
    timeout: float | None = None,
):
    """Acquire the per-session lock with refcounted map cleanup on release."""
    if _session_lock_for is not _default_session_lock_for:
        lock = _session_lock_for(session_key)
        entry = None
    else:
        with _SESSION_LOCKS_GUARD:
            entry = _SESSION_LOCKS.get(session_key)
            if entry is None:
                entry = [threading.Lock(), 0]
                _SESSION_LOCKS[session_key] = entry
            entry[1] += 1
            lock = entry[0]
    acquired = False
    try:
        if not blocking:
            acquired = lock.acquire(blocking=False)
        elif timeout is not None:
            acquired = lock.acquire(timeout=timeout)
        else:
            acquired = lock.acquire()
        yield acquired
    finally:
        if acquired:
            lock.release()
        if entry is not None:
            with _SESSION_LOCKS_GUARD:
                cur = _SESSION_LOCKS.get(session_key)
                if cur is entry:
                    entry[1] -= 1
                    if entry[1] <= 0:
                        _SESSION_LOCKS.pop(session_key, None)


# ---------------------------------------------------------------------------
# 会话的分支
# ---------------------------------------------------------------------------

# 一条分支同一时间只跑一轮. 上面的锁只管 channel 之间; App 里打字发起的轮次
# 和 channel 轮次都先取得同一个 claim. 等太久就回一句 "忙", 而不是让发消息的
# 人一直等到另一轮结束.
RUN_SLOT_WAIT_SECONDS = 30.0
#: How often a message left by a restart asks whether the restart has decided.
RESTART_POLL_SECONDS = 0.5
#: Upper bound on waiting for startup recovery / a stuck turn after restart so
#: the channel worker thread cannot stay pinned indefinitely.
RESTART_MAX_WAIT_SECONDS = 300.0


def _take_branch(session_key: str, owner: str, *, ambient: bool = False) -> Claim:
    """取得会话选中分支的 claim, 最多等 ``RUN_SLOT_WAIT_SECONDS``; 房间事件一点不等.

    取不到时抛 ``BranchTaken``; 等不到会话锁时抛 ``SessionLockTimeout``
    (分支可能是空的, 只是会话被占着)."""
    from openprogram.runtime.conversation.run_control import is_worker_draining
    return take(session_key, owner=owner, wait=0.0 if ambient else RUN_SLOT_WAIT_SECONDS,
                at_once=ambient, give_up=is_worker_draining)


def _take_after_restart(
    session_key: str,
    owner: str,
    *,
    max_wait_s: float = RESTART_MAX_WAIT_SECONDS,
) -> Claim:
    """:func:`_take_branch` for a message that waited behind a turn when the
    worker stopped.

    A message admitted while the restart still decides about that turn would
    replace it (``recovery/restart.py``), and it waits for the turn as long
    as it would have without a restart. Not while the turn itself waits for
    the person: then it is answered "busy" like any other message."""
    from openprogram.runtime.conversation.run_control import is_worker_draining
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.branch_holder import WAITING
    from openprogram.runtime.execution.recovery import restart

    store = default_store()
    deadline = time.monotonic() + max(0.0, max_wait_s)
    while not is_worker_draining():
        if time.monotonic() >= deadline:
            break
        if restart.conversation_settling(store, session_key):
            time.sleep(RESTART_POLL_SECONDS)
            continue
        try:
            claim = _take_branch(session_key, owner)
        except BranchTaken as taken:
            # Without a holder the conversation is being deleted: no wait helps.
            if taken.holder is None or taken.holder.state == WAITING:
                raise
            continue
        # Startup recovery may have found the turn cut off just now.
        if not restart.conversation_settling(store, session_key):
            return claim
        claim.release()
    raise BranchTaken(session_key)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def dispatch_inbound(
    *,
    channel: str,
    account_id: str,
    peer_kind: str,
    peer_id: str,
    user_text: str,
    user_display: str = "",
    speaker_id: str | None = None,
    speaker_display: str | None = None,
    progress_stream: bool = False,
    attachments: Optional[list[dict]] = None,
    block_stream: bool = False,
    ambient: bool = False,
    memory_mode: str = "on",
    thread_id: Optional[str] = None,
    room_full_access: bool = False,
    on_busy: Optional[Callable[[], None]] = None,
    on_session_locked: Optional[Callable[[], None]] = None,
    request_id: Optional[str] = None,
    on_admitted: Optional[Callable[[], None]] = None,
    left_by_restart: bool = False,
) -> Optional[str]:
    """End-to-end inbound handling.

    ``attachments`` — TurnRequest.attachments 形状的 image block 列表
    (base 已下载落盘并转好 base64), 直接透传给 dispatcher; None = 无.

    ``progress_stream=False`` (default): 旧行为, 返回完整 assistant reply
    字符串供 adapter 自己发. 调用方拿到字符串后用 platform SDK / outbound
    发回去.

    ``progress_stream=True``: 进入 streaming 模式. dispatch 内部会:
       1. 先在目标 chat 发一条占位消息 "⏳ working...", 拿到 message_id
       2. 接 dispatcher emit 的 stream envelope, 按 tool 事件实时 edit 占位
          ("⚙ bash" → "✓ bash" → "⚙ read" → ...), 节流 1s 一次
       3. 最终用完整 reply edit 占位 (超长则占位放第一段 + 尾段发新消息)
       4. 返回 None 表示 adapter 不需要再发 reply
    任何 streaming 步骤失败 (占位发不出 / 平台不支持 edit / WeChat) 都会
    无声降级回非 streaming 行为, 返回 reply 字符串.

    ``block_stream=True`` (不能 edit 的平台, 即 WeChat): 没有占位消息时
    回复边生成边按段落发出 (见 :class:`_BlockStreamer`), 工具调用前写
    的那句话也会先发出去; 全部发完返回 None.

    ``ambient=True`` (群里没点名机器人的房间事件): 不发占位、不分段,
    最终回复只留在记录里, 返回 None; agent 要开口得调 ``chat_send``.

    ``memory_mode`` — 房间的 ``/memory`` 设置 (``on`` / ``read`` /
    ``off``), 经 ``memory_policy_override`` 收窄这一轮的记忆.

    ``thread_id`` — 入站消息所在的 thread (Slack ``thread_ts`` /
    Telegram 论坛话题). 占位、回复、文件都发回这个 thread; 不参与
    session 路由.

    ``room_full_access`` — 群聊发信人在 :mod:`._access` 里的结果是
    ``full``. 只对群聊有意义; 不传就按只能聊天算.

    ``on_busy`` — 会话忙、这条消息没开启一轮时调用一次.

    ``on_session_locked`` — 拿到 session 锁、轮次即将开始时调用一次,
    同一 peer 的下一条消息从这时起才能往下走.

    ``request_id`` — 这条消息在准入时记下的 ``client_request_id``. 同一条
    消息已经准入过就什么也不做. ``on_admitted`` 在准入落盘后调用一次.
    Worker 正在停止时不再准入它, 抛 ``_journal.LeftForNextStart``.

    ``left_by_restart`` — 这条消息在重启前就排着队: 重启要接着跑的那一轮
    先跑完, 它再开始.

    Otherwise never raises into the channel's poll loop — any failure (no
    provider configured, runtime crash, etc.) is flattened into an
    error-shaped reply string that the bot can surface to the user
    rather than silently dropping the message.
    """
    peer = {"kind": peer_kind or "direct", "id": str(peer_id)}

    # 事件层 tap：外部消息进来了（B 类，不属于任何 turn）。懒 import 防循环。
    from openprogram.runtime.events import emit_safe
    emit_safe("channel.message_inbound", "user",
              {"channel": channel, "peer_kind": peer["kind"],
               "chars": len(user_text or "")})

    route = _route(channel, account_id, peer)
    if isinstance(route, str):
        return route
    agent_id, session_key, _base_key = route

    # ---- /answer · /decline 文本命令拦截 -------------------------------
    # 函数 runtime.ask 在本 channel 会话里挂了个待答问题，用户用一条
    # /answer <qid> <choice> 文本消息回答（聊天软件没有网页那种问题卡片）。
    # 命中且该 qid 属于本 session 才 resolve 并回执，不走 agent dispatch；
    # 否则（不是命令 / qid 不属于本 session）返回 None，照常进 agent。
    _question_actor = _channel_authority(
        channel, account_id, speaker_id or "", speaker_display or user_display, peer,
        room_full_access,
    )
    _question_actor.update({
        "session_ids": [session_key],
        "execution_actions": ["execution.wait.answer", "execution.wait.decline"],
    })
    from openprogram.interfaces.channels.inbound._question_commands import (
        not_yours_reply, try_handle_question_command,
    )
    from openprogram.interfaces.channels.inbound import _active_turns
    _running = _active_turns.get(session_key)
    if (_running is not None and _running.peer_kind != "direct"
            and _running.speaker_id != (speaker_id or "")
            and (user_text or "").lstrip().lower().startswith(("/answer", "/decline"))):
        # 群里一轮停在提问上时, 只有发起这一轮的人能回答.
        return not_yours_reply()
    _receipt = try_handle_question_command(
        user_text, session_key, actor=_question_actor,
    )
    if _receipt is not None:
        return _receipt

    # ---- 同 session 串行 ------------------------------------------------
    # /answer·/decline 必须在锁外处理 (上面已 return): turn 停在
    # runtime.ask 时持锁等待, /answer 若也抢锁就自死锁.
    with _acquire_session_lock(session_key, blocking=not ambient) as acquired:
        if not acquired:
            # 房间事件没人在等回复: 这个会话正有一轮在跑就跳过, 一点不等.
            if on_busy is not None:
                on_busy()
            _log.info("[%s:%s] room event skipped: conversation busy", channel, account_id)
            return None
        if on_session_locked is not None:
            on_session_locked()
        user_text = keep_with_conversation(session_key, user_text)
        return _run_session_turn(
            channel=channel, account_id=account_id, peer=peer,
            peer_id=peer_id, user_text=user_text,
            user_display=user_display, speaker_id=speaker_id,
            speaker_display=speaker_display, progress_stream=progress_stream,
            agent_id=agent_id, session_key=session_key,
            attachments=attachments, block_stream=block_stream,
            ambient=ambient, memory_mode=memory_mode, thread_id=thread_id,
            room_full_access=room_full_access, on_busy=on_busy,
            request_id=request_id, on_admitted=on_admitted,
            left_by_restart=left_by_restart,
        )


def research_file(*, channel: str, account_id: str, peer_kind: str, peer_id: str, form: str, folder: str) -> str:
    """``/research report pdf``: 把最近的报告写进 ``folder``, 返回文件路径; 没有报告或做不出来时抛出可以给用户看的
    ``ResearchError``."""
    from openprogram.host.resources.page_pdf import NoBrowser
    from openprogram.programs.tools.knowledge.research import control, export
    from openprogram.programs.tools.knowledge.research.state import ResearchError
    route = _route(channel, account_id, {"kind": peer_kind or "direct", "id": str(peer_id)}, rotate=False)
    if isinstance(route, str):
        raise ResearchError(route)
    item = control.current(route[1])
    report = control.read_report(route[1], item["id"]) if item else None
    if report is None:
        raise ResearchError("This research has no report yet.", "这项研究还没有报告。")
    try:
        content = export.export(report, form, report.get("language") or "en")
    except NoBrowser as exc:
        raise ResearchError(str(exc), "生成 PDF 需要 Chrome、Edge 或 Chromium，运行 OpenProgram 的电脑上没有安装。"
                                      "可以用 /research report html 得到网页。") from exc
    path = os.path.join(folder, export.file_name(report, form))
    with open(path, "wb") as file:
        file.write(content)
    return path


def _channel_authority(
    channel: str, account_id: str, speaker_id: str, display: str, peer: dict,
    room_full_access: bool,
) -> dict:
    """账号的 ``sender_access`` (默认 ``owner``) 是上限, ``paired`` 把私聊和
    群聊都收窄成只能回复和用记忆. 群里还要发信人在 full 名单上才和主人同权."""
    from openprogram.runtime.permissions.authority import (
        channel_owner_authority, paired_channel_authority,
    )
    from openprogram.interfaces.channels.accounts import sender_access
    room = (peer.get("kind") or "direct") != "direct"
    if sender_access(channel, account_id) == "owner" and (room_full_access or not room):
        return channel_owner_authority(channel, account_id, speaker_id, display)
    return paired_channel_authority(channel, account_id, speaker_id, display)


def _route(channel: str, account_id: str, peer: dict, *, rotate: bool = True):
    """路由: alias > binding. 返回 ``(agent_id, session_key, base_key)``;
    base_key 是重置前的 key (alias 会话固定, 为 None). 出错时返回一条
    给用户看的错误文本. ``rotate=False`` 只看当前 key, 不触发 idle 重置."""
    from openprogram.runtime.agent_registry import session_aliases as _aliases
    alias = _aliases.lookup(channel, account_id, peer)
    if alias is not None:
        agent_id, session_key = alias
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.session_store import shared as _session_shared

        root_path = getattr(default_db(), "root_path", None)
        if root_path and _session_shared.is_deleted(root_path, session_key):
            _aliases.detach_session(session_key)
        else:
            if _agents.get(agent_id) is None:
                return tr(f"[unknown agent {agent_id!r}] — alias points at a deleted agent.",
                          f"[没有 Agent {agent_id!r}] 这个聊天绑定的 Agent 已删除。")
            return agent_id, session_key, None
    try:
        agent_id = _bindings.route(channel, account_id, peer)
    except Exception as e:  # noqa: BLE001
        return tr("[routing error] ", "[路由错误] ") + f"{type(e).__name__}: {e}"
    if not agent_id:
        return tr("[no agent configured] Run `openprogram agents add main` and configure a provider.",
                  "[没有配置 Agent] 请在电脑上运行 `openprogram agents add main` 并配置模型服务。")
    agent = _agents.get(agent_id)
    if agent is None:
        return tr(f"[unknown agent {agent_id!r}] — binding points at a deleted agent.",
                  f"[没有 Agent {agent_id!r}] 这个账号绑定的 Agent 已删除。")
    base_key = _session_key_for_agent(agent, channel, account_id, peer)
    resolve_key = _apply_reset_policy if rotate else _current_session_key
    return agent_id, resolve_key(agent, base_key), base_key


def start_new_conversation(
    *, channel: str, account_id: str, peer_kind: str, peer_id: str,
) -> str:
    """``/new`` · ``/reset``: 这个 peer 之后的消息进一个新会话. 旧会话
    原样留在库里 (网页侧栏照常能看). 返回给用户的回执."""
    peer = {"kind": peer_kind or "direct", "id": str(peer_id)}
    route = _route(channel, account_id, peer)
    if isinstance(route, str):
        return route
    agent_id, _session_key, base_key = route
    if base_key is None:
        return tr("This chat is bound to one conversation and cannot start another.", "这个聊天固定绑定在一个对话上，不能重开。")
    # 这个锁在一轮期间一直被持有, 不限时等就等于等这一轮跑完.
    with _acquire_session_lock(_session_key, timeout=RUN_SLOT_WAIT_SECONDS) as acquired:
        if not acquired:
            return fixed_reply("busy")
        start_new_generation(_agents.get(agent_id), base_key)
    return tr("✓ A new conversation has started, without what came before.", "✓ 已开始新对话，之前的内容不会带进来。")


def stop_current_work(
    *, channel: str, account_id: str, peer_kind: str, peer_id: str,
) -> str:
    """``/stop``: 取消这个聊天当前的工作. 不拿会话锁 — 正在跑的轮次全程
    持有它. 只读路由: 一条 /stop 不能让 idle 重置开出新会话, 否则正在跑的
    轮次反而找不到了; 跑到一半跨过 daily 重置的轮次靠 active_turns 找到."""
    peer = {"kind": peer_kind or "direct", "id": str(peer_id)}
    route = _route(channel, account_id, peer, rotate=False)
    if isinstance(route, str):
        return route
    from openprogram.interfaces.channels.inbound import _active_turns
    from openprogram.runtime.execution.run_control import cancel_session_executions
    session_keys = {route[1], *_active_turns.sessions_for_peer(channel, account_id, peer_id)}
    try:
        stopped = [item for key in session_keys for item in cancel_session_executions(key)]
    except Exception as e:  # noqa: BLE001
        # 这条命令在 handle_inbound 的线程里跑, 抛出去用户什么也收不到.
        _log.exception("[%s:%s] /stop failed", channel, account_id)
        return _error_line(e)
    return tr("✓ The work in progress is stopped.", "✓ 已停止正在进行的任务。") if stopped else tr(
        "Nothing is in progress.", "现在没有正在进行的任务。")


def continue_after_limit(
    *, channel: str, account_id: str, peer_kind: str, peer_id: str, arg: str,
) -> str:
    """``/continue``: 让用量限制打断的对话继续, 或取消自动继续. 路由和 /stop 一样只读."""
    route = _route(channel, account_id, {"kind": peer_kind or "direct", "id": str(peer_id)}, rotate=False)
    if isinstance(route, str):
        return route
    from openprogram.interfaces.channels.inbound import _limits
    try:
        return _limits.continue_command(route[1], arg)
    except Exception as e:  # noqa: BLE001
        _log.exception("[%s:%s] /continue failed", channel, account_id)
        return _error_line(e)


def pull_requests(*, channel: str, account_id: str, peer_kind: str, peer_id: str, arg: str) -> str:
    """``/pull-requests``: 这个对话的项目文件夹所在仓库的拉取请求. 路由和 /stop 一样只读."""
    route = _route(channel, account_id, {"kind": peer_kind or "direct", "id": str(peer_id)}, rotate=False)
    if isinstance(route, str):
        return route
    from openprogram.operations.pull_request_command import run
    try:
        return run(arg, session_id=route[1])
    except Exception as e:  # noqa: BLE001
        _log.exception("[%s:%s] /pull-requests failed", channel, account_id)
        return _error_line(e)


def routine(*, channel: str, account_id: str, peer_kind: str, peer_id: str, arg: str) -> tuple[str, str]:
    """``/routine``: ``(回执, 交给模型的正文)``, 只有一个非空. 路由和 /stop 一样只读."""
    route = _route(channel, account_id, {"kind": peer_kind or "direct", "id": str(peer_id)}, rotate=False)
    if isinstance(route, str):
        return route, ""
    from openprogram.programs.tools.jobs.routine_command import routine_handler
    try:
        out = routine_handler({"session_id": route[1]}, arg)
    except Exception as e:  # noqa: BLE001
        _log.exception("[%s:%s] /routine failed", channel, account_id)
        return _error_line(e), ""
    return str(out.get("text") or ""), str(out.get("send_text") or "")


def research(*, channel: str, account_id: str, peer_kind: str, peer_id: str, user_display: str, arg: str) -> tuple[str, str]:
    """``/research``: ``(回执, 交给模型的正文)``, 只有一个非空.

    会开启一轮的写法和普通消息一样路由 (到期就换新会话), 这样研究记录和随后那一轮在同一个会话里;
    其余写法和 /stop 一样只读路由."""
    from openprogram.programs.tools.knowledge.research.command import begins_question, research_command
    peer = {"kind": peer_kind or "direct", "id": str(peer_id)}
    begins = begins_question(arg) or arg.strip().lower() in ("start", "continue")
    route = _route(channel, account_id, peer, rotate=begins)
    if isinstance(route, str):
        return route, ""
    agent_id, session_key, _base = route
    try:
        if begins:
            # 研究记录是会话的文档: 会话先建好, 才带着平台和联系人的信息.
            _load_or_init_session(agent_id=agent_id, session_key=session_key, channel=channel,
                                  account_id=account_id, peer=peer, user_display=user_display)
        out = research_command({"session_id": session_key, "scoped": True}, arg)
    except Exception as e:  # noqa: BLE001
        _log.exception("[%s:%s] /research failed", channel, account_id)
        return _error_line(e), ""
    return str(out.get("text") or ""), str(out.get("send_text") or "")


def _already_admitted(session_key: str, request_id: str) -> bool:
    from openprogram.runtime.execution import default_store
    return default_store().execution_for_request(session_key, request_id) is not None


def _stopped_on_request(store, execution_id: str) -> bool:
    from openprogram.runtime.execution.model import ExecutionStatus
    execution = store.get_execution(execution_id)
    return execution is not None and execution.status in (
        ExecutionStatus.CANCELLING, ExecutionStatus.CANCELLED,
    )


def _empty_reply_text(store, execution_id: str) -> str:
    """A turn with no text: stopped on request, or the model said nothing."""
    return fixed_reply("stopped" if _stopped_on_request(store, execution_id) else "empty")


def _run_session_turn(
    *,
    channel: str,
    account_id: str,
    peer: dict,
    peer_id: str,
    user_text: str,
    user_display: str,
    speaker_id: str | None,
    speaker_display: str | None,
    progress_stream: bool,
    agent_id: str,
    session_key: str,
    attachments: Optional[list[dict]] = None,
    block_stream: bool = False,
    ambient: bool = False,
    memory_mode: str = "on",
    thread_id: Optional[str] = None,
    room_full_access: bool = False,
    on_busy: Optional[Callable[[], None]] = None,
    request_id: Optional[str] = None,
    on_admitted: Optional[Callable[[], None]] = None,
    left_by_restart: bool = False,
) -> Optional[str]:
    """路由已完成、session 锁已持有 — 跑一个完整 turn: load session →
    agent turn → 持久化 → broadcast. 返回值语义同 dispatch_inbound.

    先取得会话的分支: 取不到时这条消息不开启一轮. 房间事件没人在等
    回复, 不等也不回话."""
    from openprogram.interfaces.channels.inbound import _active_turns
    from openprogram.interfaces.channels.inbound._journal import LeftForNextStart
    from openprogram.runtime.conversation.run_control import is_worker_draining
    from openprogram.state.store.session.files.session_lock import SessionLockTimeout
    owner = uuid.uuid4().hex[:12]
    on_busy = on_busy or (lambda: None)
    if request_id and _already_admitted(session_key, request_id):
        # Worker 在准入之后、消息文件删掉之前停了; 那一轮由执行恢复接着跑.
        return None
    try:
        claim = _take_after_restart(session_key, owner) if left_by_restart else (
            _take_branch(session_key, owner, ambient=ambient))
    except (BranchTaken, SessionLockTimeout) as refused:
        if request_id and is_worker_draining():
            # 这时准入的一轮会被拒绝, 消息就丢了.
            raise LeftForNextStart from None
        # 什么都没占, 这条没进对话.
        on_busy()
        if ambient:
            _log.info("[%s:%s] room event skipped: %s", channel, account_id, refused)
            return None
        return fixed_reply("busy" if isinstance(refused, BranchTaken) else "locked")
    _active_turns.begin(session_key, _active_turns.ActiveTurn(
        channel=channel, account_id=account_id, peer_id=str(peer_id),
        peer_kind=peer.get("kind") or "direct",
        speaker_id=speaker_id or "", ambient=ambient, thread_id=thread_id or "",
    ))
    try:
        return _run_turn_body(
            channel=channel, account_id=account_id, peer=peer,
            peer_id=peer_id, user_text=user_text,
            user_display=user_display, speaker_id=speaker_id,
            speaker_display=speaker_display,
            progress_stream=progress_stream and not ambient,
            agent_id=agent_id, session_key=session_key,
            attachments=attachments,
            block_stream=block_stream and not ambient,
            ambient=ambient, memory_mode=memory_mode, thread_id=thread_id,
            room_full_access=room_full_access, claim=claim,
            request_id=request_id, on_admitted=on_admitted,
        )
    finally:
        _active_turns.end(session_key)
        claim.release()


def _run_turn_body(*, channel: str, account_id: str, ambient: bool,
                   thread_id: Optional[str] = None,
                   **kwargs) -> Optional[str]:
    """一个 turn 的兜底: 任何一步意外抛异常 (session 加载等) 都变成一条
    ``[error] …`` 送到用户面前 — 改进占位消息 (改不了就新发); 没有占位
    时返回给 adapter 发. 线程不会无声死掉, 占位不会卡在 "⏳"."""
    from openprogram.interfaces.channels.inbound._journal import LeftForNextStart
    turn: dict = {"placeholder": None, "streamer": None}
    try:
        return _run_turn_core(
            channel=channel, account_id=account_id, ambient=ambient,
            thread_id=thread_id, turn=turn, **kwargs,
        )
    except LeftForNextStart:
        if turn["streamer"] is not None:
            turn["streamer"].close()
        if turn["placeholder"] is not None:
            _finish_placeholder(turn["placeholder"], fixed_reply("restarting"), thread_id=thread_id)
        raise
    except Exception as e:  # noqa: BLE001
        _log.exception("[%s:%s] channel turn failed", channel, account_id)
        err_text = _error_line(e)
        if turn["streamer"] is not None:
            try:
                turn["streamer"].close()
            except Exception:  # noqa: BLE001
                # Already on the error path; the error reply is sent anyway.
                _log.debug("[%s:%s] streamer close failed", channel,
                           account_id, exc_info=True)
        if ambient:
            return None
        if turn["placeholder"] is not None:
            _finish_placeholder(turn["placeholder"], err_text,
                                thread_id=thread_id)
            return None
        return err_text


def _post(channel: str, account_id: str, target: str, text: str,
          thread_id: Optional[str] = None):
    """``_transport.post_message``; thread_id 只在有值时传, 不在 thread
    里时调用形状和以前一样."""
    from openprogram.interfaces.channels.delivery import _transport
    if thread_id:
        return _transport.post_message(channel, account_id, target, text,
                                       thread_id=thread_id)
    return _transport.post_message(channel, account_id, target, text)


def _finish_placeholder(handle, text: str, *,
                        thread_id: Optional[str] = None) -> None:
    """把占位消息改成最终文本. 按渲染后长度判断: 一条放不下时占位放
    第一段, 余下新发. edit 失败 (限流重试耗尽 / 占位被删 / 网络) 时整段
    改成新发 — 回复不能因为 edit 失败而丢."""
    from openprogram.interfaces.channels.delivery import _transport
    head, tail = _transport.split_for_edit(
        handle.platform, text, "\n... (continued ↓)")
    try:
        result = _transport.patch_message(
            handle.platform, handle.account_id, handle.target,
            handle.message_id, head,
        )
    except Exception as e:  # noqa: BLE001
        result = _transport.SendResult.fail(
            "unknown", f"{type(e).__name__}: {e}")
    pending = tail
    if not result.ok:
        _log.warning("[%s:%s] placeholder edit failed (%s); sending the "
                     "reply as a new message", handle.platform,
                     handle.account_id, result.error_kind)
        pending = text
    if not pending:
        return
    try:
        sent = _post(handle.platform, handle.account_id, handle.target,
                     pending, thread_id)
    except Exception as e:  # noqa: BLE001
        sent = _transport.SendResult.fail("unknown", f"{type(e).__name__}: {e}")
    if not sent.ok:
        _log.warning("[%s:%s] reply send failed: %s: %s", handle.platform,
                     handle.account_id, sent.error_kind, sent.error_detail)


def _run_turn_core(
    *,
    channel: str,
    account_id: str,
    peer: dict,
    peer_id: str,
    user_text: str,
    user_display: str,
    speaker_id: str | None,
    speaker_display: str | None,
    progress_stream: bool,
    agent_id: str,
    session_key: str,
    attachments: Optional[list[dict]],
    block_stream: bool,
    ambient: bool,
    memory_mode: str,
    thread_id: Optional[str],
    room_full_access: bool,
    turn: dict,
    claim: Claim,
    request_id: Optional[str],
    on_admitted: Optional[Callable[[], None]],
) -> Optional[str]:
    # ---- session 创建 / 加载 -------------------------------------------
    meta, _ = _load_or_init_session(
        agent_id=agent_id,
        session_key=session_key,
        channel=channel,
        account_id=account_id,
        peer=peer,
        user_display=user_display or str(peer_id),
    )
    if meta and meta.get("archived"):
        try:
            from openprogram.runtime import interface_link

            interface_link.auto_unarchive_session(session_key)
        except Exception:
            _log.debug("inbound auto-unarchive failed for %s", session_key, exc_info=True)

    # ---- run config 加载 (permission/tools/effort) ---------------------
    from openprogram.runtime.conversation.session_settings.session_config import load_session_run_config
    # A channel turn continues the conversation's selected branch
    # (``load_session_run_config`` resolves it through
    # ``resolve_branch_settings``). What the branch leaves unset falls back
    # at run time in the one order every entry shares (``FALLBACK_ORDER``):
    # effort follows the Agent before the project, as on the web.
    run_cfg = load_session_run_config(session_key)

    # ---- progress streaming state ---------------------------------------
    # 仅在 progress_stream=True 且占位发送成功后激活. progress_handle 为
    # None 时所有 streaming-edit 逻辑跳过, 保持旧行为.
    from openprogram.runtime.conversation.bound_reply import flattens_tables
    flatten = flattens_tables(session_key)
    progress_handle = None
    state_words = WORDS[current()]

    if progress_stream:
        try:
            from openprogram.interfaces.channels.base import MessageHandle as _MH
            _result = _post(
                channel, account_id, str(peer_id), "⏳ working...", thread_id,
            )
            if _result.ok and _result.message_id:
                _h = _MH(channel, account_id, str(peer_id), _result.message_id)
                if _h.editable:
                    progress_handle = _h
                    turn["placeholder"] = _h
                # 不 editable (WeChat 空 message_id) → 降级回非 streaming,
                # 占位仍然发出去了但不参与后续 edit. WeChat 在这种降级下
                # 用户看到的是 "⏳..." 加上一条完整 reply, 不完美但不
                # 出错.
        except Exception:
            progress_handle = None

    draft_controller = (
        _LiveDraftController(progress_handle, flatten=flatten)
        if progress_handle is not None else None
    )
    streamer = (
        _BlockStreamer(channel, account_id, str(peer_id), thread_id=thread_id, flatten=flatten)
        if block_stream and progress_handle is None else None
    )
    turn["streamer"] = streamer

    # ---- canonical Agent admission + stream event 监听 ------------------
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.runtime.conversation.turn_admission.start_turn import run_turn
    from openprogram.runtime.conversation.turn_admission.turn_input import build_turn_request

    captured_user_id: list[str] = []
    written = _WrittenText()

    def _own_turn(msg_id) -> bool:
        # 本轮的事件带 chat_ack 里的用户消息 id (或它的 _reply); 同一
        # session 里子 agent 的流不发到聊天里.
        if msg_id is None or not captured_user_id:
            return msg_id is None
        return msg_id in (captured_user_id[0], f"{captured_user_id[0]}_reply")

    def _on_event(env: dict) -> None:
        # 转发给 webui WS — 走事件总线 (ws.frame 事件), webui 订阅后原样
        # 广播. turn 级 channel_turn / agent_session_updated 已走同一机制
        # (_broadcast.py); 这里把流式帧也从"摸 webui 私有 _broadcast"改过来.
        _emit_ws_frame(env)
        if env.get("type") == "chat_ack":
            data = env.get("data") or {}
            if data.get("msg_id"):
                captured_user_id.append(str(data["msg_id"]))

        data = env.get("data") or {}
        ev = data.get("event") or {}
        ev_type = ev.get("type")
        is_own_stream = (
            env.get("type") == "chat_response"
            and data.get("type") == "stream_event"
            and data.get("session_id") in (None, session_key)
            and _own_turn(data.get("msg_id"))
        )
        if streamer is not None and is_own_stream:
            if ev_type == "text":
                streamer.feed(streamer._stream_text.event(ev))
            elif ev_type == "tool_use":
                streamer.flush(response_ended=not ev.get("provider_executed"))
            elif ev_type == "retry" and ev.get("restart"):
                streamer.restart()

        # Progress & live draft streaming on editable placeholders.
        if draft_controller is None:
            return
        if is_own_stream:
            written.observe(ev)
            if ev_type == "text":
                draft_controller.on_text_delta(written.preview())
                return
            if ev_type == "retry" and ev.get("restart"):
                draft_controller.on_retry_restart()
                return
        if ev_type == "tool_use":
            tool_name = ev.get("tool") or "?"
            draft_controller.on_tool_use(tool_name, written.preview())
        elif ev_type == "tool_result":
            tool_name = ev.get("tool") or "?"
            state = state_of_call("done", ev.get("outcome"), bool(ev.get("is_error")))["state"]
            line = {"done": f"✓ {tool_name}", "failed": f"✗ {tool_name}"}.get(
                state, f"– {tool_name} ({state_words[state]})",
            )
            draft_controller.on_tool_result(tool_name, line, written.preview())

    _authority = _channel_authority(
        channel, account_id, speaker_id or "",
        speaker_display or user_display, peer, room_full_access,
    )
    req = build_turn_request(
        session_key, user_text, agent_id=agent_id, source=channel, msg_id=claim.owner,
        authority=_authority,
        run_config=("additional_working_dirs", "tools_override"),
        run_cfg=run_cfg,
        peer_display=user_display or str(peer_id),
        peer_id=str(peer_id),
        peer_kind=peer.get("kind") or "direct",
        thinking_effort=run_cfg.thinking_effort,
        attachments=attachments or None,
        channel_origin=_origin_to_keep(
            meta, channel=channel, account_id=account_id, thread_id=thread_id, ambient=ambient),
    )
    from openprogram.interfaces.channels.inbound._room import memory_override
    req.memory_policy_override = memory_override(memory_mode)
    adapter = CanonicalAgentAdapter(event_sink=_on_event)
    admission = None
    if request_id:
        # 上次看过之后发了占位, 那是一次网络往返.
        from openprogram.interfaces.channels.inbound._journal import LeftForNextStart
        from openprogram.runtime.conversation.run_control import is_worker_draining
        if is_worker_draining():
            raise LeftForNextStart
    try:
        admission = adapter.admit(
            req,
            trusted_actor=_authority,
            user_message_id=req.user_msg_id,
            config_snapshot_ref=f"channel:{channel}",
            client_request_id=request_id,
        )
        if on_admitted is not None:
            on_admitted()
        activated = run_turn(adapter, admission, claim)
        # ``None``: /stop reached the turn before it ran; handled as no result below.
        result = activated[1] if activated is not None else None
    except Exception as e:  # noqa: BLE001
        # /stop 落在准入和启动之间时, 启动会因版本冲突失败 — 那不是错误.
        err_text = (
            fixed_reply("stopped")
            if admission is not None
            and _stopped_on_request(adapter.store, admission.execution_id)
            else _error_line(e)
        )
        if streamer is not None:
            streamer.close()
        if ambient:
            # 没人点名机器人, 别把错误发进群.
            _log.warning("[%s:%s] room event turn failed: %s", channel, account_id, err_text)
            return None
        if progress_handle is not None:
            # 把占位改成错误消息, adapter 不必再发. 用户看到的是单条
            # 带错误的消息, 没 placeholder 残留; 改不了就新发一条.
            _finish_placeholder(progress_handle, err_text, thread_id=thread_id)
            return None
        return err_text

    if result is None:
        if streamer is not None:
            streamer.close()
        if ambient:
            return None
        # 轮次在取消后抛异常时没有结果; 占位不能留在 "⏳".
        err_text = (
            fixed_reply("stopped")
            if _stopped_on_request(adapter.store, admission.execution_id)
            else tr("[error] canonical Agent activation produced no result", "[错误] 这一轮没有产生结果")
        )
        if progress_handle is not None:
            _finish_placeholder(progress_handle, err_text, thread_id=thread_id)
            return None
        return err_text
    if getattr(result, "failed", False):
        # The runner raised: it hands back only ``failed`` and ``error``
        # (production_driver/execution.py), no reply or message ids.
        if streamer is not None:
            streamer.close()
        if ambient:
            return None
        told = headline(*(getattr(result, name, None) for name in ("error_reason", "error_cause", "error_retry_after_s", "error")))
        err_text = tr("[error] ", "[错误] ") + (
            tr(*told) if told else str(getattr(result, "error", "") or tr("the agent run failed", "Agent 运行失败")))
        from openprogram.interfaces.channels.inbound import _limits
        if goes_on := _limits.after_failure(session_key, admission.execution_id):
            err_text = f"{err_text}\n\n{goes_on}"
        if progress_handle is not None:
            _finish_placeholder(progress_handle, err_text, thread_id=thread_id)
            return None
        return err_text
    user_msg_id = result.user_msg_id
    assistant_msg_id = result.assistant_msg_id
    user_msg = {
        "role": "user",
        "id": user_msg_id,
        "content": user_text,
        "timestamp": time.time(),
        "source": channel,
        "origin": "person",
        "peer_display": user_display or str(peer_id),
        "peer_id": str(peer_id),
    }
    if getattr(result, "_execution_safe_point_handoff", False):
        # 这一轮停在安全点, 没有说完: 占位和线程到此为止, 余下的回复由接着跑
        # 的那次执行经 runtime/conversation/bound_reply 发到同一个聊天.
        _show_turn_in_clients(agent_id, session_key, user_msg, {
            "role": "assistant", "id": assistant_msg_id, "content": "", "source": channel})
        note = _pause_note(adapter.store, admission.execution_id)
        if streamer is not None:
            streamer.close()
            streamer.send_unsent()
        if ambient:
            return None
        if progress_handle is not None:
            said = _format.flatten_tables(written.text()) if flatten else written.text()
            _finish_placeholder(
                progress_handle, "\n\n".join(part for part in (said, note) if part),
                thread_id=thread_id)
            return None
        # 没有占位时请求自己那一条就够了, 只有别的停法要说明.
        return note if note != fixed_reply("waiting") else None
    reply_text = (result.final_text or "").strip() or _empty_reply_text(
        adapter.store, admission.execution_id,
    )

    # ---- agent 交出来的文件 → 平台原生附件 -------------------------------
    # ambient 房间事件的回复不进群 (agent 用 chat_send 开口), 附件也不发.
    # 只有 result.attached_files 里的文件才上传; reply_text 里的标记是文本,
    # 模型自己也能写.
    # 先把文件真的传上去, 再把标记从"发给平台的那份文本"里拿掉 —— 存进
    # 会话 / 广播给网页的那份 (reply_text) 保留标记, 网页据此画 chip.
    if ambient:
        channel_text = ""
    elif streamer is not None:
        streamer.close()
        unsent = streamer.unsent_part(reply_text)
        channel_text = (
            _deliver_outbound_files(channel, account_id, str(peer_id), unsent,
                                    attached_files=result.attached_files,
                                    thread_id=thread_id)
            if unsent.strip() else ""
        )
    else:
        channel_text = _deliver_outbound_files(
            channel, account_id, str(peer_id), reply_text,
            attached_files=result.attached_files, thread_id=thread_id,
        )

    # ---- 持久化 + webui WS push ----------------------------------------
    reply_msg = {
        "role": "assistant",
        "id": assistant_msg_id,
        "content": reply_text,
        "timestamp": time.time(),
        "source": channel,
    }
    _show_turn_in_clients(agent_id, session_key, user_msg, reply_msg)

    # 常驻 Agent 的表格到不了聊天应用: 下面三个出口 (占位, 分段, 交回 adapter) 共用这一次.
    if flatten:
        channel_text = _format.flatten_tables(channel_text)

    # ---- Progress streaming: 把占位 edit 成完整 reply, 返回 None -------
    # 按渲染后长度判断; 放不下时占位放第一段, 余下用新消息追加.
    if progress_handle is not None:
        # 只有附件的回复没有文字, 附件已经发到, 占位也要有个结尾.
        _finish_placeholder(progress_handle, channel_text or fixed_reply("files_sent"),
                            thread_id=thread_id)
        return None

    if ambient:
        return None
    if streamer is not None and streamer.sent_any:
        # 已经分段发出去一部分: 余下的也走这里发掉, adapter 不用再发.
        if channel_text and channel_text != fixed_reply("empty"):
            streamer.send(channel_text)
        return None
    return channel_text or None


def _show_turn_in_clients(agent_id: str, session_key: str, user_msg: dict, reply_msg: dict) -> None:
    """推给网页和终端. 旁路: 失败只落日志, 不能挡住回复送达."""
    try:
        _broadcast_channel_turn(agent_id, session_key, user_msg, reply_msg)
    except Exception:  # noqa: BLE001
        _log.exception("channel turn broadcast failed for %s", session_key)
    try:
        from openprogram.runtime.context.session_database import default_db
        refreshed = default_db().get_session(session_key)
        if refreshed is not None:
            refreshed.setdefault("_last_touched", time.time())
            _poke_live_webui(agent_id, session_key, refreshed,
                             default_db().get_messages(session_key))
    except Exception:  # noqa: BLE001
        _log.exception("live webui poke failed for %s", session_key)


def _pause_note(store, execution_id: str) -> str:
    """What the chat is told about a turn that stopped before its end."""
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.execution.branch_holder import WAITING_PAUSE_REASONS
    execution = store.get_execution(execution_id)
    if execution is None or execution.status not in (ExecutionStatus.PAUSING, ExecutionStatus.PAUSED):
        # 已经有人答复, 正接着跑.
        return fixed_reply("waiting")
    if execution.reason_code == "system_access_required":
        return fixed_reply("system_access")
    return fixed_reply("waiting" if execution.reason_code in WAITING_PAUSE_REASONS else "paused")


def _origin_to_keep(session: Optional[dict], *, channel: str, account_id: str,
                    thread_id: Optional[str], ambient: bool) -> Optional[dict]:
    """``TurnRequest.channel_origin``: only what the session row does not say,
    so most stored requests stay readable for the previous release."""
    session = session or {}
    same_account = (str(session.get("channel") or ""), str(session.get("account_id") or "")) == (
        channel, account_id)
    if same_account and not thread_id and not ambient:
        return None
    return {"account_id": account_id, "thread_id": thread_id or "", "ambient": ambient}


#: Minimum interval between live tool-progress placeholder edits (seconds).
TOOL_EDIT_INTERVAL_SECONDS = 1.0
#: Minimum interval between live text-draft placeholder edits (seconds).
DRAFT_EDIT_INTERVAL_SECONDS = 1.5
#: Minimum streamed characters before the first live text-draft edit fires.
DRAFT_MIN_CHARS = 16
_DRAFT_TRUNCATION_SUFFIX = "\n…"
_DRAFT_FENCE_HEADROOM = 16
_OPEN_FENCE_LINE_RE = None


def _close_open_code_fence(text: str) -> str:
    """Close an unfinished fenced code block so partial markdown stays valid.

    Matches both backtick (```` ``` ````) and tilde (``~~~``) fences. When an
    opening fence line has no body after it yet, drops that incomplete opener
    line instead of emitting an empty code block.
    """
    global _OPEN_FENCE_LINE_RE
    if _OPEN_FENCE_LINE_RE is None:
        import re
        _OPEN_FENCE_LINE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
    lines = text.splitlines(keepends=True)
    fence = ""
    fence_start_idx = -1
    has_body = False
    for idx, line in enumerate(lines):
        match = _OPEN_FENCE_LINE_RE.match(line)
        if fence:
            if (
                match
                and match.group(1)[0] == fence[0]
                and len(match.group(1)) >= len(fence)
                and not line.strip().strip(fence[0])
            ):
                fence = ""
                fence_start_idx = -1
                has_body = False
            else:
                has_body = True
        elif match:
            fence = match.group(1)
            fence_start_idx = idx
            has_body = False
    if not fence:
        return text
    if not has_body:
        return "".join(lines[:fence_start_idx]).rstrip()
    closer = fence[0] * len(fence)
    sep = "" if text.endswith("\n") else "\n"
    return f"{text}{sep}{closer}"


def _format_live_draft(platform: str, text: str, *, flatten: bool = False) -> str:
    """Render a live placeholder draft bounded to platform limits with closed fences."""
    from openprogram.interfaces.channels.delivery import _transport

    body = _format.drop_visuals(text).strip()
    if not body:
        return ""
    if flatten:
        body = _format.flatten_tables(body)
    max_chars = _transport.MAX_CHARS.get(platform, 1800)
    hard_cap = _transport.HARD_CAPS.get(platform)
    budget = max(1, max_chars - len(_DRAFT_TRUNCATION_SUFFIX) - _DRAFT_FENCE_HEADROOM)

    def _fit(raw: str, limit: int) -> str:
        truncated = len(raw) > limit
        piece = raw
        if truncated:
            cut = raw.rfind("\n", 0, limit)
            if cut <= max(0, limit // 2):
                cut = _transport._hard_cut(raw, limit)
            piece = raw[:cut].rstrip()
        closed = _close_open_code_fence(piece).rstrip()
        if not closed:
            return ""
        return f"{closed}{_DRAFT_TRUNCATION_SUFFIX}" if truncated else closed

    candidate = _fit(body, budget)
    if hard_cap is None or not candidate:
        return candidate
    while budget > 16 and len(_format.render(platform, candidate)) > hard_cap:
        budget = int(budget * 0.8)
        candidate = _fit(body, budget)
        if not candidate:
            return ""
    return candidate


class _LiveDraftController:
    """Throttled live draft & tool-progress editor for an editable placeholder.

    Rate-limit safe: ``rate_limit``, ``auth``, ``bad_target``, or ``not_supported``
    failures silently disable further intermediate draft edits so the final
    :func:`_finish_placeholder` delivery keeps full headroom.
    """

    def __init__(
        self,
        handle,
        *,
        flatten: bool = False,
        clock: Callable[[], float] = time.monotonic,
        tool_interval_s: float = TOOL_EDIT_INTERVAL_SECONDS,
        draft_interval_s: float = DRAFT_EDIT_INTERVAL_SECONDS,
        min_draft_chars: int = DRAFT_MIN_CHARS,
    ) -> None:
        self.handle = handle
        self.flatten = flatten
        self._clock = clock
        self._tool_interval_s = tool_interval_s
        self._draft_interval_s = draft_interval_s
        self._min_draft_chars = min_draft_chars
        self.progress_lines: list[str] = []
        self._last_edit_ts: float = 0.0
        self._has_edited: bool = False
        self._has_draft_edited: bool = False
        self._last_sent_text: str = ""
        self.draft_disabled: bool = False
        self._transient_failures: int = 0

    def _patch(self, text: str, *, interval_s: float, disable_on_error: bool) -> object:
        if not text or text == self._last_sent_text:
            return None
        now = self._clock()
        if self._has_edited and (now - self._last_edit_ts) < interval_s:
            return None
        self._last_edit_ts = now
        self._has_edited = True
        from openprogram.interfaces.channels.delivery import _transport
        try:
            try:
                result = _transport.patch_message(
                    self.handle.platform,
                    self.handle.account_id,
                    self.handle.target,
                    self.handle.message_id,
                    text,
                    retry=False,
                )
            except TypeError as exc:
                # Legacy test stubs may monkeypatch _transport.patch_message with a
                # 5-positional-arg callable that does not accept ``retry``.
                if "retry" not in str(exc):
                    raise
                result = _transport.patch_message(
                    self.handle.platform,
                    self.handle.account_id,
                    self.handle.target,
                    self.handle.message_id,
                    text,
                )
        except Exception as e:  # noqa: BLE001
            result = _transport.SendResult.fail("unknown", f"{type(e).__name__}: {e}")
        if result.ok:
            self._last_sent_text = text
            self._transient_failures = 0
        elif result.error_kind in ("rate_limit", "auth", "bad_target", "not_supported"):
            self.draft_disabled = True
            _log.debug(
                "[%s:%s] pausing live draft edits after %s",
                self.handle.platform, self.handle.account_id, result.error_kind,
            )
        elif disable_on_error:
            self._transient_failures += 1
            if self._transient_failures >= 2:
                self.draft_disabled = True
        return result

    def _compose_tool_view(self, preview: str) -> str:
        status = "\n".join(self.progress_lines)
        if not preview:
            return status
        combined = f"{preview}\n\n{status}" if status else preview
        return _format_live_draft(self.handle.platform, combined, flatten=self.flatten)

    def on_tool_use(self, tool_name: str, preview: str = "") -> None:
        self.progress_lines.append(f"⚙ {tool_name}")
        if self.draft_disabled:
            return
        self._patch(
            self._compose_tool_view(preview),
            interval_s=self._tool_interval_s,
            disable_on_error=False,
        )

    def on_tool_result(self, tool_name: str, line: str, preview: str = "") -> None:
        for i in range(len(self.progress_lines) - 1, -1, -1):
            if self.progress_lines[i] == f"⚙ {tool_name}":
                self.progress_lines[i] = line
                break
        if self.draft_disabled:
            return
        self._patch(
            self._compose_tool_view(preview),
            interval_s=self._tool_interval_s,
            disable_on_error=False,
        )

    def on_text_delta(self, preview: str) -> None:
        if self.draft_disabled or not preview:
            return
        if not self._has_draft_edited and len(preview) < self._min_draft_chars:
            return
        draft = _format_live_draft(self.handle.platform, preview, flatten=self.flatten)
        if not draft:
            return
        result = self._patch(
            draft,
            interval_s=self._draft_interval_s,
            disable_on_error=True,
        )
        if result is not None and getattr(result, "ok", False):
            self._has_draft_edited = True

    def on_retry_restart(self) -> None:
        self._last_sent_text = ""


class _WrittenText:
    """这一轮到目前为止写给用户的文字, 停在安全点时放进占位.

    模型响应传输失败后会整个重发, 那次响应写的文字作废."""

    def __init__(self) -> None:
        from openprogram.state.messages.reply_text import StreamText
        self._text = ""
        self._response_from = 0
        self._stream_text = StreamText()

    def observe(self, event: dict) -> None:
        kind = event.get("type")
        if piece := self._stream_text.event(event):
            self._text += piece
        if kind == "tool_use" and not event.get("provider_executed"):
            self._response_from = len(self._text)
        elif kind == "retry" and event.get("restart"):
            self._text = self._text[:self._response_from]

    def preview(self) -> str:
        """Non-mutating snapshot for live placeholder edits; strips complete and trailing partial attachment markers."""
        from openprogram.state.messages.attachment_markers import strip_markers

        cleaned = strip_markers(self._text)
        idx = cleaned.rfind("[attach")
        if idx != -1 and "]" not in cleaned[idx:]:
            cleaned = cleaned[:idx]
        return cleaned.strip()

    def text(self) -> str:
        """附件标记不在这里发: 结束这一轮的那次执行统一上传."""
        from openprogram.state.messages.attachment_markers import strip_markers
        return strip_markers(self._text + self._stream_text.flush()).strip()


class _BlockStreamer:
    """不能 edit 消息的平台 (WeChat): 回复边生成边按段落发.

    文本增量攒在缓冲里; 缓冲里出现段落边界 (空行) 且前面已经有
    :data:`MIN_CHARS` 字, 就把边界之前的部分发出去. 工具调用开始时整个
    缓冲先发掉 — "我查一下" 这种话应该在机器人去干活之前到. 未闭合的
    代码块里不切. 发送在单独线程里排队, 不阻塞模型的流.

    发出去的始终是流文本的一个前缀; 结束时 :meth:`unsent_part` 用它从
    最终回复 (流文本 + send_file 附件标记) 里算出还没发的部分.

    附件标记绝不当文字发出去: 流到它时还不知道本轮登记了哪些文件, 所以
    先扣下, 结束时由 :func:`_deliver_outbound_files` 统一上传或改写成说明.

    ``flatten`` (常驻 Agent): 表格写完才发, 发的时候逐行铺平; 表格和代码块
    都不从中间切, 否则下一段认不出代码块, 里面的表格会被铺平. 工具调用时的
    :meth:`flush` 照常全发: 文字块到此结束, 表格也就写完了. ``sent_upto``
    始终按原始文本算.

    一次模型响应传输失败后整个重发 (:meth:`restart`): 这次响应里还没发的
    文字作废; 已经发出去的收不回来, 重发的响应再说到同样的开头时跳过,
    不发第二遍. 重发的文字和已发的对不上时, 新的文字照常全发.
    """

    MIN_CHARS = 200

    def __init__(self, channel: str, account_id: str, target: str,
                 thread_id: Optional[str] = None, flatten: bool = False) -> None:
        import queue
        self.channel = channel
        self.account_id = account_id
        self.target = target
        self.thread_id = thread_id
        self.flatten = flatten
        self.streamed = ""
        self.sent_upto = 0
        self.sent_any = False
        # 当前这次模型响应在 ``streamed`` 里的起点.
        self._response_from = 0
        # 作废的响应里已经发出去的文字, 和重发的响应到目前为止说的文字.
        self._repeats = ""
        self._again = ""
        # 发失败的 SendResult, 按发生顺序; 绑定会话的回复投递据此告诉网页.
        self.failures: list = []
        self._closed = False
        from openprogram.state.messages.reply_text import StreamText
        self._stream_text = StreamText()
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def feed(self, delta: str) -> None:
        if not delta:
            return
        if self._repeats:
            self._again += delta
            if self._repeats.startswith(self._again):
                return
            said = self._again
            delta = said[len(self._repeats):] if said.startswith(self._repeats) else said
            self._repeats = self._again = ""
            if not delta:
                return
        self.streamed += delta
        pending = self.streamed[self.sent_upto:]
        cut = self._paragraph_cut(pending)
        if cut:
            self._emit(cut)

    def flush(self, *, response_ended: bool = True) -> None:
        """工具调用开始: 缓冲全发. ``response_ended`` 为假表示这次响应还在继续
        (模型服务商自己执行的工具)."""
        if tail := self._stream_text.flush():
            self.feed(tail)
        pending = self.streamed[self.sent_upto:]
        if pending.strip() and pending.count("```") % 2 == 0:
            self._emit(len(pending))
        if response_ended:
            self._response_from = len(self.streamed)
            self._repeats = self._again = ""

    def restart(self) -> None:
        """当前这次响应作废, 从头重发: 没发的文字丢掉, 已发的记下来等着跳过."""
        self._stream_text.reset()
        start = min(self._response_from, len(self.streamed))
        kept = max(start, self.sent_upto)
        self._repeats = self.streamed[start:kept]
        self._again = ""
        self.streamed = self.streamed[:kept]

    def _paragraph_cut(self, pending: str) -> int:
        from openprogram.interfaces.channels.delivery._transport import MAX_CHARS
        cut = 0
        start = 0
        while True:
            idx = pending.find("\n\n", start)
            if idx < 0:
                break
            end = idx + 2
            if pending[:end].count("```") % 2 == 0 and len(pending[:idx].strip()) >= self.MIN_CHARS:
                cut = end
            start = end
        limit = MAX_CHARS.get(self.channel, 1800)
        if not cut and len(pending) > limit and pending.count("```") % 2 == 0:
            newline = pending.rfind("\n", 0, limit)
            cut = newline + 1 if newline > 0 else limit
        return self._outside_blocks(pending, cut) if self.flatten and cut else cut

    @staticmethod
    def _outside_blocks(pending: str, cut: int) -> int:
        """``cut`` moved so no table or code block is split. Trailing lines
        with a pipe may still be a table being written, and a block reaching
        the end may still be open, so they wait for what comes next."""
        lines = pending.splitlines(keepends=True)
        trailing_start = len(pending)
        has_pipe = False
        for position, line in reversed(list(enumerate(lines))):
            still_being_written = position == len(lines) - 1 and not line.endswith("\n")
            if "|" not in line and not still_being_written:
                break
            has_pipe = has_pipe or "|" in line
            trailing_start -= len(line)
        if has_pipe:
            cut = min(cut, trailing_start)
        for start, end in _format.block_spans(pending):
            if start < cut < end:
                return start or (end if end < len(pending) else 0)
        return cut

    def _emit(self, length: int) -> None:
        chunk = self.streamed[self.sent_upto:self.sent_upto + length]
        self.sent_upto += length
        from openprogram.state.messages.attachment_markers import strip_markers
        text = strip_markers(chunk).strip()
        if text:
            self.send(text)

    def send(self, text: str) -> None:
        if self.flatten:
            text = _format.flatten_tables(text)
        self.sent_any = True
        if self._closed:
            self._post(text)
        else:
            self._queue.put(text)

    def _post(self, text: str) -> None:
        try:
            result = _post(
                self.channel, self.account_id, self.target, text,
                self.thread_id,
            )
            if not result.ok:
                self.failures.append(result)
                _log.warning("[%s:%s] send failed: %s",
                             self.channel, self.account_id, result.error_kind)
        except Exception as e:  # noqa: BLE001
            from openprogram.interfaces.channels.delivery import _transport
            self.failures.append(_transport.SendResult.fail(
                "unknown", f"{type(e).__name__}: {e}"))
            _log.warning("[%s:%s] send failed: %s",
                         self.channel, self.account_id, type(e).__name__)

    def _drain(self) -> None:
        while True:
            text = self._queue.get()
            if text is None:
                return
            self._post(text)

    def close(self) -> None:
        """等排队的段落按顺序发完; 之后 :meth:`send` 直接同步发."""
        if self._closed:
            return
        self._queue.put(None)
        self._thread.join(timeout=60)
        self._closed = True

    def send_unsent(self) -> None:
        """这一轮停下、以后接着跑: 已经写出来的文字全发掉, 附件标记除外."""
        if self.streamed[self.sent_upto:]:
            self._emit(len(self.streamed) - self.sent_upto)

    def unsent_part(self, reply_text: str) -> str:
        """最终回复里还没发出去的部分, 含发送时扣下的附件标记."""
        if not self.sent_any:
            return reply_text
        from openprogram.state.messages.attachment_markers import find_markers
        sent = self.streamed[:self.sent_upto].strip()
        held = [marker for marker, _name, _path in find_markers(sent)]
        body = reply_text
        if sent and body.startswith(sent):
            rest = body[len(sent):].strip()
        else:
            # 流文本和最终文本对不上 (已发部分里有本轮没登记的标记, 最终
            # 文本把它换成了文件名): 补流里没发的那段 + 最终文本里流之外
            # 的附件标记 (本轮登记的文件).
            tail = [marker for marker, _name, _path in find_markers(body)
                    if marker not in self.streamed]
            rest = "\n\n".join(part for part in [
                self.streamed[self.sent_upto:].strip(), *tail] if part)
        return "\n\n".join(part for part in [*held, rest] if part)


def _deliver_outbound_files(
    channel: str, account_id: str, peer_id: str, reply_text: str,
    *, attached_files: Sequence[str], thread_id: Optional[str] = None,
) -> str:
    """把 reply_text 里的附件标记逐个上传, 返回去掉标记后的平台文本
    (只有附件的回复发完后是空字符串).

    标记只是文本, 模型自己也能写, 所以只上传 ``attached_files`` 里的文件
    (本轮 ``send_file`` 调用登记过的路径). 其他标记什么都不传, 改写成一句
    不带路径的说明.

    传输层四个平台早就写好了 (``_transport.post_file``), 缺的只是这一步.
    三种结局都不静默:

    * 传成功 — 标记从平台文本里删掉 (文件本身已经在对话里了).
    * 平台不支持 (``post_file`` 返回 not_supported) — 标记改写成一句人能读
      的说明加路径, 学 weclaw 的做法; 既不把原始标记漏给用户, 也不假装
      没这回事.
    * 传失败 (网络 / 太大 / 凭据) — 同样改写成一句说明, 并落日志.
    """
    from openprogram.state.messages.attachment_markers import find_markers
    markers = find_markers(reply_text)
    if not markers:
        return reply_text
    from openprogram.interfaces.channels.delivery import _transport
    out = reply_text
    recorded = set(attached_files)
    # 同一个标记写了两遍也只传一次: 下面的 replace 会把两处一起换掉.
    for marker, name, path in dict.fromkeys(markers):
        if path not in recorded:
            _log.warning("[%s:%s] attachment marker %r refused: no send_file call recorded it",
                         channel, account_id, name)
            out = out.replace(marker, tr(
                f"(Attachment {name} not sent: the file was not handed over with send_file)",
                f"(附件 {name} 没有发送：这个文件不是用 send_file 交出的)"))
            continue
        try:
            with _named_copy(path, name) as sent:
                result = (
                    _transport.post_file(channel, account_id, peer_id, sent,
                                         thread_id=thread_id)
                    if thread_id else
                    _transport.post_file(channel, account_id, peer_id, sent)
                )
        except Exception as e:  # noqa: BLE001
            result = _transport.SendResult.fail("unknown", f"{type(e).__name__}: {e}")
        if result.ok:
            out = out.replace(marker, "")
            continue
        _log.warning("[%s:%s] send_file %r failed: %s: %s",
                     channel, account_id, name, result.error_kind, result.error_detail)
        note = (tr(f"(Attachment {name} not sent: this platform takes no files. The file is at {path})",
                   f"(附件 {name} 没能发出来，这个平台不支持文件上传；文件在 {path})")
                if result.error_kind == "not_supported"
                else tr(f"(Attachment {name} not sent: {result.error_kind}. The file is at {path})",
                        f"(附件 {name} 发送失败：{result.error_kind}；文件在 {path})"))
        out = out.replace(marker, note)
    return _collapse_blank_lines(out)


@contextmanager
def _named_copy(path: str, name: str) -> Iterator[str]:
    """``path`` 是会话自己保存的文件 (文件名是内容的哈希) 时, 给出一份以 ``name`` 命名的临时副本, 聊天里显示的
    才是文件的名字; 其他文件原样给出."""
    import re
    import shutil
    import tempfile

    from openprogram.state.store.record.files import is_stored_name
    if not is_stored_name(os.path.basename(path)) or not os.path.isfile(path):
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="openprogram-send-", ignore_cleanup_errors=True) as folder:
        copy = os.path.join(folder, re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name).strip(" .") or os.path.basename(path))
        shutil.copyfile(path, copy)
        yield copy


def _collapse_blank_lines(text: str) -> str:
    """删掉标记后留下的空行收拢, 别让平台消息末尾挂一串换行."""
    import re
    return re.sub(r"\n{3,}", "\n\n", text).strip()
