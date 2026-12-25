"use client";

/**
 * Slash-menu state machine for the composer.
 *
 * The MENU is shown while the user is still typing the command NAME —
 * the value starts with `/` and holds no space yet (`/he` filtering for
 * `/help`). Typing the space that starts the arguments closes it.
 *
 * DISPATCH is independent of that: `runCommand` resolves the first word
 * against the registry, so `/compact 5000` still runs as a command with
 * the menu closed, while `/usr/local is missing` — a leading slash that
 * names nothing — falls through to a normal turn. A command that changes
 * the history (`needsIdle`) waits for an idle chat and says so.
 *
 * The matching close animation is debounced by `ANIM_MS` so the
 * filter list can fade out before unmount; `openMenu` cancels any
 * pending close timer so re-typing while closing doesn't drop the
 * incoming filter.
 */

import { appendLocalNotice } from "@/lib/chat/transcript/apply-read";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";

import { useSessionStore } from "@/lib/session-store";
import { skillHref, useSkills } from "@/lib/abilities/skills-store";
import { onStartupReady } from "@/lib/net/startup-ready";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { openNewPrivateChat } from "@/lib/tabs/navigation/open-session";
import { newSession } from "@/lib/runtime-bridge/session/conversations";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";

import { mentionScopeParams, type MentionScope } from "../attach/mention/at-mention";
import { SLASH_COMMANDS, type SlashCommand, type SlashContext, type SlashOutcome } from "./slash-commands";

interface PluginCommand {
  plugin: string;
  name: string;
  description: string;
  prompt: string;
}

// Unified-registry view (see openprogram/runtime/commands). Phase-1 wires the
// file-backed user/project layers + plugin adapter through this list;
// skills and MCP still come in through their own slash injection
// paths until Phase 3-4 lands.
interface UnifiedCommand {
  name: string;
  source: string;          // "builtin" | "plugin" | "user" | "project" | ...
  source_label: string;
  description: string;
  argument_hint: string;
  user_invocable: boolean;
  hidden: boolean;
  type?: string;           // "prompt" | "local" | "mcp_prompt"
}

const ANIM_MS = 380;

/** What the submitting composer supplies: its run state and send paths. */
/** GET /api/commands and the older /api/plugins/commands. */
interface CommandsReply<C> { commands?: C[]; untrusted_skills?: UntrustedSkill[] }
/** A skill of the chat's project that no chat is offered yet. */
interface UntrustedSkill { name: string; description: string; source: string; project_id: string }
/** POST /api/commands/invoke. */
interface CommandInvokeReply { ok?: boolean; kind?: string; rendered?: unknown }

type Submitter = Pick<SlashContext, "busy" | "sendChat" | "sendCommand" | "toggleVoice" | "toggleCompare">;

/** Commands available in the current execution engine: an external harness
 *  (Codex, Claude Code, …) runs tools in its own sandbox, so OpenProgram's
 *  `/sandbox` toggle does not apply. */
export function filterSlashCommands(
  commands: readonly SlashCommand[],
  options: { outsideHarness?: boolean },
): SlashCommand[] {
  if (!options.outsideHarness) return [...commands];
  return commands.filter((c) => c.name !== "/sandbox");
}

interface UseSlashMenuArgs {
  input: string;
  textareaRef: RefObject<HTMLTextAreaElement | null>;
  send: (payload: unknown) => boolean;
  /** /context 命令触发：打开 token breakdown 面板。 */
  openContextPanel?: () => void;
  /** Split-view pane: target this session instead of the focused one. */
  boundSessionId?: string | null;
  /** The chat the commands are for: its project adds its own. A chat that
   *  is not created yet names the project picked for it. */
  chat?: MentionScope | null;
  /** True when the conversation runs in an external harness (Codex, Claude Code, …). */
  outsideHarness?: boolean;
}

export interface SlashMenuHook {
  query: string | null;
  closing: boolean;
  matches: SlashCommand[];
  visible: boolean;
  /** Index of the keyboard-highlighted command in `matches`. */
  activeIndex: number;
  /** Move the highlight by `delta`, wrapping around the list. */
  move: (delta: number) => void;
  close: () => void;
  /** Tell the menu whether the composer textarea is focused — the menu
   *  is only shown while focused, and re-appears on re-focus if the
   *  input still holds a `/…` query. */
  setFocused: (focused: boolean) => void;
  /** Dispatch `text` as a slash command, or return null when its
   *  leading word isn't a registered command name. This — not the menu's
   *  open/closed state — is what decides whether a submit is a command,
   *  so `/compact 5000` still runs after the space closed the menu while
   *  prose that merely starts with `/` is sent as a normal turn. The
   *  submitter supplies the run state and its send path. */
  /** `setInput` replaces the composer's own for a command typed elsewhere. */
  runCommand: (text: string, submitter: Submitter & { setInput?: SlashContext["setInput"] }) => SlashOutcome;
}

