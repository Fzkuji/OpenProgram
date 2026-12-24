import assert from "node:assert/strict";
import { afterEach, beforeEach, describe, test } from "node:test";

import { installLoader, STUBS } from "../_support/load.mjs";
import { installDom, render, resizeObservers } from "../_support/dom.mjs";

// xterm needs a real canvas; this fake records what the page does to it.
const XTERM = `
export class Terminal {
  constructor(options) {
    this.options = { ...options };
    this.cols = 80; this.rows = 24;
    this.written = []; this.cleared = 0; this.disposed = false; this.selection = "";
    this.keyHandler = null; this.dataHandler = null;
    globalThis.__terminals.push(this);
  }
  loadAddon() {}
  open(host) { this.host = host; }
  onData(cb) { this.dataHandler = cb; return { dispose() {} }; }
  onSelectionChange() { return { dispose() {} }; }
  attachCustomKeyEventHandler(handler) { this.keyHandler = handler; }
  write(data, done) { this.written.push(data); done?.(); }
  resize(cols, rows) { this.cols = cols; this.rows = rows; }
  writeln(line) { this.written.push(line + "\\n"); }
  clear() { this.cleared += 1; }
  focus() {}
  getSelection() { return this.selection; }
  hasSelection() { return Boolean(this.selection); }
  dispose() { this.disposed = true; }
}`;

const CONTEXT_MENU = `
import { createElement as h } from "react";
const pass = ({ children }) => h("div", null, children);
export const ContextMenu = pass;
export const ContextMenuTrigger = ({ children }) => children;
export const ContextMenuContent = ({ children }) => h("div", { role: "menu" }, children);
export const ContextMenuItem = ({ children }) => h("div", { role: "menuitem" }, children);
export const ContextMenuSeparator = () => h("hr");
`;

installLoader({
  replace: {
    "/components/ui/context-menu.tsx": CONTEXT_MENU,
    "/components/center-tabs/pages/terminal-shell-menu.tsx":
      "export const TerminalShellMenu = ({ current, preset }) => `shell:${preset === 'claude' ? 'Claude Code' : current}`;",
  },
  stubs: {
    "@/lib/i18n": STUBS.i18n,
    "@xterm/xterm": XTERM,
    "@xterm/addon-fit": "export class FitAddon { fit() {} }",
    "@/lib/desktop/desktop-bridge": [
      "export const desktopBridge = () => globalThis.__bridge ?? null;",
      "export const desktopTerminalId = (bridge, preset, tab) => `terminal:${bridge.windowId}:${preset}${tab ? `:${tab}` : ''}`;",
    ].join("\n"),
    "@/lib/files/files-shared": "export const useCurrentProject = () => globalThis.__project;",
    "@/components/solar-icons": "export const SolarIcon = () => null;",
    "@/components/chat/messages/editing/quote-to-chat": "export const appendToComposer = () => {};",
    "@/lib/chat/resources/target-chat": "export const targetChat = () => null;",
    "@/lib/chat/resources/terminal-selection": "export const terminalSelectionText = (text) => text;",
    "@/lib/format-utils/toast": "export const showToast = () => {};",
  },
});
const window = installDom();
globalThis.MutationObserver = window.MutationObserver ?? class { observe() {} disconnect() {} };
// Theme colours come back as the `var(--token, fallback)` the page asked for.
globalThis.getComputedStyle = (element) => ({
  color: element.style?.color ?? "",
  getPropertyValue: () => "",
});

const { createElement } = await import("react");
const { TerminalPage } = await import("@/components/center-tabs/pages/terminal-page");
const { useMachines } = await import("@/lib/machines/store");

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));

function setPlatform(platform) {
  Object.defineProperty(globalThis.navigator, "platform", { value: platform, configurable: true });
}
const clipboard = { written: [], text: "" };
Object.defineProperty(globalThis.navigator, "clipboard", {
  configurable: true,
  value: {
    writeText: async (value) => { clipboard.written.push(value); },
    readText: async () => clipboard.text,
  },
});

function fakeApi({ startResult = { ok: true, pid: 4321 }, extra = {} } = {}) {
  const calls = { start: [], write: [], resize: [], stop: [] };
  let emit = () => {};
  return {
    calls,
    emit: (payload) => emit(payload),
    api: {
      start: async (request) => { calls.start.push(request); return startResult; },
      write: (id, data) => calls.write.push([id, data]),
      resize: (id, cols, rows) => calls.resize.push([id, cols, rows]),
      stop: (id) => calls.stop.push(id),
      ...extra,
      onData: (cb) => { emit = cb; return () => { emit = () => {}; }; },
    },
  };
}

