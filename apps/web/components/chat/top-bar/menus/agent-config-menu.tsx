"use client";

/**
 * Agent chip in the composer's right cluster: which saved Agent this
 * conversation uses, and the menu to pick another.
 *
 * A draft keeps its pick as the pending `agentInvocation` and binds it
 * with the first message; an existing conversation switches on the
 * server (`POST /api/sessions/{id}/agent`) and takes the Agent's model.
 * The Agent's own settings stay on the Agents page, reached from the
 * menu's last row. A conversation a harness runs shows that harness's own
 * choices instead (harness-menu.tsx).
 */
import { useEffect, useState } from "react";

import { AgentAvatar } from "@/components/agents/agent-avatar";
import { warmShapes } from "@/components/avatar";
import type { Agent } from "@/components/agents/agent-types";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { agentAvatarConfig, agentCharacterShape } from "@/lib/agents/agent-avatar";
import { setDraftAgent } from "@/lib/agents/start-conversation";
import { switchSessionAgent } from "@/lib/agents/session-agent";
import { conversationAgentId } from "@/lib/agents/settle-agent-invocation";
import { useAgents } from "@/lib/agents/agents-query";
import { readCachedAgentSummaries } from "@/lib/session-store/session-ui-snapshot";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { closeAllPopovers } from "@/lib/runtime-bridge/ui";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";

import { useBoundChat } from "../bound-chat";
import { HarnessAgentBadge, useHarness } from "./harness-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import {
  GROUP_LABEL,
  MENU_ITEM_STATES,
  MENU_NOTE,
  MENU_NOTE_ERROR,
  MENU_PANEL,
  MENU_SEPARATOR,
  itemCls,
} from "@/components/ui/menu/menu-styles";

/** A conversation run by a harness (Codex) picks among that harness's own
 *  agent choices; OpenProgram's engine picks a saved Agent. */
export function AgentConfigBadge({ id }: { id: string }) {
  const harness = useHarness();
  return harness.harness ? <HarnessAgentBadge id={id} state={harness} /> : <OpenProgramAgentBadge id={id} />;
}

/** The conversation's Agent: its name, the list to pick from, and the
 *  pick itself; `onDone` closes whichever menu holds the rows. */
export function useChatAgent(onDone: () => void) {
  const { text } = useTranslation();
  const [error, setError] = useState("");
  const { sessionId, chatKey } = useBoundChat();
  const invocation = useSessionStore((state) => chatKey
    ? state.composerSettingsBySession[chatKey]?.agentInvocation : undefined);
  const running = useSessionStore((state) => (sessionId && !invocation ? Boolean(state.runningTasks?.[sessionId]) : false));
  // The draft's pick, else the conversation's own Agent (its list row's, or
  // the one its first turn bound until the list names it).
  const ownAgent = useSessionStore((state) => conversationAgentId(state, sessionId, chatKey));
  const { data: agents, refetch } = useAgents();
  const cached = agents ? undefined : readCachedAgentSummaries();

  const fallback = agents?.find((agent) => agent.default);
  const cachedFallback = cached?.find((agent) => agent.default);
  const currentId = ownAgent ?? fallback?.id ?? cachedFallback?.id;
  const current = agents?.find((agent) => agent.id === currentId);
  const cachedCurrent = current ? undefined : cached?.find((agent) => agent.id === currentId);
  // Blank until the list (or compact cached summary) names the Agent.
  const label = invocation?.label || current?.name || cachedCurrent?.name || (agents ? currentId : "") || "";
  const alwaysOn = current ? !!current.always_on?.enabled : !!cachedCurrent?.always_on;
  const isExisting = Boolean(sessionId && !invocation);
  const isCrossMode = (agent: Agent) => isExisting && Boolean(agent.always_on?.enabled) !== alwaysOn;
  const crossModeMessage = text(
    "Always-on and regular Chat agents cannot be switched across each other in an existing conversation.",
    "常驻 Agent 与常规对话 Agent 不能在已有会话中相互切换。",
  );
  const runningMessage = text(
    "Stop or wait for the current turn to finish before switching Agent.",
    "当前轮次正在运行，请先停止或等待结束后再切换 Agent。",
  );

  async function pick(agent: Agent) {
    if (agent.id === currentId && !invocation?.trial) {
      onDone();
      return;
    }
    setError("");
    if (running) {
      setError(runningMessage);
      return;
    }
    if (isCrossMode(agent)) {
      setError(crossModeMessage);
      return;
    }
    try {
      if (sessionId && !invocation) {
        await switchSessionAgent(sessionId, agent.id);
      } else {
        let key = chatKey;
        if (!key) {
          const [{ useCenterTabs }, { newSession }] = await Promise.all([
            import("@/lib/tabs/center-tabs-store"), import("@/lib/runtime-bridge/session/conversations"),
          ]);
          key = useCenterTabs.getState().openDraftSessionTab();
          newSession(key);
        }
        await setDraftAgent(key, agent.id);
      }
      onDone();
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(/turn is running/i.test(msg)
        ? runningMessage
        : /always_on_mode_mismatch/i.test(msg)
          ? crossModeMessage
          : msg);
    }
  }

  const chatAgents = (agents ?? []).filter((agent) => !agent.always_on?.enabled);
  const liveAgents = (agents ?? []).filter((agent) => agent.always_on?.enabled);
  return { label, current, cachedCurrent, currentId, invocation, alwaysOn, running, isExisting, isCrossMode, agents, chatAgents, liveAgents, pick, error, setError, refetch };
}

