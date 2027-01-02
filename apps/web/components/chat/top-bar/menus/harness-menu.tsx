"use client";

/**
 * Harness chip in the composer's right cluster, before the model chip: the
 * engine this conversation's turns run in. OpenProgram is its own engine
 * (the default); an outside agent (Codex) runs the model, tools and
 * approvals itself. The menu lists the agents installed on the
 * conversation's machine. One that is installed but not signed in is
 * listed with the reason, and its row opens the commands to run there
 * where they are known (harness-setup-dialog.tsx). One that is not
 * installed is left out; Settings lists it with its install commands.
 *
 * The model, effort, Agent and permission chips follow the chosen harness:
 * `useHarness()` is what they read. With Codex the Agent chip lists Codex's
 * own choices (`HarnessAgentBadge`): its default, the profiles in its
 * config.toml, and personalities for a model that takes one.
 */
import { useEffect, useState } from "react";
import { Bot } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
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
import { useSessionAgentSettings } from "@/components/chat/composer/state/use-session-agent-settings";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { showToast } from "@/lib/format-utils/toast";
import { chooseHarnessAgent, ensureChatSession, switchSessionHarness } from "@/lib/agents/session-harness";
import {
  OPENPROGRAM_HARNESS,
  agentChoices,
  agentName,
  canEdit,
  canSetUp,
  defaultModel,
  editAddress,
  harnessNeeds,
  harnessOf,
  isAddedAgent,
  listedInChat,
  machineProblem,
  unavailable,
  type Harness,
} from "@/lib/models/harnesses";
import { checkHarness, harnessQueryKey, listHarnesses } from "@/lib/models/harness-listing";
import { readCachedLocalHarnesses, writeCachedLocalHarnesses } from "@/lib/session-store/session-ui-snapshot";
import { useSessionStore } from "@/lib/session-store";
import { cn } from "@/lib/utils";

import { openHarnessSetup } from "@/components/chat/composer/harness-sign-in/harness-setup-store";
import { SolarIcon } from "@/components/solar-icons";
import { FillIcon } from "@/components/ui/fill-icon";
import { useBoundChat } from "../bound-chat";
import { useProjectMachine, type ProjectMachine } from "../use-project-machine";
import { AgentMark } from "../chips/model-mark";

/** OpenProgram's own engine: its small mark (a half disc, a quarter disc and
 *  a disc in a 2 x 2 grid), sized and popping on hover as the outside agents' logos do. */
function OpenProgramMark() {
  return <AgentMark harness={OPENPROGRAM_HARNESS} />;
}

export interface HarnessState {
  /** The branch's harness (`"codex"`), or null for OpenProgram's own engine. */
  harness: string | null;
  /** The harness's agent choice, or null for its default. */
  agent: string | null;
  /** The listing of the conversation's machine, as a menu last read it. */
  harnesses: Harness[] | undefined;
  /** The chosen harness's entry in that listing. */
  entry: Harness | undefined;
  /** The WSL distribution or SSH host of the chat's project, where the listed harnesses are. */
  machine: ProjectMachine | null;
  /** The list is being read from that machine for the first time. */
  reading: boolean;
  /** The chat runs in an agent the person added that is not there any more. */
  removed: boolean;
  /** Why that machine's list could not be read (`machineProblem` says it). */
  error?: unknown;
  provider?: string;
  model?: string;
}

const liveRefreshedLocalHarnesses = new Set<string>();

/** The pane's harness. `read` (a menu opening) asks the conversation's machine for
 *  its harnesses, which starts each; without it only the harness in use is asked,
 *  whose models are named. */
