/**
 * The host side of an MCP App view (the open MCP Apps extension,
 * `io.modelcontextprotocol/ui`).
 *
 * A tool call whose block carries `mcp_app` (extensions/mcp/apps.py) is
 * drawn with an iframe of the server's `/mcp-app-frame` page, the spec's
 * sandbox proxy: sandboxed without `allow-same-origin`, under a policy built
 * from the resource's declared CSP. The view inside talks JSON-RPC 2.0 over
 * postMessage; this module answers it, with no DOM of its own so the rules
 * can be tested:
 *
 * - `ui/notifications/sandbox-proxy-ready` → the view's HTML is sent once
 *   (`ui/notifications/sandbox-resource-ready`);
 * - `ui/initialize` → host info, capabilities and context (theme, styles,
 *   size limits, the tool); after `ui/notifications/initialized` the call's
 *   input follows (`ui/notifications/tool-input`), and its result when it
 *   lands (`tool-result`), or `tool-cancelled` when the call ends without one;
 * - `tools/call` → a tool of the view's own server only, run by the Server
 *   through the conversation's permission rules (`/api/mcp/apps/call`);
 * - `resources/read` → a resource of the view's own server only;
 * - `ui/message` → the text, sent as the person's next message in the
 *   conversation (queued while a turn runs); one waiting at a time;
 * - `ui/update-model-context` → kept for the conversation's next turn;
 * - `ui/open-link` → an http(s) link in a new tab;
 * - `ui/notifications/size-changed` → the card's height, within bounds.
 *
 * Anything else is refused (`-32601`) or, for a notification, ignored. The
 * caller passes only messages whose source is the view's own iframe.
 */

/** The MCP Apps revision this host speaks. */
export const PROTOCOL_VERSION = "2026-01-26";
/** Height before the view reports its own (Antigravity: 150 px). */
export const FALLBACK_HEIGHT = 150;
/** Tallest a view grows in the card; a taller one scrolls inside. */
export const MAX_HEIGHT = 800;
/** Calls one view may have running at once. */
export const MAX_CONCURRENT_CALLS = 4;
export const FRAME_PATH = "/mcp-app-frame";

const METHOD_NOT_FOUND = -32601;
const INVALID_PARAMS = -32602;
const INTERNAL_ERROR = -32603;
const NOT_INITIALIZED = -32002;
// An MCP tool name: letters, digits, `_`, `-`, `.`, `/` (2025-11 spec), 1–128.
const TOOL_NAME = /^[A-Za-z0-9_.\-/]{1,128}$/;
/** The longest message a view sends into the conversation. */
export const MAX_MESSAGE_CHARS = 32 * 1024;

export interface McpAppCsp {
  connect_domains?: string[];
  resource_domains?: string[];
  frame_domains?: string[];
  base_uri_domains?: string[];
}

/** The block's `mcp_app`: what the Server read for the call's view. */
export interface McpAppPayload {
  server: string;
  tool: string;
  resource_uri: string;
  html: string;
  csp?: McpAppCsp;
  prefers_border?: boolean;
  /** The call's MCP `CallToolResult`, as the server returned it. */
  tool_result?: Record<string, unknown>;
}

export type JsonRpcId = string | number;
export interface JsonRpcMessage {
  jsonrpc: "2.0";
  id?: JsonRpcId;
  method?: string;
  params?: Record<string, unknown>;
  result?: unknown;
  error?: unknown;
}

/** The iframe URL for a view: the proxy page, with the declared policy. */
export function frameSrc(csp?: McpAppCsp): string {
  const lists: McpAppCsp = {};
  for (const key of ["connect_domains", "resource_domains", "frame_domains", "base_uri_domains"] as const) {
    const values = csp?.[key];
    if (Array.isArray(values) && values.length) lists[key] = values.filter((v) => typeof v === "string");
  }
  return Object.keys(lists).length
    ? `${FRAME_PATH}?csp=${encodeURIComponent(JSON.stringify(lists))}`
    : FRAME_PATH;
}

/** `data` as a JSON-RPC 2.0 message, or null for anything else. */
export function parseMessage(data: unknown): JsonRpcMessage | null {
  if (!data || typeof data !== "object" || Array.isArray(data)) return null;
  const m = data as Record<string, unknown>;
  if (m.jsonrpc !== "2.0") return null;
  if ("id" in m && !(typeof m.id === "string" || (typeof m.id === "number" && Number.isFinite(m.id)))) return null;
  if ("method" in m && (typeof m.method !== "string" || !m.method || m.method.length > 128)) return null;
  if ("params" in m && m.params !== undefined
      && (!m.params || typeof m.params !== "object" || Array.isArray(m.params))) return null;
  if (!("method" in m) && !("id" in m)) return null;
  return m as unknown as JsonRpcMessage;
}

