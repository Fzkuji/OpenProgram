export interface ParsedSessionLink {
  sessionId: string;
  messageId?: string;
  explicitLink: boolean;
}

const VALID_ID = /^[A-Za-z0-9_.:@-]{1,256}$/;
const BARE_ID = /^[A-Za-z0-9_.:@-]{3,256}$/;

function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function validateId(value: string | null | undefined): string | undefined {
  if (!value) return undefined;
  const decoded = safeDecode(value).trim();
  return VALID_ID.test(decoded) ? decoded : undefined;
}

function extractMessageId(rawHash: string): string | undefined {
  const hash = rawHash.startsWith("#") ? rawHash.slice(1) : rawHash;
  if (!hash || /^token=/i.test(hash)) return undefined;
  return validateId(hash);
}

function unwrapCandidate(raw: string): string {
  let candidate = raw.trim();
  const mdMatch = /^\[[^\]]*\]\(([^)]+)\)$/.exec(candidate);
  if (mdMatch) candidate = mdMatch[1].trim();
  if (candidate.startsWith("<") && candidate.endsWith(">") && candidate.length > 2) {
    candidate = candidate.slice(1, -1).trim();
  }
  return candidate;
}

function parseUrlCandidate(candidate: string): ParsedSessionLink | null {
  if (/(?:^|[/?#\\])\.\.(?:[/?#\\]|$)/.test(candidate)) return null;
  let url: URL;
  try {
    url = new URL(candidate);
  } catch {
    return null;
  }

  const protocol = url.protocol.toLowerCase();
  if (protocol === "conversation:") {
    const rawId = (url.hostname || "") + url.pathname.replace(/^\/+/, "").replace(/\/+$/, "");
    const sessionId = validateId(rawId);
    return sessionId ? { sessionId, explicitLink: true } : null;
  }

  if (protocol === "openprogram:" || protocol === "openprogram-dev:") {
    const segments = [url.hostname, ...url.pathname.split("/")].filter(Boolean);
    if (segments.length === 2 && (segments[0] === "s" || segments[0] === "session")) {
      const sessionId = validateId(segments[1]);
      if (!sessionId) return null;
      const messageId = extractMessageId(url.hash);
      return { sessionId, ...(messageId ? { messageId } : {}), explicitLink: true };
    }
    const openSession = validateId(url.searchParams.get("open_session"));
    if (openSession) {
      return { sessionId: openSession, explicitLink: true };
    }
    return null;
  }

  if (protocol === "http:" || protocol === "https:") {
    const segments = url.pathname.split("/").filter(Boolean);
    if (segments.length === 2 && segments[0] === "s") {
      const sessionId = validateId(segments[1]);
      if (!sessionId) return null;
      const messageId = extractMessageId(url.hash);
      return { sessionId, ...(messageId ? { messageId } : {}), explicitLink: true };
    }
    const openSession = validateId(url.searchParams.get("open_session"));
    if (openSession) {
      return { sessionId: openSession, explicitLink: true };
    }
    return null;
  }

  return null;
}

/**
 * Parse a pasted OpenProgram session link, relative `/s/<id>` citation,
 * `openprogram://` deep link, `openprogram/<id>/<msg>` ref, or bare session ID.
 */
export function parseSessionLink(raw: string): ParsedSessionLink | null {
  const candidate = unwrapCandidate(raw);
  if (!candidate) return null;

  if (/^(?:https?|openprogram(?:-dev)?|conversation):\/\//i.test(candidate)) {
    return parseUrlCandidate(candidate);
  }

  const hashIdx = candidate.indexOf("#");
  const rawHash = hashIdx >= 0 ? candidate.slice(hashIdx) : "";
  const beforeHash = hashIdx >= 0 ? candidate.slice(0, hashIdx) : candidate;
  const queryIdx = beforeHash.indexOf("?");
  const pathPart = queryIdx >= 0 ? beforeHash.slice(0, queryIdx) : beforeHash;
  const queryPart = queryIdx >= 0 ? beforeHash.slice(queryIdx + 1) : "";

  const normalizedPath = pathPart.replace(/^\/+/, "").replace(/\/+$/, "");
  const segments = normalizedPath.split("/").filter(Boolean);

  if (segments.length === 2 && segments[0] === "s") {
    const sessionId = validateId(segments[1]);
    if (!sessionId) return null;
    const messageId = extractMessageId(rawHash);
    return { sessionId, ...(messageId ? { messageId } : {}), explicitLink: true };
  }

  if (segments.length === 3 && segments[0] === "openprogram") {
    const sessionId = validateId(segments[1]);
    const messageId = validateId(segments[2]);
    if (!sessionId || !messageId) return null;
    return { sessionId, messageId, explicitLink: true };
  }

  if (queryPart) {
    const params = new URLSearchParams(queryPart);
    const openSession = validateId(params.get("open_session"));
    if (openSession) {
      return { sessionId: openSession, explicitLink: true };
    }
  }

  if (!/\s/.test(candidate) && !candidate.includes("/") && !candidate.includes("://") && BARE_ID.test(candidate)) {
    return { sessionId: candidate, explicitLink: false };
  }

  return null;
}