async function mount({ preset = "shell", project = { path: "/work/repo" }, props = {}, ...options } = {}) {
  const terminal = fakeApi(options);
  globalThis.__bridge = { windowId: "w1", terminal: terminal.api };
  globalThis.__project = project;
  const view = await render(createElement(TerminalPage, { preset, ...props }));
  await view.act(async () => { await flush(); await flush(); });
  return { view, terminal, xterm: globalThis.__terminals.at(-1) };
}

function key(xterm, init) {
  return xterm.keyHandler({ type: "keydown", key: "c", metaKey: false, ctrlKey: false, shiftKey: false, altKey: false, ...init });
}
const button = (root, label) => root.querySelector(`button[aria-label="${label}"]`);
const statusText = (root) => root.querySelector("[role=status]").textContent;

beforeEach(() => {
  globalThis.__terminals = [];
  clipboard.written = [];
  clipboard.text = "";
  setPlatform("MacIntel");
});
afterEach(() => {
  delete globalThis.__bridge;
});

describe("starting", () => {
  test("without the desktop app the page explains that terminals need it", async () => {
    globalThis.__project = null;
    const view = await render(createElement(TerminalPage, { preset: "shell" }));
    assert.match(view.container.textContent, /Local terminals require the desktop app/);
    assert.equal(globalThis.__terminals.length, 0);
    await view.unmount();
  });

  test("the process starts in the current project with the terminal's size and records its pid", async () => {
    const { view, terminal } = await mount({ preset: "claude" });
    assert.deepEqual(terminal.calls.start, [{ id: "terminal:w1:claude", cwd: "/work/repo", preset: "claude", cols: 80, rows: 24 }]);
    assert.equal(statusText(view.container), "Running");
    assert.equal(view.container.querySelector("[aria-label='Claude Code terminal']").dataset.processId, "4321");
    await view.unmount();
  });

  test("a project in WSL starts in its distribution, once the machines are known", async () => {
    useMachines.getState().setSnapshot({ kinds: [], items: [
      { id: "ubuntu", name: "Ubuntu", enabled: true, connection: { kind: "wsl", label: "WSL distribution", where: "Ubuntu-24.04", known: true, distro: "Ubuntu-24.04" }, shell: { remote_files: true, instance_scope: "machine" } },
    ] });
    const { view, terminal } = await mount({ project: { path: "/home/me/app", is_default: false, machine_id: "ubuntu" } });
    assert.deepEqual(terminal.calls.start, [{ id: "terminal:w1:shell", cwd: "/home/me/app", wsl: "Ubuntu-24.04", preset: "shell", cols: 80, rows: 24 }]);
    assert.match(view.container.textContent, /Ubuntu-24\.04:\/home\/me\/app/);
    await view.unmount();
    const chosen = await mount({ project: { path: "/home/me/app", is_default: false, machine_id: "ubuntu" }, props: { tab: "a1", shell: "git-bash" } });
    const [start] = chosen.terminal.calls.start;
    assert.deepEqual([start.shell, start.wsl, start.cwd], ["git-bash", undefined, undefined], "a shell of this computer starts in its home folder");
    assert.match(chosen.view.container.textContent, /Home directory/);
    await chosen.view.unmount();
    const own = await mount({ project: { path: "/home/me/app", is_default: false, machine_id: "ubuntu" }, props: { tab: "a2", shell: "wsl:Ubuntu-24.04" } });
    assert.deepEqual([own.terminal.calls.start[0].wsl, own.terminal.calls.start[0].cwd], ["Ubuntu-24.04", "/home/me/app"],
      "the distribution's own shell starts in the project's folder");
    await own.view.unmount();
  });

  test("a project on an SSH host or another computer starts in the home directory here", async () => {
    useMachines.getState().setSnapshot({ kinds: [], items: [
      { id: "devbox", name: "Dev box", enabled: true, connection: { kind: "ssh", label: "SSH host", where: "me@devbox", known: true }, shell: { remote_files: true, instance_scope: "machine" } },
      { id: "studio", name: "Studio", enabled: true, connection: { kind: "openprogram", label: "OpenProgram", where: "studio", known: true } },
      { id: "box", name: "Box", enabled: true, connection: { kind: "docker", label: "Docker", where: "ubuntu", known: true }, shell: { remote_files: false, instance_scope: "conversation" } },
    ] });
    for (const [machine_id, cwd] of [["devbox", undefined], ["studio", undefined], ["gone", undefined], ["box", "/home/me/app"]]) {
      const { view, terminal } = await mount({ project: { path: "/home/me/app", is_default: false, machine_id } });
      assert.equal(terminal.calls.start[0].cwd, cwd, machine_id);
      await view.unmount();
    }
  });

  test("with no project the process starts in the home directory", async () => {
    const { view, terminal } = await mount({ project: null });
    assert.equal(terminal.calls.start[0].cwd, undefined);
    assert.match(view.container.textContent, /Home directory/);
    await view.unmount();
  });

  test("a start failure shows the error and stops taking input", async () => {
    const { view, xterm } = await mount({ startResult: { ok: false, error: "spawn_failed" } });
    assert.equal(statusText(view.container), "Error");
    assert.equal(xterm.options.disableStdin, true);
    assert.ok(xterm.written.includes("The terminal is not available (spawn_failed).\n"));
    await view.unmount();
  });

  test("every ANSI colour of the xterm theme comes from its --terminal-* token", async () => {
    const { view, xterm } = await mount();
    const names = [
      "black", "red", "green", "yellow", "blue", "magenta", "cyan", "white",
      "brightBlack", "brightRed", "brightGreen", "brightYellow", "brightBlue", "brightMagenta", "brightCyan", "brightWhite",
    ];
    for (const name of names) {
      const token = `--terminal-${name.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;
      assert.equal(xterm.options.theme[name], `var(${token})`, `${name} reads ${token}`);
    }
    assert.equal(xterm.options.theme.background, "var(--terminal-bg)");
    await view.unmount();
  });
});

describe("input and output", () => {
  test("typed data goes to the process and process output is written to the terminal", async () => {
    const { view, terminal, xterm } = await mount();
    xterm.dataHandler("ls\r");
    assert.deepEqual(terminal.calls.write, [["terminal:w1:shell", "ls\r"]]);
    await view.act(() => terminal.emit({ id: "terminal:w1:shell", data: "file.txt\r\n" }));
    await view.act(() => terminal.emit({ id: "terminal:other:shell", data: "not mine" }));
    assert.ok(xterm.written.includes("file.txt\r\n"));
    assert.equal(xterm.written.includes("not mine"), false);
    await view.unmount();
  });

  test("Ctrl+C sends an interrupt byte instead of copying", async () => {
    const { view, terminal, xterm } = await mount();
    assert.equal(key(xterm, { ctrlKey: true }), false);
    assert.deepEqual(terminal.calls.write, [["terminal:w1:shell", "\x03"]]);
    assert.equal(key(xterm, { key: "a", ctrlKey: true }), true, "other keys go to xterm");
    await view.unmount();
  });

  test("Cmd+C or Ctrl+Shift+C copies the selection; Cmd+V pastes the clipboard into the process", async () => {
    const { view, terminal, xterm } = await mount();
    xterm.selection = "hello";
    clipboard.text = "pasted";
    await view.act(async () => {
      assert.equal(key(xterm, { metaKey: true }), false);
      assert.equal(key(xterm, { ctrlKey: true, shiftKey: true }), false);
      assert.equal(key(xterm, { key: "v", metaKey: true }), false);
      await flush();
    });
    assert.deepEqual(clipboard.written, ["hello", "hello"]);
    assert.deepEqual(terminal.calls.write, [["terminal:w1:shell", "pasted"]]);
    await view.unmount();
  });

  test("Cmd+K and the Clear button wipe the screen and the scrollback", async () => {
    const { view, xterm } = await mount();
    assert.equal(key(xterm, { key: "k", metaKey: true }), false);
    assert.equal(xterm.cleared, 1);
    assert.equal(xterm.written.at(-1), "\x1b[2J\x1b[3J\x1b[H");
    await view.act(() => button(view.container, "Clear terminal").click());
    assert.equal(xterm.cleared, 2);
    assert.equal(xterm.written.at(-1), "\x1b[2J\x1b[3J\x1b[H");
    await view.unmount();
  });

  test("a resize of the host refits and tells the process the new size", async () => {
    const { view, terminal, xterm } = await mount();
    xterm.cols = 120;
    xterm.rows = 40;
    resizeObservers.trigger(view.container.querySelector("[aria-label='Terminal']"));
    assert.deepEqual(terminal.calls.resize, [["terminal:w1:shell", 120, 40]]);
    await view.unmount();
  });
});

describe("process lifetime", () => {
  test("when the process exits the terminal shows the code and stops taking input", async () => {
    const { view, terminal, xterm } = await mount();
    await view.act(() => terminal.emit({ id: "terminal:w1:shell", data: "", done: true, exitCode: 2 }));
    assert.equal(statusText(view.container), "Exited 2");
    assert.equal(xterm.options.disableStdin, true);
    assert.ok(xterm.written.includes("[process exited: 2]\n"));
    assert.equal(button(view.container, "Stop process").disabled, true);
    assert.equal(button(view.container, "Paste").disabled, true);
    await view.unmount();
  });

  test("Stop ends the process and the terminal stops taking input", async () => {
    const { view, terminal, xterm } = await mount();
    await view.act(() => button(view.container, "Stop process").click());
    assert.deepEqual(terminal.calls.stop, ["terminal:w1:shell"]);
    assert.equal(statusText(view.container), "Stopped");
    assert.equal(xterm.options.disableStdin, true);
    await view.unmount();
  });

  test("Restart stops the old process and starts a fresh terminal", async () => {
    const { view, terminal, xterm } = await mount();
    await view.act(async () => { button(view.container, "Restart process").click(); await flush(); await flush(); });
    assert.deepEqual(terminal.calls.stop, ["terminal:w1:shell"]);
    assert.equal(terminal.calls.start.length, 2);
    assert.equal(xterm.disposed, true);
    assert.equal(globalThis.__terminals.length, 2);
    assert.equal(statusText(view.container), "Running");
    await view.unmount();
  });

  test("unmounting the page disposes the view but leaves the process running", async () => {
    const { view, terminal, xterm } = await mount();
    await view.unmount();
    assert.equal(xterm.disposed, true);
    assert.deepEqual(terminal.calls.stop, []);
  });
});

describe("text from before a restart", () => {
  const history = async () => ({ ok: true, platform: "linux", runs: [{ text: "$ ls\r\n", cols: 100, rows: 30, ended_at: 1 }] });

  test("it is written before the new program starts, with a line that the old one has ended", async () => {
    const { view, terminal, xterm } = await mount({ extra: { history } });
    assert.equal(xterm.written[0], "$ ls\r\n");
    assert.match(xterm.written[1], /The program above has ended/);
    assert.equal(terminal.calls.start.length, 1);
    assert.equal(statusText(view.container), "Running");
    await view.unmount();
  });

  test("Clear and Restart drop it", async () => {
    const forgotten = [];
    const { view } = await mount({ extra: { history, forget: (id) => forgotten.push(id) } });
    await view.act(() => button(view.container, "Clear terminal").click());
    await view.act(async () => { button(view.container, "Restart process").click(); await flush(); await flush(); });
    assert.deepEqual(forgotten, ["terminal:w1:shell", "terminal:w1:shell"]);
    await view.unmount();
  });
});

describe("the shell of a tab", () => {
  test("a further tab starts its own shell and shows the one that runs", async () => {
    const { view, terminal } = await mount({
      props: { tab: "a1", shell: "git-bash" },
      startResult: { ok: true, pid: 5, shell: { id: "git-bash", label: "Git Bash" } },
      extra: { shells: async () => ({ ok: true, shells: [], default_shell: null }) },
    });
    assert.deepEqual(terminal.calls.start, [
      { id: "terminal:w1:shell:a1", cwd: "/work/repo", preset: "shell", shell: "git-bash", cols: 80, rows: 24 },
    ]);
    assert.match(view.container.textContent, /shell:Git Bash/);
    await view.unmount();
  });

  test("the header names the folder the shell started in, also one from before a restart", async () => {
    const extra = { shells: async () => ({ ok: true, shells: [], default_shell: null }) };
    const { view } = await mount({ extra, startResult: { ok: true, start_cwd: "/work/repo/src", shell: { id: "/bin/zsh", label: "zsh" } } });
    assert.match(view.container.textContent, /\/work\/repo\/src/);
    await view.unmount();
    const wsl = await mount({ extra, startResult: { ok: true, start_cwd: "/srv", shell: { id: "wsl:Debian", label: "WSL: Debian" } } });
    assert.match(wsl.view.container.textContent, /Debian:\/srv/);
    await wsl.view.unmount();
  });

  test("the Claude Code tab offers its shell where the App can keep the choice", async () => {
    const shells = async () => ({ ok: true, shells: [], default_shell: null });
    const { view } = await mount({ preset: "claude", extra: { shells, setClaudeShell: async () => ({ ok: true }) } });
    assert.match(view.container.textContent, /shell:Claude Code/);
    await view.unmount();
    const older = await mount({ preset: "claude", extra: { shells } });
    assert.doesNotMatch(older.view.container.textContent, /shell:/);
    await older.view.unmount();
  });
});

describe("context menu keys follow the platform", () => {
  const kbds = (root) => [...root.querySelectorAll("[role=menu] kbd")].map((kbd) => kbd.textContent);

  test("macOS shows ⌘C and ⌘V", async () => {
    const { view } = await mount();
    assert.deepEqual(kbds(view.container), ["⌘C", "⌘V"]);
    await view.unmount();
  });

  test("elsewhere copy and paste take Shift, since Ctrl+C interrupts", async () => {
    setPlatform("Linux x86_64");
    const { view } = await mount();
    assert.deepEqual(kbds(view.container), ["Ctrl+Shift+C", "Ctrl+Shift+V"]);
    await view.unmount();
  });
});
