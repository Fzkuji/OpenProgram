"use strict";

const OPEN_SESSION_FLAG = "--open-session=";
const OPEN_SESSION_ID = /^[A-Za-z0-9_-]{1,256}$/;
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"]);

function safeDecode(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function validateSessionId(value) {
  if (typeof value !== "string" || !value) return null;
  const decoded = safeDecode(value).trim();
  return OPEN_SESSION_ID.test(decoded) ? decoded : null;
}

function protocolSchemeForInstance(instance) {
  return instance && instance.development ? "openprogram-dev" : "openprogram";
}

function parseSessionFromUrl(rawUrl) {
  if (typeof rawUrl !== "string") return null;
  const trimmed = rawUrl.trim();
  if (!trimmed || /(?:^|[/?#\\])\.\.(?:[/?#\\]|$)/.test(trimmed)) return null;
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }

  const protocol = parsed.protocol.toLowerCase();
  if (protocol === "openprogram:" || protocol === "openprogram-dev:") {
    const segments = [parsed.hostname, ...parsed.pathname.split("/")].filter(Boolean);
    if (segments.length === 2 && (segments[0] === "s" || segments[0] === "session")) {
      return validateSessionId(segments[1]);
    }
    return validateSessionId(parsed.searchParams.get("open_session"));
  }

  if (protocol === "http:" || protocol === "https:") {
    if (!LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) return null;
    const segments = parsed.pathname.split("/").filter(Boolean);
    if (segments.length === 2 && segments[0] === "s") {
      return validateSessionId(segments[1]);
    }
    return validateSessionId(parsed.searchParams.get("open_session"));
  }

  return null;
}

function parseOpenSessionArg(argv) {
  if (!Array.isArray(argv)) return null;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (typeof arg !== "string") continue;
    let candidate = null;
    if (arg.startsWith(OPEN_SESSION_FLAG)) {
      candidate = arg.slice(OPEN_SESSION_FLAG.length);
    } else if (arg === "--open-session" && typeof argv[i + 1] === "string") {
      candidate = argv[i + 1];
    }
    const direct = validateSessionId(candidate);
    if (direct) return direct;
    const fromUrl = parseSessionFromUrl(arg);
    if (fromUrl) return fromUrl;
  }
  return null;
}

/** The longest address taken from another program; the page has its own limit for the message in it,
 *  which is at most twelve characters here for one of the message. */
const MAX_LINK = 200_000;

/** `openprogram://new?…` as given, or null: the page reads what it asks for (apps/web/lib/chat/chat-link/new-chat-link.ts). */
function newChatLink(value) {
  if (typeof value !== "string" || value.length > MAX_LINK) return null;
  try {
    const parsed = new URL(value.trim());
    const scheme = parsed.protocol.toLowerCase();
    if (scheme !== "openprogram:" && scheme !== "openprogram-dev:") return null;
    const named = [parsed.hostname, ...parsed.pathname.split("/")].filter(Boolean);
    return named.length === 1 && named[0].toLowerCase() === "new" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

/**
 * Holds the links that prepare a new conversation until `start()`, when a page can receive them.
 * The system gives one in the arguments of the App, of a second instance, or in macOS's `open-url` event.
 * `deliver(link)` hands one to an App window.
 */
function createChatLinks({ argv = [], deliver }) {
  const waiting = [];
  let started = false;
  async function flush() {
    while (waiting.length) await deliver(waiting.shift());
  }
  function open(value) {
    const link = newChatLink(value);
    if (!link) return false;
    waiting.push(link);
    if (started) void flush().catch(() => { /* no window could be opened */ });
    return true;
  }
  const add = (list) => open((Array.isArray(list) ? list : []).find((value) => newChatLink(value)));
  add(argv);
  return {
    add,
    open,
    start() {
      started = true;
      return flush();
    },
  };
}

function registerProtocolClient(app, { scheme, isPackaged } = {}) {
  if (!isPackaged || !app || typeof app.setAsDefaultProtocolClient !== "function" || !scheme) {
    return false;
  }
  try {
    return Boolean(app.setAsDefaultProtocolClient(scheme));
  } catch {
    return false;
  }
}

module.exports = {
  OPEN_SESSION_FLAG,
  OPEN_SESSION_ID,
  protocolSchemeForInstance,
  parseSessionFromUrl,
  parseOpenSessionArg,
  newChatLink,
  createChatLinks,
  registerProtocolClient,
};
