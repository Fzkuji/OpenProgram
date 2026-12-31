"use client";

/**
 * Live Terminal card on a Workbench board.
 *
 * Reuses OpenProgram's real xterm.js setup (`loadXterm`, `terminalTheme`),
 * `TerminalContextMenu`, and `replayTerminalHistory`. If `node.terminalId`
 * matches an existing Agent terminal resource, attaches directly via
 * `TerminalResourceView` instead of spawning a second shell.
 *
 * Shells spawn lazily only after the card enters live mode (or the user clicks
 * Start) and keep running while the card is not drawn; it attaches again when
 * it comes back. Stop, removing the card (workbench-preview.tsx) and closing
 * the board's tab (bridge-terminals.ts) end them.
 */

import { useEffect, useRef, useState } from "react";
import type { Terminal as XTermTerminal } from "@xterm/xterm";
import { ExternalLink, Play, RotateCcw, Square, TerminalSquare } from "lucide-react";
import { TerminalContextMenu } from "@/components/center-tabs/pages/terminal-context-menu";
import { projectAbsPath } from "@/components/files/tree/file-tree-query";
import { loadXterm, TerminalResourceView, terminalTheme } from "@/components/session-resources/terminal-resources";
import { Button } from "@/components/ui/button";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { replayTerminalHistory } from "@/lib/desktop/terminal-replay";
import { useTerminalResources } from "@/lib/desktop/terminal-resources";
import { useTranslation } from "@/lib/i18n";
import { formatCardCwd, type CanvasTerminalNode } from "@/lib/workbench/live-cards";
import styles from "./workbench-preview.module.css";

type CardTerminalStatus = "idle" | "starting" | "running" | "exited" | "error";

export function LiveTerminalCard({
  node,
  projectId,
  ptyId,
  live,
  onOpenTab,
}: {
  node: CanvasTerminalNode;
  projectId: string;
  /** The id of the shell this card runs (workbenchTerminalId). */
  ptyId: string;
  live: boolean;
  onOpenTab?: () => void;
}) {
  const { text } = useTranslation();
  const agentResource = useTerminalResources((s) => (node.terminalId ? s.rows[node.terminalId] : undefined));

  if (agentResource) {
    return (
      <div className={styles.liveCard} data-live={live || undefined}>
        <div className={styles.liveCardBar}>
          <TerminalSquare size={14} className={styles.liveCardGlyph} aria-hidden="true" />
          <span className={styles.liveCardTitle}>{node.label || agentResource.shell?.label || text("Terminal", "终端")}</span>
          {onOpenTab && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Open in tab", "在标签页打开")}
              data-tip={text("Open in tab", "在标签页打开")}
              tabIndex={live ? 0 : -1}
              onClick={onOpenTab}
            >
              <ExternalLink size={14} aria-hidden="true" />
            </button>
          )}
        </div>
        <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden" style={live ? undefined : { pointerEvents: "none" }}>
          <TerminalResourceView
            resource={agentResource}
            sessionId={agentResource.session_ids[0] || ""}
            active={live}
            onHide={() => onOpenTab?.()}
          />
        </div>
      </div>
    );
  }

  return <ShellTerminalCard node={node} projectId={projectId} ptyId={ptyId} live={live} onOpenTab={onOpenTab} />;
}