/** The Agent menu's rows, in the chip's dropdown or the phone's sheet. */
export function ChatAgentMenuRows({ chat }: { chat: ReturnType<typeof useChatAgent> }) {
  const { text } = useTranslation();
  const { chatAgents, liveAgents, currentId, running, isCrossMode, pick, error } = chat;
  const crossModeHint = text(
    "Always-on and regular Chat agents cannot be switched across each other in an existing conversation.",
    "常驻与常规对话 Agent 不能在同一会话中相互切换。",
  );
  const runningHint = text(
    "Stop or wait for the current turn to finish to switch Agent.",
    "本轮运行中；停止或结束后即可切换 Agent。",
  );
  const row = (agent: Agent) => {
    const crossMode = isCrossMode(agent);
    const disabled = (running && agent.id !== currentId) || crossMode;
    return (
      <DropdownMenuItem
        key={agent.id}
        disabled={disabled}
        title={crossMode ? crossModeHint : running && agent.id !== currentId ? runningHint : undefined}
        onSelect={(e) => {
          e.preventDefault();
          void pick(agent);
        }}
        className={cn(itemCls(false), MENU_ITEM_STATES)}
      >
        <MenuRow
          icon={<AgentAvatar agent={agent} size={16} fit="mark" className="shrink-0" />}
          label={agent.name || agent.id}
          checked={agent.id === currentId}
        />
      </DropdownMenuItem>
    );
  };

  return (
    <>
      {error ? (
        <div className={cn(MENU_NOTE, MENU_NOTE_ERROR, "shrink-0 pt-1")}>{error}</div>
      ) : running ? (
        <div className={cn(MENU_NOTE, "shrink-0 pt-1")}>{runningHint}</div>
      ) : null}
      <div className="-mx-1 min-h-0 flex-1 overflow-y-auto px-1">
        {/* Grouped by the always-on switch, as the Agents page is. */}
        <div className={GROUP_LABEL}>{liveAgents.length ? text("Chat", "对话") : text("Agent", "Agent")}</div>
        {chatAgents.map(row)}
        {liveAgents.length ? (
          <>
            <DropdownMenuSeparator className={MENU_SEPARATOR} />
            <div className={GROUP_LABEL}>{text("Always-on", "常驻")}</div>
            {liveAgents.map(row)}
          </>
        ) : null}
      </div>
      <DropdownMenuSeparator className={MENU_SEPARATOR} />
      <DropdownMenuItem
        onSelect={() => navigate("/agents")}
        className={cn(itemCls(false), MENU_ITEM_STATES)}
      >
        <MenuRow label={text("Manage Agents", "管理 Agents")} checked={false} />
      </DropdownMenuItem>
    </>
  );
}

function OpenProgramAgentBadge({ id }: { id: string }) {
  const [open, setOpen] = useState(false);
  const { text } = useTranslation();
  const chat = useChatAgent(() => setOpen(false));
  const { label, current, cachedCurrent, currentId, invocation, alwaysOn, running, setError, agents, refetch } = chat;

  // One top-bar dropdown open at a time (same event as the model chip).
  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);

  // The menu shows every Agent's character: their shapes are prepared as the
  // user goes for it, and not on a page where nobody does.
  const warmMenu = () => warmShapes((agents ?? [])
    .filter((agent) => agentAvatarConfig(agent).kind === "bot").map(agentCharacterShape));

  function onOpenChange(next: boolean) {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
      closeAllPopovers();
      setError("");
      // Agents saved elsewhere since the last look show up in the list.
      void refetch();
    }
    setOpen(next);
  }

  const tip = (
    <TipBody
      title={text(`Agent: ${label}`, `Agent：${label}`)}
      detail={running
        ? text("Turn in progress; stop or wait for it to finish before switching Agent.", "本轮运行中，停止或结束后即可切换 Agent。")
        : invocation?.trial
          ? text("Draft trial; memory is read-only or off.", "草稿试运行；记忆只读或关闭。")
          : alwaysOn
            ? text("Always-on: this conversation wakes on its own. Click to change Agent.", "常驻：这个会话会自己唤醒。点击更换 Agent。")
            : text("The configuration this conversation runs with. Click to change Agent.", "这个会话使用的配置。点击更换 Agent。")}
    />
  );

  return (
    <DropdownMenu open={open} onOpenChange={onOpenChange} modal={false}>
      <HoverTip label={tip}>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            id={id}
            data-control="agent"
            onPointerEnter={warmMenu}
            onFocus={warmMenu}
            className={cn(
              buttonVariants({ variant: "elevated", size: "sm" }),
              "runtime-badge agent-badge",
            )}
          >
            {/* The slot keeps its width until the list names the Agent. */}
            {currentId ? (
              <AgentAvatar
                agent={current ?? (cachedCurrent ? { id: cachedCurrent.id, name: cachedCurrent.name, avatar: cachedCurrent.avatar as Agent["avatar"] } : { id: currentId })}
                size={16}
                fit="mark"
                className="shrink-0"
              />
            ) : <span className="size-[16px] shrink-0" aria-hidden="true" />}
            {label ? <span className="badge-details">{label}</span> : null}
          </button>
        </DropdownMenuTrigger>
      </HoverTip>
      <DropdownMenuContent
        side="top"
        align="end"
        sideOffset={9}
        onCloseAutoFocus={(e) => e.preventDefault()}
        className={cn(MENU_PANEL, "text-text-primary")}
      >
        <ChatAgentMenuRows chat={chat} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