/** A reported height as the card's, or null when it is not a number. */
export function clampHeight(value: unknown): number | null {
  const n = typeof value === "number" ? value : Number.NaN;
  if (!Number.isFinite(n)) return null;
  return Math.max(0, Math.min(MAX_HEIGHT, Math.ceil(n)));
}

/** The call's arguments from the block's input (a JSON object string). */
export function toolArguments(input: string | undefined): Record<string, unknown> {
  if (!input) return {};
  try {
    const value: unknown = JSON.parse(input);
    return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
  } catch {
    return {};
  }
}

/** An http(s) URL to open, or null. */
export function openableLink(value: unknown): string | null {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

/** The text of a `ui/message` (its text blocks), or null when it has none. */
export function messageText(params: Record<string, unknown> | undefined): string | null {
  if (params?.role !== undefined && params.role !== "user") return null;
  const content = params?.content;
  const blocks: unknown[] = Array.isArray(content) ? content : content && typeof content === "object" ? [content] : [];
  const text = blocks
    .filter((b): b is { type: "text"; text: string } =>
      !!b && typeof b === "object" && (b as Record<string, unknown>).type === "text"
      && typeof (b as Record<string, unknown>).text === "string")
    .map((b) => b.text)
    .join("\n\n")
    .trim();
  return text ? text.slice(0, MAX_MESSAGE_CHARS) : null;
}

export interface BridgeHost {
  /** Send a message to the view (through the proxy). */
  post(message: JsonRpcMessage): void;
  /** Run a tool of the view's own server; resolves with its CallToolResult. */
  callTool(name: string, args: Record<string, unknown>): Promise<Record<string, unknown>>;
  /** Read a resource of the view's own server; resolves with its ReadResourceResult. */
  readResource(uri: string): Promise<Record<string, unknown>>;
  /** Send `text` as the person's next message; false when it was not queued. */
  sendMessage(text: string): boolean;
  /** Whether the last message this view sent still waits to be sent. */
  messageWaiting(): boolean;
  /** Keep what the view says it shows for the next turn. */
  updateContext(content: unknown[], structuredContent: Record<string, unknown> | null): Promise<void>;
  openLink(url: string): void;
  setHeight(height: number): void;
  /** `hostContext` for `ui/initialize`. */
  hostContext(): Record<string, unknown>;
}

export interface Bridge {
  /** One message from the view's iframe. */
  receive(data: unknown): void;
  /** Tell an initialized view what changed (theme, width). */
  contextChanged(context: Record<string, unknown>): void;
  /** The call's result landed; sent once, now or after initialization. */
  toolResult(result: Record<string, unknown>): void;
  /** The call ended without a result (failed or stopped); sent once. */
  toolCancelled(reason: string): void;
  readonly initialized: boolean;
}

export function createBridge(app: McpAppPayload, input: Record<string, unknown>, host: BridgeHost): Bridge {
  let resourceSent = false;
  let initializeAnswered = false;
  let initialized = false;
  let running = 0;
  // What the call ended with: sent once the view is initialized.
  let ending: { method: string; params: Record<string, unknown> } | null = null;
  let endingSent = false;

  const reply = (id: JsonRpcId, result: unknown) => host.post({ jsonrpc: "2.0", id, result } as JsonRpcMessage);
  const fail = (id: JsonRpcId, code: number, message: string) =>
    host.post({ jsonrpc: "2.0", id, error: { code, message } } as JsonRpcMessage);
  const notify = (method: string, params: Record<string, unknown>) => host.post({ jsonrpc: "2.0", method, params });

  function initialize(id: JsonRpcId, params: Record<string, unknown> | undefined) {
    initializeAnswered = true;
    const asked = typeof params?.protocolVersion === "string" ? params.protocolVersion : PROTOCOL_VERSION;
    reply(id, {
      protocolVersion: asked === PROTOCOL_VERSION ? asked : PROTOCOL_VERSION,
      hostInfo: { name: "OpenProgram", version: "1" },
      hostCapabilities: {
        openLinks: {}, serverTools: {}, serverResources: {}, logging: {},
        message: { text: {} }, updateModelContext: { text: {}, structuredContent: {} },
      },
      hostContext: {
        ...host.hostContext(),
        toolInfo: { tool: { name: app.tool } },
      },
    });
  }

  async function callTool(id: JsonRpcId, params: Record<string, unknown> | undefined) {
    const name = params?.name;
    const args = params?.arguments;
    if (typeof name !== "string" || !TOOL_NAME.test(name)
        || (args !== undefined && (!args || typeof args !== "object" || Array.isArray(args)))) {
      fail(id, INVALID_PARAMS, "tools/call needs a tool name and an arguments object");
      return;
    }
    if (running >= MAX_CONCURRENT_CALLS) {
      fail(id, INTERNAL_ERROR, "too many calls at once");
      return;
    }
    running += 1;
    try {
      reply(id, await host.callTool(name, (args as Record<string, unknown> | undefined) ?? {}));
    } catch (error) {
      fail(id, INTERNAL_ERROR, error instanceof Error ? error.message : "the call failed");
    } finally {
      running -= 1;
    }
  }

  async function readResource(id: JsonRpcId, params: Record<string, unknown> | undefined) {
    const uri = params?.uri;
    if (typeof uri !== "string" || !uri || uri.length > 2048) {
      fail(id, INVALID_PARAMS, "resources/read needs a uri");
      return;
    }
    try {
      reply(id, await host.readResource(uri));
    } catch (error) {
      fail(id, INTERNAL_ERROR, error instanceof Error ? error.message : "the read failed");
    }
  }

  function sendMessage(id: JsonRpcId, params: Record<string, unknown> | undefined) {
    const text = messageText(params);
    if (!text) {
      fail(id, INVALID_PARAMS, "ui/message needs a user message with text");
      return;
    }
    if (host.messageWaiting()) {
      reply(id, { isError: true });
      return;
    }
    reply(id, host.sendMessage(text) ? {} : { isError: true });
  }

  async function updateContext(id: JsonRpcId, params: Record<string, unknown> | undefined) {
    const content = params?.content;
    const structured = params?.structuredContent;
    if ((content !== undefined && !Array.isArray(content))
        || (structured !== undefined && (!structured || typeof structured !== "object" || Array.isArray(structured)))) {
      fail(id, INVALID_PARAMS, "ui/update-model-context takes a content array and a structuredContent object");
      return;
    }
    try {
      await host.updateContext(
        (content as unknown[] | undefined) ?? [],
        (structured as Record<string, unknown> | undefined) ?? null,
      );
      reply(id, {});
    } catch (error) {
      fail(id, INTERNAL_ERROR, error instanceof Error ? error.message : "the context was not kept");
    }
  }

  function sendEnding() {
    if (!initialized || !ending || endingSent) return;
    endingSent = true;
    notify(ending.method, ending.params);
  }

  function request(message: JsonRpcMessage) {
    const id = message.id as JsonRpcId;
    const params = message.params;
    switch (message.method) {
      case "ui/initialize":
        initialize(id, params);
        return;
      case "ping":
        reply(id, {});
        return;
    }
    if (!initializeAnswered) {
      fail(id, NOT_INITIALIZED, "ui/initialize first");
      return;
    }
    switch (message.method) {
      case "tools/call":
        void callTool(id, params);
        return;
      case "resources/read":
        void readResource(id, params);
        return;
      case "ui/message":
        sendMessage(id, params);
        return;
      case "ui/update-model-context":
        void updateContext(id, params);
        return;
      case "ui/open-link": {
        const url = openableLink(params?.url);
        if (!url) {
          fail(id, INVALID_PARAMS, "only http(s) links open");
          return;
        }
        host.openLink(url);
        reply(id, {});
        return;
      }
      case "ui/request-display-mode":
        // The card is the one surface: the view stays inline (ZCode's
        // fullscreen is a side pane of its own; there is none here).
        reply(id, { mode: "inline" });
        return;
      default:
        fail(id, METHOD_NOT_FOUND, `${message.method} is not supported`);
    }
  }

  function notification(message: JsonRpcMessage) {
    switch (message.method) {
      case "ui/notifications/sandbox-proxy-ready":
        if (resourceSent) return;
        resourceSent = true;
        notify("ui/notifications/sandbox-resource-ready", { html: app.html });
        return;
      case "ui/notifications/initialized":
        if (!initializeAnswered || initialized) return;
        initialized = true;
        notify("ui/notifications/tool-input", { arguments: input });
        if (app.tool_result && !ending) ending = { method: "ui/notifications/tool-result", params: app.tool_result };
        sendEnding();
        return;
      case "ui/notifications/size-changed": {
        const height = clampHeight(message.params?.height);
        if (height !== null) host.setHeight(height);
        return;
      }
    }
  }

  return {
    receive(data) {
      const message = parseMessage(data);
      if (!message || !message.method) return; // the host sends no requests, so expects no responses
      if (message.id !== undefined) request(message);
      else notification(message);
    },
    contextChanged(context) {
      if (initialized) notify("ui/notifications/host-context-changed", context);
    },
    toolResult(result) {
      if (!ending) ending = { method: "ui/notifications/tool-result", params: result };
      sendEnding();
    },
    toolCancelled(reason) {
      if (!ending) ending = { method: "ui/notifications/tool-cancelled", params: { reason } };
      sendEnding();
    },
    get initialized() {
      return initialized;
    },
  };
}