function ShellTerminalCard({
  node,
  projectId,
  ptyId,
  live,
  onOpenTab,
}: {
  node: CanvasTerminalNode;
  projectId: string;
  ptyId: string;
  live: boolean;
  onOpenTab?: () => void;
}) {
  const { text } = useTranslation();
  const textRef = useRef(text);
  useEffect(() => { textRef.current = text; }, [text]);

  const bridge = desktopBridge();
  const api = bridge?.terminal;

  // Spawn lazily once the card first enters live mode (or user clicks Start);
  // a shell that is already running is attached to at once.
  const running = useTerminalResources((s) => s.rows[ptyId]?.status === "running");
  const [activated, setActivated] = useState(live || running);
  if ((live || running) && !activated) setActivated(true);

  const [restartNonce, setRestartNonce] = useState(0);
  const [status, setStatus] = useState<CardTerminalStatus>("idle");
  const [exitCode, setExitCode] = useState<number | undefined>();
  const [errorCode, setErrorCode] = useState("");
  const [resolvedProjectPath, setResolvedProjectPath] = useState<string | null>(null);
  const [cwdResolved, setCwdResolved] = useState(Boolean(node.cwd?.trim()));
  const [startedIn, setStartedIn] = useState("");

  const hostRef = useRef<HTMLDivElement | null>(null);
  const terminalRef = useRef<XTermTerminal | null>(null);

  useEffect(() => {
    if (node.cwd?.trim()) return;
    let current = true;
    void projectAbsPath(projectId)
      .then((root) => { if (current && root) setResolvedProjectPath(root); })
      .catch(() => { /* fallback to home directory */ })
      .finally(() => { if (current) setCwdResolved(true); });
    return () => { current = false; };
  }, [node.cwd, projectId]);

  const cwdReady = Boolean(node.cwd?.trim()) || cwdResolved;
  const targetCwd = node.cwd?.trim() || resolvedProjectPath || undefined;

  useEffect(() => {
    const host = hostRef.current;
    if (!api || !activated || !cwdReady || !host) return;

    let disposed = false;
    let replayed = false;
    let resizeObserver: ResizeObserver | undefined;
    let themeObserver: MutationObserver | undefined;
    let terminal: XTermTerminal | undefined;
    let input: import("@xterm/xterm").IDisposable | undefined;

    const unsubscribe = api.onData((payload) => {
      if (payload.id !== ptyId || !terminal || !replayed) return;
      if (payload.data) terminal.write(payload.data);
      if (payload.done) {
        terminal.writeln("");
        const code = typeof payload.exitCode === "number" ? `: ${payload.exitCode}` : "";
        terminal.writeln(textRef.current(`[process exited${code}]`, `[进程已退出${code}]`));
        terminal.options.disableStdin = true;
        terminal.options.cursorBlink = false;
        setExitCode(payload.exitCode);
        setStatus("exited");
      }
    });

    void (async () => {
      setStatus("starting");
      setErrorCode("");
      setExitCode(undefined);
      const [{ Terminal }, { FitAddon }] = await loadXterm();
      if (disposed) return;

      const fsPx = Number.parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--fs-xs"));
      const terminalOptions: import("@xterm/xterm").ITerminalOptions = {
        allowProposedApi: false,
        cursorBlink: true,
        cursorStyle: "bar",
        fontFamily: getComputedStyle(document.documentElement).getPropertyValue("--font-mono").trim() || "monospace",
        lineHeight: 1.25,
        scrollback: 5_000,
        theme: terminalTheme(),
      };
      terminalOptions.fontSize = Number.isFinite(fsPx) && fsPx > 0 ? fsPx : 12;
      terminal = new Terminal(terminalOptions);
      terminalRef.current = terminal;
      const fit = new FitAddon();
      terminal.loadAddon(fit);
      terminal.open(host);
      fit.fit();

      const history = await api.history?.(ptyId).catch(() => null);
      if (disposed) return;
      if (history?.runs.length) {
        await replayTerminalHistory(
          terminal,
          history,
          () => fit.fit(),
          textRef.current(
            "The program above has ended. A new one starts below.",
            "以上程序已结束，下面是新启动的程序。",
          ),
        );
        if (disposed) return;
      }
      replayed = true;
      input = terminal.onData((data) => api.write(ptyId, data));
      terminal.attachCustomKeyEventHandler((event) => {
        if (event.type !== "keydown" || !terminal) return true;
        const key = event.key.toLowerCase();
        if (key === "c" && event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey) {
          api.write(ptyId, "\x03");
          return false;
        }
        return true;
      });

      const result = await api.start({
        id: ptyId,
        ...(targetCwd ? { cwd: targetCwd } : {}),
        preset: "shell",
        cols: terminal.cols,
        rows: terminal.rows,
      });
      if (disposed) {
        terminal.dispose();
        return;
      }
      if (!result.ok) {
        setErrorCode(result.error ?? "terminal_start_failed");
        setStatus("error");
        terminal.options.disableStdin = true;
        terminal.options.cursorBlink = false;
        return;
      }
      if (result.start_cwd) setStartedIn(result.start_cwd);
      setStatus("running");

      resizeObserver = new ResizeObserver(() => {
        if (!terminal || disposed) return;
        fit.fit();
        api.resize(ptyId, terminal.cols, terminal.rows);
      });
      resizeObserver.observe(host);

      themeObserver = new MutationObserver(() => {
        if (terminal && !disposed) terminal.options.theme = terminalTheme();
      });
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme", "class", "style"],
      });
      if (document.head) {
        themeObserver.observe(document.head, { childList: true, subtree: true, characterData: true });
      }
      if (!result.reused) terminal.focus();
    })().catch(() => {
      if (!disposed) {
        setErrorCode("terminal_renderer_failed");
        setStatus("error");
      }
    });

    return () => {
      disposed = true;
      unsubscribe();
      resizeObserver?.disconnect();
      themeObserver?.disconnect();
      input?.dispose();
      terminal?.dispose();
      if (terminalRef.current === terminal) terminalRef.current = null;
    };
  }, [activated, api, cwdReady, ptyId, restartNonce, targetCwd]);

  const focusTerminal = () => terminalRef.current?.focus();
  const pasteTerminal = () => {
    if (!api || status !== "running") return;
    void navigator.clipboard.readText()
      .then((content) => { if (content) api.write(ptyId, content); })
      .catch(() => { /* ignore clipboard denial */ })
      .finally(focusTerminal);
  };
  const restart = () => {
    if (!api) return;
    api.stop(ptyId);
    api.forget?.(ptyId);
    setActivated(true);
    setRestartNonce((n) => n + 1);
  };
  const stop = () => {
    if (!api || status !== "running") return;
    api.stop(ptyId);
    if (terminalRef.current) {
      terminalRef.current.writeln(text("\r\n[process stopped]", "\r\n[进程已停止]"));
      terminalRef.current.options.disableStdin = true;
      terminalRef.current.options.cursorBlink = false;
    }
    setStatus("exited");
    setExitCode(undefined);
  };

  const cwdLabel = formatCardCwd(startedIn || node.cwd, resolvedProjectPath);
  const statusText = status === "idle"
    ? text("Idle", "未启动")
    : status === "starting"
      ? text("Starting", "启动中")
      : status === "running"
        ? text("Running", "运行中")
        : status === "error"
          ? errorCode || text("Error", "错误")
          : typeof exitCode === "number"
            ? text(`Exited ${exitCode}`, `已退出 ${exitCode}`)
            : text("Stopped", "已停止");

  return (
    <div className={styles.terminalCard} data-live={live || undefined}>
      <div className={styles.liveCardBar}>
        <TerminalSquare size={14} className={styles.liveCardGlyph} aria-hidden="true" />
        <span className={styles.liveCardTitle}>{node.label || text("Terminal", "终端")}</span>
        <span className={`${styles.terminalStatus} ${styles[`terminalStatus_${status}`] ?? ""}`} role="status">
          <i aria-hidden="true" />
          <span>{statusText}</span>
        </span>
        <span className={styles.liveCardMeta} data-tip={cwdLabel}>{cwdLabel}</span>
        <div className="inline-flex shrink-0 items-center gap-0.5">
          {api && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Restart terminal", "重启终端")}
              data-tip={text("Restart terminal", "重启终端")}
              tabIndex={live ? 0 : -1}
              disabled={status === "starting"}
              onClick={restart}
            >
              <RotateCcw size={14} aria-hidden="true" />
            </button>
          )}
          {api && status === "running" && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Stop terminal", "停止终端")}
              data-tip={text("Stop terminal", "停止终端")}
              tabIndex={live ? 0 : -1}
              onClick={stop}
            >
              <Square size={12} aria-hidden="true" />
            </button>
          )}
          {onOpenTab && (
            <button
              type="button"
              className={styles.liveCardIconBtn}
              aria-label={text("Open in tab", "在标签页打开")}
              data-tip={text("Open in tab", "在标签页打开")}
              tabIndex={live ? 0 : -1}
              onClick={onOpenTab}
            >
              <ExternalLink size={14} aria-hidden="true" />
            </button>
          )}
        </div>
      </div>

      {!api ? (
        <div className={styles.terminalPlaceholder}>
          <TerminalSquare size={24} aria-hidden="true" />
          <span>{text("Local terminals require the desktop app.", "本地终端需要桌面应用。")}</span>
        </div>
      ) : !activated ? (
        <div className={styles.terminalPlaceholder}>
          <TerminalSquare size={24} aria-hidden="true" />
          <span>{cwdLabel}</span>
          <Button type="button" variant="elevated" size="sm" tabIndex={live ? 0 : -1} onClick={() => setActivated(true)}>
            <Play size={14} aria-hidden="true" />
            {text("Start terminal", "启动终端")}
          </Button>
        </div>
      ) : (
        <TerminalContextMenu
          terminal={() => terminalRef.current}
          onPaste={pasteTerminal}
          canPaste={status === "running"}
          onClose={focusTerminal}
        >
          <div
            ref={hostRef}
            className={`min-h-0 min-w-0 flex-1 overflow-hidden px-2 pt-1.5 pb-1 ${styles.terminalHost}`}
            style={live ? undefined : { pointerEvents: "none" }}
            aria-label={node.label || text("Terminal", "终端")}
            onPointerDown={live ? focusTerminal : undefined}
          />
        </TerminalContextMenu>
      )}
    </div>
  );
}