export function useHarness(read = false): HarnessState {
  const { sessionId } = useBoundChat();
  const machine = useProjectMachine();
  // A connected computer's own conversation, or one whose project is on a machine of this computer's.
  const machineId = useSessionStore((s) => {
    const conv = sessionId ? (s.conversations[sessionId] as { machine_id?: string | null } | undefined) : undefined;
    return conv?.machine_id ?? null;
  }) ?? machine?.id ?? null;
  const chat = useSessionAgentSettings().chat;
  const harness = chat?.harness ?? harnessOf(chat?.provider);
  const cached = machineId ? undefined : readCachedLocalHarnesses();
  // What a chat's own agent needs is asked again once: it may have been set up since the listing was kept.
  const cachedEntry = harness ? cached?.find((h) => h.id === harness) : undefined;
  const recheck = read ? !!cached : !!cachedEntry && (!!cachedEntry.signIn || !!harnessNeeds(cachedEntry));
  // A machine that did not answer, or an agent that was not there, can be there the next time the menu opens.
  const staleTime = (query: { state: { data?: Harness[] } }) => (
    machine && query.state.data?.some((h) => h.error === "unreachable" || canSetUp(h)) ? 10_000 : 5 * 60_000);
  // Another machine's answer about itself is not asked for again and again.
  const retry = machine ? { retry: false } : {};
  const listing = useQuery({
    queryKey: harnessQueryKey(machineId),
    queryFn: async ({ client }) => {
      const rows = await listHarnesses(sessionId, machine?.projectId);
      if (harness) client.setQueryData(harnessQueryKey(machineId, harness), rows.filter((h) => h.id === harness));
      if (!machineId) {
        writeCachedLocalHarnesses(rows);
        liveRefreshedLocalHarnesses.add("");
      }
      return rows;
    },
    ...(machineId || !cached
      ? {}
      : { initialData: cached }),
    enabled: read,
    subscribed: read,
    staleTime,
    ...retry,
  });
  const own = useQuery({
    queryKey: harnessQueryKey(machineId, harness ?? OPENPROGRAM_HARNESS),
    queryFn: async () => {
      const rows = await listHarnesses(sessionId, machine?.projectId, harness ?? undefined);
      const kept = machineId ? undefined : readCachedLocalHarnesses();
      if (kept) writeCachedLocalHarnesses(cachedEntry ? kept.flatMap((h) => (h.id === harness ? rows : [h])) : [...kept, ...rows]);
      return rows;
    },
    ...(cachedEntry ? { initialData: [cachedEntry] } : {}),
    enabled: !read && !!harness,
    staleTime,
    ...retry,
  });
  const { refetch } = read ? listing : own;
  useEffect(() => {
    const asked = read ? "" : harness ?? "";
    if (!recheck || liveRefreshedLocalHarnesses.has(asked)) return;
    liveRefreshedLocalHarnesses.add(asked);
    void refetch();
  }, [recheck, read, harness, refetch]);
  // Of the two readings the later one says how the harness in use is; what reads no list follows its own.
  const latest = (!read && harness) || Math.max(own.dataUpdatedAt, own.errorUpdatedAt) > Math.max(listing.dataUpdatedAt, listing.errorUpdatedAt) ? own : listing;
  const { data, error, isFetching } = latest;
  const entry = harness ? data?.find((h) => h.id === harness) : undefined;
  return {
    harness: harness ?? null,
    agent: chat?.harness_agent ?? null,
    harnesses: listing.data,
    entry,
    machine,
    reading: !!machine && !listing.data && listing.isFetching,
    removed: isAddedAgent(harness) && !!data && !entry && !isFetching && !error
      && (latest === own || !!machineId || liveRefreshedLocalHarnesses.has("")),
    error: machine && error ? error : undefined,
    provider: chat?.provider,
    model: chat?.model,
  };
}

/** One top-bar dropdown open at a time. */
function useExclusiveOpen(): [boolean, (next: boolean) => void] {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const close = () => setOpen(false);
    window.addEventListener("topbar-close-menus", close);
    return () => window.removeEventListener("topbar-close-menus", close);
  }, []);
  return [open, (next: boolean) => {
    if (next) {
      window.dispatchEvent(new Event("topbar-close-menus"));
    }
    setOpen(next);
  }];
}

function HarnessMark({ harness }: { harness: string | null }) {
  return harness
    ? <AgentMark harness={harness} />
    : <OpenProgramMark />;
}

