"use client";

/**
 * An MCP tool's interactive view inside its call's card
 * (lib/chat/mcp-apps/bridge.ts). The iframe is the server's sandbox proxy
 * page; messages are taken only from that iframe's own window, and the view
 * may reach only the tools and resources of the server that sent it.
 *
 * The card shows the view while the call runs; the result goes to it when the
 * block gets one, or `tool-cancelled` when the call ends without one.
 */
import { useEffect, useRef, useState } from "react";

import { jsonFetch } from "@/lib/net/fetch-client";
import { useTranslation } from "@/lib/i18n";
import { queueFor, sendFromTranscript } from "@/lib/chat/send/send-queue";
import { useWaitingMessages, waitingIn } from "@/lib/chat/send/waiting-messages";
import {
  FALLBACK_HEIGHT,
  createBridge,
  frameSrc,
  toolArguments,
  type Bridge,
  type McpAppPayload,
} from "@/lib/chat/mcp-apps/bridge";
import { hostContext, styleVariables, themeScheme } from "@/lib/chat/mcp-apps/host-context";

function post<T>(path: string, body: Record<string, unknown>): Promise<T> {
  return jsonFetch<T>(path, { method: "POST", body: JSON.stringify(body) });
}

async function callServerTool(sessionId: string, server: string, tool: string, args: Record<string, unknown>) {
  const reply = await post<{ result: Record<string, unknown> }>("/api/mcp/apps/call",
    { session_id: sessionId, server, tool, arguments: args });
  return reply.result;
}

async function readServerResource(sessionId: string, server: string, uri: string) {
  const reply = await post<{ result?: Record<string, unknown>; error?: string }>("/api/mcp/apps/resource",
    { session_id: sessionId, server, uri });
  if (!reply.result) throw new Error(reply.error || "the resource was not read");
  return reply.result;
}

export function McpAppView({ app, input, sessionId, viewId, ended }: {
  app: McpAppPayload;
  /** The call's arguments as the block stores them (a JSON string). */
  input?: string;
  sessionId?: string;
  /** The call's id: one view's model context replaces only its own. */
  viewId?: string;
  /** The call has ended (the block has its result). */
  ended: boolean;
}) {
  const { text } = useTranslation();
  const ref = useRef<HTMLIFrameElement>(null);
  const bridgeRef = useRef<Bridge | null>(null);
  const [height, setHeight] = useState(FALLBACK_HEIGHT);
  // A transcript update rebuilds the block object; the view is the same
  // while what it was given is, and starts over (a new iframe) when not.
  const identity = `${app.server}\u0000${app.resource_uri}\u0000${input ?? ""}\u0000${app.html}`;

  useEffect(() => {
    const iframe = ref.current;
    if (!iframe) return;
    setHeight(FALLBACK_HEIGHT);
    let lastMessage: { rowId: string; requestId?: string } | null = null;
    const conversation = () => {
      if (!sessionId) throw new Error("no conversation");
      return sessionId;
    };
    const bridge = createBridge(app, toolArguments(input), {
      post: (message) => iframe.contentWindow?.postMessage(message, "*"),
      callTool: async (name, args) => callServerTool(conversation(), app.server, name, args),
      readResource: async (uri) => readServerResource(conversation(), app.server, uri),
      sendMessage: (message) => {
        if (!sessionId) return false;
        const rowId = sendFromTranscript(sessionId, message);
        lastMessage = rowId ? { rowId, requestId: queueFor(sessionId).find((row) => row.id === rowId)?.request.requestId } : null;
        return rowId !== null;
      },
      messageWaiting: () => !!sessionId && !!lastMessage && (queueFor(sessionId).some((row) => row.id === lastMessage?.rowId)
        || waitingIn(sessionId)(useWaitingMessages.getState()).some(({ id }) => id === lastMessage?.requestId)),
      updateContext: async (content, structuredContent) => {
        await post("/api/mcp/apps/context", {
          session_id: conversation(), server: app.server, tool: app.tool,
          view_id: viewId, content, structuredContent,
        });
      },
      openLink: (url) => window.open(url, "_blank", "noopener,noreferrer"),
      setHeight,
      hostContext: () => hostContext(iframe.clientWidth),
    });
    bridgeRef.current = bridge;
    const onMessage = (event: MessageEvent) => {
      // The proxy's window is the only one the view speaks through; a frame
      // the view opens or `top.postMessage` from inside it is ignored.
      if (event.source !== iframe.contentWindow) return;
      bridge.receive(event.data);
    };
    window.addEventListener("message", onMessage);
    const themeChanged = () => bridge.contextChanged({ theme: themeScheme(), styles: { variables: styleVariables() } });
    const theme = new MutationObserver(themeChanged);
    theme.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme", "data-theme-mode", "data-custom-css", "class", "style"],
    });
    let width = iframe.clientWidth;
    const resized = new ResizeObserver(() => {
      if (iframe.clientWidth === width) return;
      width = iframe.clientWidth;
      bridge.contextChanged({ containerDimensions: hostContext(width).containerDimensions });
    });
    resized.observe(iframe);
    return () => {
      bridgeRef.current = null;
      window.removeEventListener("message", onMessage);
      theme.disconnect();
      resized.disconnect();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `identity` covers app and input
  }, [identity, sessionId, viewId]);

  const result = app.tool_result;
  useEffect(() => {
    const bridge = bridgeRef.current;
    if (!bridge) return;
    if (result) bridge.toolResult(result);
    else if (ended) bridge.toolCancelled("the call ended without a result");
  }, [identity, result, ended]);

  return (
    <iframe
      key={identity}
      ref={ref}
      className={"tl-mcp-app" + (app.prefers_border === false ? " is-borderless" : "")}
      src={frameSrc(app.csp)}
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      title={text(`${app.tool} view`, `${app.tool} 界面`)}
      style={{ height }}
    />
  );
}