export function useSlashMenu({ input, textareaRef, send, openContextPanel, boundSessionId, chat = null, outsideHarness = false }: UseSlashMenuArgs): SlashMenuHook {
  const focusedSessionId = useSessionStore((s) => s.currentSessionId);
  // A split-view pane targets its own session; unbound follows focus.
  const currentSessionId = boundSessionId ?? focusedSessionId;
  const setComposerInputFor = useSessionStore((s) => s.setComposerInputFor);
  const setComposerInputUnbound = useSessionStore((s) => s.setComposerInput);
  const setComposerInput = useCallback(
    (value: string) =>
      boundSessionId == null
        ? setComposerInputUnbound(value)
        : setComposerInputFor(boundSessionId, value),
    [boundSessionId, setComposerInputUnbound, setComposerInputFor],
  );
  const skillChanges = useSkills((s) => s.changes);

  // Unified slash-command list — plugin + user + project layers
  // arrive through ``/api/commands``. The legacy
  // ``/api/plugins/commands`` is also fetched as a fallback for any
  // host that hasn't restarted onto the new registry yet.
  const [unifiedCommands, setUnifiedCommands] = useState<UnifiedCommand[]>([]);
  // Only the fallback below draws the skills themselves.
  const skills = useSkills((s) => (unifiedCommands.length > 0 ? null : s.skills));
  const [pluginCommands, setPluginCommands] = useState<PluginCommand[]>([]);
  const [untrustedSkills, setUntrustedSkills] = useState<UntrustedSkill[]>([]);

  // The menu shows once a `/` is typed: the lists behind it are read then, or
  // after what the first screen shows, whichever comes first. Another chat
  // can be of another project, and a skill can change: the list is read again
  // when a `/` is typed after that, never for a chat that is only opened.
  const typing = input.trimStart().startsWith("/");
  const chatQuery = mentionScopeParams(chat, new URLSearchParams()).toString();
  const commandsUrl = chatQuery ? `/api/commands?${chatQuery}` : "/api/commands";
  const readFor = useRef<string | null>(null);
  useEffect(() => {
    const key = `${commandsUrl}#${skillChanges ?? 0}`;
    const read = () => {
      if (readFor.current === key) return;
      readFor.current = key;
      fetch(commandsUrl)
        .then(async (r) => (r.ok ? await r.json() as CommandsReply<UnifiedCommand> : null))
        .then((d) => {
          if (readFor.current !== key) return true;
          if (d && Array.isArray(d.commands)) {
            setUnifiedCommands(d.commands);
            setUntrustedSkills(Array.isArray(d.untrusted_skills) ? d.untrusted_skills : []);
            return true;
          }
          return false;
        })
        .then((hit) => {
          if (hit) return;
          // Fallback: pre-Phase-1 backend.
          void useSkills.getState().fetchSkills();
          fetch("/api/plugins/commands")
            .then(async (r) => (r.ok ? await r.json() as CommandsReply<PluginCommand> : null))
            .then((d) => {
              if (d && Array.isArray(d.commands)) setPluginCommands(d.commands);
            })
            .catch(() => { /* offline / not wired — ignore */ });
        })
        .catch(() => { /* offline / not wired — ignore */ });
    };
    if (typing) read();
    else if (readFor.current === null) return onStartupReady(read);
  }, [typing, commandsUrl, skillChanges]);

  const [query, setQuery] = useState<string | null>(null);
  const [closing, setClosing] = useState(false);
  const [focused, setFocused] = useState(false);
  const closeTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const open = useCallback((q: string) => {
    if (closeTimerRef.current) {
      clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
    setClosing(false);
    setQuery(q);
    document.body.classList.add("slash-menu-open");
  }, []);

  const close = useCallback(() => {
    setClosing(true);
    document.body.classList.remove("slash-menu-open");
    if (closeTimerRef.current) clearTimeout(closeTimerRef.current);
    closeTimerRef.current = setTimeout(() => {
      setQuery(null);
      setClosing(false);
      closeTimerRef.current = null;
    }, ANIM_MS);
  }, []);

  // The menu is shown only while the textarea is focused AND the input
  // holds a bare `/…` query. Re-runs on focus changes too, so clicking
  // back into a textarea that still contains `/foo` re-opens it, and
  // clicking away closes it.
  useEffect(() => {
    const v = input.trim();
    if (focused && v.startsWith("/") && !v.includes(" ")) {
      open(v.toLowerCase());
    } else if (query !== null) {
      close();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [input, focused]);

  // Legacy skill→slash synthesis. Once the unified ``/api/commands``
  // registry is online its ``source: "skill"`` entries supersede
  // these — without the gate the menu would show every skill twice.
  // We keep the legacy path as a fallback for hosts that haven't
  // restarted onto the Phase-3 backend yet.
  const skillCommands = useMemo<SlashCommand[]>(() => {
    if (!skills) return [];
    return skills
      .filter((s) => s.enabled && s.trusted !== false)
      .map<SlashCommand>((s) => ({
        name: "/" + s.name,
        source: "skill",
        description: s.description || translateText(`Activate the ${s.name} skill`, `启用 Skill：${s.name}`),
        run(rest, { setInput }) {
          const trail = rest ? " " + rest : " ";
          setInput("/skill " + s.name + trail, true);
          return true;
        },
      }));
  }, [skills]);

  // Unified registry — every entry is invoked by POSTing to
  // ``/api/commands/invoke`` which resolves + renders + returns the
  // rendered prompt. The composer drops the rendered text into the
  // textarea so the user can review before sending (consistent with
  // how the legacy plugin slash commands behaved).
  const draftProjectId = chat?.projectId ?? null;
  const unifiedSlashCommands = useMemo<SlashCommand[]>(() => {
    // A name the composer runs itself (/keybindings opens Settings) wins,
    // as the terminal UI's own commands win there.
    const local = new Set(SLASH_COMMANDS.map((c) => c.name.slice(1)));
    return unifiedCommands
      .filter((c) => c.user_invocable !== false && !c.hidden && !local.has(c.name))
      .map<SlashCommand>((c) => ({
        name: c.name.startsWith("/") ? c.name : "/" + c.name,
        source: c.source,
        description:
          c.description || translateText(`${c.source_label || c.source} command`, `来自 ${c.source_label || c.source} 的命令`),
        args: c.argument_hint || undefined,
        run(rest, { setInput, sessionId, sendCommand }) {
          const text = "/" + c.name + (rest ? " " + rest : "");
          // Local builtins are stateful host actions. Send the original
          // command through the chat WS, whose backend owns the handler;
          // /api/commands/invoke is render-only and deliberately does not
          // execute local handlers. They go out as this composer's
          // conversation (a draft's own id and settings), never as a bare
          // frame the server would give a conversation of its own.
          if (c.type === "local") return sendCommand(text);
          void fetch("/api/commands/invoke", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text, session_id: sessionId, ...(draftProjectId ? { project_id: draftProjectId } : {}) }),
          })
            .then(async (r) => (r.ok ? await r.json() as CommandInvokeReply : null))
            .then((res) => {
              if (res && res.ok && res.kind === "prompt") {
                setInput(typeof res.rendered === "string" ? res.rendered : "", true);
              } else {
                // Render-time failure — drop the raw text so the user
                // can see what they typed and edit instead of losing it.
                setInput(text + " ", true);
              }
            })
            .catch(() => setInput(text + " ", true));
          return true;
        },
      }));
  }, [unifiedCommands, draftProjectId]);

  // A skill that came with the project and that nobody has trusted yet: the
  // entry opens its page, where it can be read and trusted.
  const untrustedCommands = useMemo<SlashCommand[]>(() => untrustedSkills.map((s) => ({
    name: "/" + s.name,
    source: "skill",
    description: translateText(
      `Not trusted yet: read it on its page first. ${s.description}`,
      `尚未信任：请先在它的页面阅读。${s.description}`,
    ),
    run() {
      navigate(skillHref(s.name, { projectId: s.project_id, source: s.source }));
      return true;
    },
  })), [untrustedSkills]);

  // Legacy fallback (only populated if /api/commands didn't respond).
  const pluginSlashCommands = useMemo<SlashCommand[]>(() => {
    return pluginCommands.map<SlashCommand>((c) => ({
      name: c.name.startsWith("/") ? c.name : "/" + c.name,
      source: "plugin",
      description: c.description || translateText(`Plugin command from ${c.plugin}`, `来自插件 ${c.plugin} 的命令`),
      run(rest, { setInput }) {
        const trail = rest ? " " + rest : " ";
        setInput((c.prompt || c.name) + trail, true);
        return true;
      },
    }));
  }, [pluginCommands]);

  const allCommands = useMemo<SlashCommand[]>(
    () => filterSlashCommands(
      [
        ...SLASH_COMMANDS,
        ...unifiedSlashCommands,
        ...pluginSlashCommands,
        ...skillCommands,
        ...untrustedCommands,
      ],
      { outsideHarness },
    ),
    [unifiedSlashCommands, pluginSlashCommands, skillCommands, untrustedCommands, outsideHarness],
  );

  const matches = useMemo<SlashCommand[]>(() => {
    if (query === null) return [];
    if (query === "/") return allCommands;
    // Tiered matching: name-prefix hits win outright; only when no
    // name starts with the query do we widen to name-substring
    // ("/pdf" → anthropic-skills/pdf), and only when that's empty
    // too do we fall back to description search. Without the tiers a
    // fully-typed "/compact" kept dragging in every command whose
    // description merely mentions "compaction".
    const term = query.slice(1); // drop leading "/"
    const byPrefix = allCommands.filter((c) =>
      c.name.toLowerCase().startsWith(query),
    );
    if (byPrefix.length > 0) return byPrefix;
    const byName = allCommands.filter((c) =>
      c.name.toLowerCase().includes(term),
    );
    if (byName.length > 0) return byName;
    return allCommands.filter((c) =>
      (c.description || "").toLowerCase().includes(term),
    );
  }, [query, allCommands]);

  // Keyboard highlight — starts at -1 ("no highlight yet"). The first
  // ArrowDown / ArrowUp lights up an item; before that, nothing in
  // the menu is highlighted, so the user's eye isn't drawn to a
  // command they didn't pick. Filter changes also reset to -1 — the
  // previously-highlighted index would point at a different command
  // after the filter, which is confusing.
  const [activeIndex, setActiveIndex] = useState<number>(-1);
  useEffect(() => {
    setActiveIndex(-1);
  }, [query]);

  const move = useCallback(
    (delta: number) => {
      setActiveIndex((i) => {
        const n = matches.length;
        if (n === 0) return -1;
        // First move from "no highlight" lands on either the top or
        // bottom item depending on direction, instead of wrapping
        // from -1 (which would be confusing).
        if (i < 0) return delta > 0 ? 0 : n - 1;
        return (i + delta + n) % n;
      });
    },
    [matches.length],
  );

  // Set when a command writes the box itself (/help, a fallback skill or
  // plugin command): that text is the result, so the submit must not clear it.
  const filledRef = useRef(false);
  const slashContext = useMemo<Omit<SlashContext, keyof Submitter>>(
    () => ({
      sessionId: currentSessionId,
      send,
      // Same as the New chat button: a draft tab of its own, so the first
      // message carries that draft's permission mode, Agent and project.
      newConversation: () => {
        newSession(useCenterTabs.getState().openDraftSessionTab());
      },
      newPrivateConversation: () => { openNewPrivateChat(); },
      setInput: (value, focus) => {
        filledRef.current = true;
        setComposerInput(value);
        if (focus) {
          requestAnimationFrame(() => textareaRef.current?.focus());
        }
      },
      showLocalReply: (content) => {
        if (!currentSessionId) return;
        appendLocalNotice(currentSessionId, {
          id: "local_cmd_" + Date.now().toString(36),
          role: "system",
          rowKind: "system_text",
          content,
          status: "done",
        });
      },
      openContextPanel,
    }),
    [currentSessionId, send, setComposerInput, textareaRef, openContextPanel],
  );

  // Resolve `"/compact 5000"` → the `/compact` entry + `"5000"`. The
  // FIRST WORD is the command name; everything after the first space is
  // the argument string. A leading `/` that doesn't name a registered
  // command resolves to null, which is what keeps `/usr/bin/foo is
  // broken` a normal chat turn.
  const resolve = useCallback(
    (text: string): { cmd: SlashCommand; rest: string } | null => {
      if (!text.startsWith("/")) return null;
      const space = text.indexOf(" ");
      const cmdName = space === -1 ? text : text.slice(0, space);
      const rest = space === -1 ? "" : text.slice(space + 1).trim();
      const cmd = allCommands.find((c) => c.name === cmdName);
      return cmd ? { cmd, rest } : null;
    },
    [allCommands],
  );

  const runCommand = useCallback(
    (text: string, submitter: Submitter & { setInput?: SlashContext["setInput"] }): SlashOutcome => {
      const hit = resolve(text);
      if (!hit) return null;
      if (hit.cmd.ignoredWhileBusy && submitter.busy) return "failed";
      if (hit.cmd.needsIdle && submitter.busy) {
        showToast(translateText(
          `${hit.cmd.name} changes this conversation's history. Run it when the current turn has finished, or stop the turn first.`,
          `${hit.cmd.name} 会改动这段对话的历史。等当前这一轮结束，或先停止它，再执行。`,
        ), { tone: "warn" });
        return "failed";
      }
      filledRef.current = false;
      if (!hit.cmd.run(hit.rest, { ...slashContext, ...submitter, setInput: submitter.setInput ?? slashContext.setInput })) return "failed";
      return filledRef.current ? "filled" : "ran";
    },
    [slashContext, resolve],
  );

  return {
    query,
    closing,
    matches,
    visible: query !== null && matches.length > 0,
    activeIndex: Math.min(activeIndex, Math.max(0, matches.length - 1)),
    move,
    close,
    setFocused,
    runCommand,
  };
}