export function HarnessBadge({ id }: { id: string }) {
  const { text } = useTranslation();
  const [open, setOpen] = useExclusiveOpen();
  const state = useHarness(open);
  const label = harnessName(state);

  return (
    <DropdownMenu open={open} onOpenChange={setOpen} modal={false}>
      <HoverTip
        label={<TipBody
          title={text(`Harness: ${label}`, `Harness：${label}`)}
          detail={text("The engine that runs this conversation's turns. Click to change.", "运行这个对话的引擎。点击更换。")}
        />}
      >
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            id={id}
            data-control="harness"
            // OpenProgram's own engine needs no mention in the simple view; another agent's does.
            data-technical={state.harness ? undefined : ""}
            className={cn(buttonVariants({ variant: "elevated", size: "sm" })) + " runtime-badge agent-badge"}
          >
            <HarnessMark harness={state.harness} />
            <span className="badge-details">{label}</span>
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
        <div className={GROUP_LABEL}>{text("Harness", "Harness")}</div>
        <HarnessRows state={state} onPicked={() => setOpen(false)} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** The harness a conversation runs on, as its chip and the phone's row name it. */
export function harnessName(state: HarnessState): string {
  return state.harness ? state.entry?.label ?? harnessLabel(state.harness) : "OpenProgram";
}

/** OpenProgram and each outside agent: the Harness chip's menu and the phone's Harness row. */
/** Switch the conversation to OpenProgram or an outside agent; the rows
 *  below and the phone's settings popup pick through it. */
export function useHarnessPick(state: HarnessState, onPicked: () => void) {
  const { text } = useTranslation();
  const { sessionId, chatKey } = useBoundChat();
  const client = useQueryClient();
  return async function pick(target: string, entry?: Harness) {
    onPicked();
    if (entry && canSetUp(entry)) {
      openHarnessSetup(chatKey, entry.id);
      return;
    }
    if (entry && canEdit(entry)) {
      navigate(editAddress(entry.id));
      return;
    }
    if ((state.harness ?? OPENPROGRAM_HARNESS) === target) return;
    try {
      const sid = await ensureChatSession(sessionId, chatKey);
      if (!sid) return;
      await switchSessionHarness(sid, target, defaultModel(entry)?.id);
      // Its sign-in and models, before the first message; the chat shows what is missing.
      if (entry?.signIn) void checkHarness(sid, target, state.machine?.projectId).catch(() => {}).then(() => client.invalidateQueries({ queryKey: ["harnesses"] }));
    } catch (e) {
      showToast(text("Could not switch harness: ", "切换 Harness 失败：") + String(e), { tone: "error" });
    }
  };
}

/** Why an outside agent cannot be picked now, else its version. */
export function harnessNote(h: Harness, text: (en: string, zh: string) => string): string | undefined {
  const why = unavailable(h);
  // Where picking it opens the commands for its machine, the ellipsis says that something opens.
  if (canSetUp(h)) return why === "not_installed" ? text("Install…", "安装…") : text("Set up…", "设置…");
  return why === "this_computer_only" ? text("This computer only", "仅限这台电脑")
    : why === "unreachable" ? text("No answer", "没有响应")
    : why === "not_installed" ? canEdit(h) ? text("Command not found…", "找不到命令…") : text("Not installed", "未安装")
    : why === "not_started" ? text("Would not start", "无法启动")
    : why === "not_signed_in" ? text("Not signed in", "未登录")
    : why === "no_models" ? text("No models", "没有模型")
    : h.missingEnv?.length ? text("Value missing", "缺少变量值")
    : !h.signedIn ? text("Not signed in", "未登录")
      : h.version;
}

/** Under the harnesses of a project on another machine: whose they are, or why there are none. */
export function machineNote(state: HarnessState, text: (en: string, zh: string) => string): string {
  const name = state.machine?.name ?? "";
  if (state.error) return machineProblem(state.error, text);
  return state.reading ? text(`Looking for agents on ${name}…`, `正在 ${name} 上查找 Agent…`)
    : text(`Agents run on ${name}, where the project is.`, `Agent 在项目所在的 ${name} 上运行。`);
}

export function HarnessRows({ state, onPicked }: { state: HarnessState; onPicked: () => void }) {
  const { text } = useTranslation();
  const pick = useHarnessPick(state, onPicked);

  const reason = (h: Harness) => harnessNote(h, text);
  const rows = (state.harnesses ?? []).filter((h) => listedInChat(h, state.harness));

  return (
    <>
        <DropdownMenuItem onSelect={() => void pick(OPENPROGRAM_HARNESS)} className={cn(itemCls(false), MENU_ITEM_STATES)}>
          <MenuRow icon={<OpenProgramMark />} label="OpenProgram" checked={!state.harness} />
        </DropdownMenuItem>
        {rows.length ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
        {rows.map((h) => (
          <DropdownMenuItem
            key={h.id}
            disabled={!!unavailable(h) && !canSetUp(h) && !canEdit(h)}
            onSelect={() => void pick(h.id, h)}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
          >
            <MenuRow icon={<AgentMark harness={h.id} />} label={h.label} trail={reason(h) || undefined} checked={state.harness === h.id} />
          </DropdownMenuItem>
        ))}
        {state.machine ? (
          <div className={cn(MENU_NOTE, !!state.error && MENU_NOTE_ERROR)} role="status">{machineNote(state, text)}</div>
        ) : null}
    </>
  );
}

function harnessLabel(harness: string): string {
  return agentName(harness) ?? harness;
}

/** The Agent chip while a harness runs the conversation: the harness's own
 *  agent-like choices, stored on the branch like its other run settings. */
export function HarnessAgentBadge({ id, state }: { id: string; state: HarnessState }) {
  const { text } = useTranslation();
  const [open, setOpen] = useExclusiveOpen();
  const label = harnessAgentLabel(state, text);
  const runner = harnessName(state);

  return (
    <DropdownMenu open={open} onOpenChange={setOpen} modal={false}>
      <HoverTip
        label={<TipBody
          title={text(`Agent: ${label}`, `Agent：${label}`)}
          detail={text(`What ${runner} runs this conversation with. Click to change.`, `${runner} 运行这个对话所用的设置。点击更换。`)}
        />}
      >
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            id={id}
            data-control="agent"
            // Until the harness is read it has no choices to list.
            disabled={!state.entry}
            className={cn(buttonVariants({ variant: "elevated", size: "sm" })) + " runtime-badge agent-badge"}
          >
            <FillIcon><Bot aria-hidden="true" /></FillIcon>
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
        <HarnessAgentRows state={state} onPicked={() => setOpen(false)} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** The harness agent a conversation runs with, as its chip and the phone's row name it. */
export function harnessAgentLabel(state: HarnessState, text: (en: string, zh: string) => string): string {
  // Only a choice the model takes: a personality left from another model no longer applies.
  const current = agentChoices(state.entry, state.model).find((a) => a.id === (state.agent ?? "default"));
  return current ? agentRowLabel(current, text) : state.entry ? text("Default", "默认") : "";
}

/** The harness's built-in choices in the interface language; profiles and named agents keep their names. */
const BUILT_IN_LABELS: Record<string, [string, string]> = {
  default: ["Default", "默认"],
  "personality:pragmatic": ["Pragmatic", "务实"],
  "personality:friendly": ["Friendly", "友好"],
  "personality:none": ["Plain", "朴素"],
};

function agentRowLabel(a: { id: string; label: string }, text: (en: string, zh: string) => string): string {
  const pair = BUILT_IN_LABELS[a.id];
  return pair ? text(pair[0], pair[1]) : a.label;
}

/** A harness's agent choices, grouped by kind: the Agent chip's menu and the phone's Agent row. */
/** A harness's agent choices in their groups, and the pick: the rows
 *  below and the phone's settings popup. */
export function useHarnessAgents(state: HarnessState, onPicked: () => void) {
  const { text } = useTranslation();
  const { sessionId, chatKey } = useBoundChat();
  const choices = agentChoices(state.entry, state.model);
  const currentId = state.agent ?? "default";

  async function pick(agent: string) {
    onPicked();
    if (agent === currentId) return;
    try {
      const sid = await ensureChatSession(sessionId, chatKey);
      if (sid) await chooseHarnessAgent(sid, agent);
    } catch (e) {
      showToast(text("Could not change the agent: ", "更换 Agent 失败：") + String(e), { tone: "error" });
    }
  }

  const named = choices.some((a) => a.kind === "agent");
  const groups: { title: string | null; kind: string }[] = [
    // Beside Claude Code's named agents, its default needs no heading of its own.
    { title: named ? null : text("Agent", "Agent"), kind: "default" },
    { title: text("Profiles", "配置"), kind: "profile" },
    { title: text("Personality", "性格"), kind: "personality" },
    { title: text("Agents", "Agent"), kind: "agent" },
  ];
  const shown = groups.filter((g) => choices.some((a) => a.kind === g.kind));
  const label = (a: { id: string; label: string }) => agentRowLabel(a, text);
  return { choices, currentId, shown, pick, label };
}

export function HarnessAgentRows({ state, onPicked }: { state: HarnessState; onPicked: () => void }) {
  const { text } = useTranslation();
  const { choices, currentId, shown, pick } = useHarnessAgents(state, onPicked);
  return (
    <>
      {shown.map((group, index) => (
        <div key={group.kind}>
          {index ? <DropdownMenuSeparator className={MENU_SEPARATOR} /> : null}
          {group.title ? <div className={GROUP_LABEL}>{group.title}</div> : null}
          {choices.filter((a) => a.kind === group.kind).map((a) => (
            <DropdownMenuItem key={a.id} onSelect={() => void pick(a.id)} className={cn(itemCls(false), MENU_ITEM_STATES)}>
              <MenuRow label={agentRowLabel(a, text)} checked={a.id === currentId} />
            </DropdownMenuItem>
          ))}
        </div>
      ))}
      {choices.length <= 1 ? (
        <>
          <DropdownMenuSeparator className={MENU_SEPARATOR} />
          <DropdownMenuItem
            onSelect={() => {
              onPicked();
              navigate("/agents");
            }}
            className={cn(itemCls(false), MENU_ITEM_STATES)}
          >
            <MenuRow
              icon={<SolarIcon name="settings-minimalistic" size={16} fit="fill" className="text-text-muted" />}
              label={text("Manage agents…", "管理 Agents…")}
            />
          </DropdownMenuItem>
        </>
      ) : null}
    </>
  );
}
