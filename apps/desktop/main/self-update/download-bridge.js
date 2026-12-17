"use strict";

/**
 * Authenticated loopback HTTP bridge for Desktop updates.
 *
 * The version updater (Python) reads channel metadata and byte ranges through
 * this bridge, which issues upstream requests over Chromium's network stack
 * (electron.net via desktopUpdateFetch) so downloads use the same DNS, TLS,
 * connection reuse, and OS proxy resolution as the App itself.
 */

const crypto = require("node:crypto");
const http = require("node:http");
const { ALLOWED_HOSTS, desktopUpdateFetch, validateUpdateUrl } = require("./update-service");

const UPDATES_URL = "https://github.com/Fzkuji/OpenProgram/releases/download/updates";
const FILE_NAME_RE = /^(?:channel\.json|latest\.json|pack-[0-9a-f]{12}\.pack)$/;
const RANGE_RE = /^bytes=(\d+)-(\d+)$/;
const BRIDGE_HOSTS = new Set([...ALLOWED_HOSTS, "objects.githubusercontent.com"]);
const REQUEST_TIMEOUT_MS = 30_000;
const IDLE_TIMEOUT_MS = 60_000;
const MAX_REDIRECTS = 5;
const MAX_PACK_URL_CACHE = 64;

function isLoopbackHost(hostname) {
  return hostname === "127.0.0.1" || hostname === "localhost" || hostname === "::1" || hostname === "[::1]";
}

function validateBridgeUrl(value, allowedHosts, allowLocal) {
  const parsed = new URL(value);
  if (allowLocal && parsed.protocol === "http:" && isLoopbackHost(parsed.hostname)) {
    return parsed;
  }
  return validateUpdateUrl(value, allowedHosts);
}

function tokensEqual(left, right) {
  const a = Buffer.from(String(left || ""), "utf8");
  const b = Buffer.from(String(right || ""), "utf8");
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

async function fetchWithHeaderTimeout(fetchImpl, url, { headers, signal }) {
  const controller = new AbortController();
  if (signal?.aborted) {
    controller.abort();
    throw new DOMException("The operation was aborted.", "AbortError");
  }
  const onParentAbort = () => controller.abort();
  signal?.addEventListener("abort", onParentAbort, { once: true });
  let timer;
  let onControllerAbort;
  try {
    const fetchPromise = Promise.resolve(fetchImpl(url, {
      method: "GET",
      redirect: "manual",
      cache: "no-store",
      signal: controller.signal,
      headers: {
        "User-Agent": "OpenProgram-Desktop-Updater",
        "Accept-Encoding": "identity",
        ...headers,
      },
    }));
    fetchPromise.catch(() => {});
    const response = await Promise.race([
      fetchPromise,
      new Promise((_resolve, reject) => {
        onControllerAbort = () => reject(new DOMException("The operation was aborted.", "AbortError"));
        controller.signal.addEventListener("abort", onControllerAbort, { once: true });
        timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
        timer.unref?.();
      }),
    ]);
    return { response, abort: () => controller.abort() };
  } catch (error) {
    controller.abort();
    throw error;
  } finally {
    clearTimeout(timer);
    if (onControllerAbort) controller.signal.removeEventListener("abort", onControllerAbort);
    signal?.removeEventListener("abort", onParentAbort);
  }
}

async function fetchFollowingRedirects(fetchImpl, initialUrl, { hosts, allowLocal, headers, signal }) {
  let current = validateBridgeUrl(initialUrl, hosts, allowLocal);
  for (let redirects = 0; redirects <= MAX_REDIRECTS; redirects += 1) {
    const { response, abort } = await fetchWithHeaderTimeout(fetchImpl, current.toString(), { headers, signal });
    if ([301, 302, 303, 307, 308].includes(response.status)) {
      await response.body?.cancel?.().catch(() => {});
      abort();
      if (redirects === MAX_REDIRECTS) throw new Error("update redirect limit exceeded");
      const location = response.headers.get("location");
      if (!location) throw new Error("update redirect is missing a location");
      current = validateBridgeUrl(new URL(location, current).toString(), hosts, allowLocal);
      continue;
    }
    return { response, finalUrl: current.toString(), abort };
  }
  throw new Error("update redirect limit exceeded");
}

function hasDecodedContentEncoding(upstream) {
  const encoding = upstream.get("content-encoding");
  return Boolean(encoding && encoding.trim().toLowerCase() !== "identity");
}

function forwardHeaders(upstream) {
  const headers = {};
  const decoded = hasDecodedContentEncoding(upstream);
  for (const name of ["content-type", "content-length", "content-range", "accept-ranges"]) {
    if (decoded && name === "content-length") continue;
    const value = upstream.get(name);
    if (value) headers[name] = value;
  }
  return headers;
}

function expectedResponseBytes(status, headers, method) {
  if (method === "HEAD" || [204, 205, 304].includes(status)) return 0;
  if (hasDecodedContentEncoding(headers)) return null;
  const contentLength = headers.get("content-length");
  if (contentLength && /^\d+$/.test(contentLength.trim())) {
    return Number(contentLength.trim());
  }
  const contentRange = headers.get("content-range");
  const match = contentRange && /^bytes (\d+)-(\d+)\/(?:\d+|\*)$/.exec(contentRange.trim());
  if (match) {
    const start = Number(match[1]);
    const end = Number(match[2]);
    if (end >= start) return end - start + 1;
  }
  return null;
}

async function nextReaderChunk(reader, idleTimeoutMs) {
  let timer;
  return Promise.race([
    reader.read(),
    new Promise((_resolve, reject) => {
      timer = setTimeout(() => reject(new Error("upstream download stalled")), idleTimeoutMs);
    }),
  ]).finally(() => clearTimeout(timer));
}

async function streamUpstreamResponse(response, abortUpstream, req, res, idleTimeoutMs) {
  res.writeHead(response.status, forwardHeaders(response.headers));
  if (!response.body) {
    res.end();
    return;
  }
  const expectedBytes = expectedResponseBytes(response.status, response.headers, req.method);
  const reader = response.body.getReader();
  let finished = false;
  let bytesSent = 0;
  const onClose = () => {
    if (finished) return;
    abortUpstream();
    reader.cancel().catch(() => {});
  };
  req.once("aborted", onClose);
  res.once("close", onClose);
  try {
    for (;;) {
      const { done, value } = await nextReaderChunk(reader, idleTimeoutMs);
      if (done) {
        if (expectedBytes !== null && bytesSent !== expectedBytes) {
          throw new Error("upstream response truncated");
        }
        finished = true;
        break;
      }
      const chunk = Buffer.from(value);
      if (chunk.length === 0) continue;
      bytesSent += chunk.length;
      if (!res.write(chunk) && !res.destroyed) {
        await new Promise((resolve) => {
          const doneDrain = () => {
            res.off("drain", doneDrain);
            res.off("close", doneDrain);
            resolve();
          };
          res.on("drain", doneDrain);
          res.on("close", doneDrain);
        });
      }
      if (res.destroyed) break;
    }
    if (!res.destroyed && !res.writableEnded) res.end();
  } catch (error) {
    abortUpstream();
    await reader.cancel().catch(() => {});
    if (!res.destroyed) res.destroy(error);
  } finally {
    req.off("aborted", onClose);
    res.off("close", onClose);
    try { reader.releaseLock(); } catch {}
  }
}

/**
 * Start a loopback HTTP bridge backed by `fetchImpl` (desktopUpdateFetch / Chromium net).
 * Returns `{ url, token, close }`.
 */
async function startUpdateDownloadBridge({
  fetchImpl = desktopUpdateFetch,
  baseUrl = UPDATES_URL,
  allowedHosts = BRIDGE_HOSTS,
  allowLocal = false,
  idleTimeoutMs = IDLE_TIMEOUT_MS,
} = {}) {
  const token = crypto.randomBytes(32).toString("hex");
  const normalizedBase = baseUrl.replace(/\/+$/, "");
  const resolvedPackUrls = new Map();
  let closed = false;

  function rememberPackUrl(name, resolvedUrl) {
    if (resolvedPackUrls.has(name)) resolvedPackUrls.delete(name);
    else if (resolvedPackUrls.size >= MAX_PACK_URL_CACHE) {
      resolvedPackUrls.delete(resolvedPackUrls.keys().next().value);
    }
    resolvedPackUrls.set(name, resolvedUrl);
  }

  async function resolveRequest(name, rangeHeader, signal) {
    if (!name.endsWith(".pack")) {
      return fetchFollowingRedirects(fetchImpl, `${normalizedBase}/${name}`, {
        hosts: allowedHosts,
        allowLocal,
        headers: { Accept: "application/json" },
        signal,
      });
    }
    const headers = rangeHeader ? { Range: rangeHeader } : {};
    const cached = resolvedPackUrls.get(name);
    if (cached) {
      try {
        const attempt = await fetchFollowingRedirects(fetchImpl, cached, {
          hosts: allowedHosts,
          allowLocal,
          headers,
          signal,
        });
        if (![403, 404, 410].includes(attempt.response.status)) {
          return attempt;
        }
        await attempt.response.body?.cancel?.().catch(() => {});
        attempt.abort();
      } catch (error) {
        if (signal.aborted) throw error;
      }
      resolvedPackUrls.delete(name);
    }
    const fresh = await fetchFollowingRedirects(fetchImpl, `${normalizedBase}/${name}`, {
      hosts: allowedHosts,
      allowLocal,
      headers,
      signal,
    });
    if (fresh.response.ok || fresh.response.status === 206) {
      rememberPackUrl(name, fresh.finalUrl);
    }
    return fresh;
  }

  const server = http.createServer(async (req, res) => {
    if (req.method !== "GET") {
      res.writeHead(405, { "content-type": "text/plain; charset=utf-8" });
      res.end("method not allowed");
      return;
    }
    const auth = String(req.headers.authorization || "");
    if (!auth.startsWith("Bearer ") || !tokensEqual(auth.slice(7), token)) {
      res.writeHead(403, { "content-type": "text/plain; charset=utf-8" });
      res.end("forbidden");
      return;
    }
    let name = "";
    try {
      name = new URL(req.url || "/", "http://127.0.0.1").pathname.slice(1);
    } catch {
      res.writeHead(400, { "content-type": "text/plain; charset=utf-8" });
      res.end("invalid path");
      return;
    }
    if (!FILE_NAME_RE.test(name)) {
      res.writeHead(400, { "content-type": "text/plain; charset=utf-8" });
      res.end("invalid update file");
      return;
    }
    const rangeHeader = typeof req.headers.range === "string" ? req.headers.range.trim() : "";
    if (rangeHeader && !RANGE_RE.test(rangeHeader)) {
      res.writeHead(400, { "content-type": "text/plain; charset=utf-8" });
      res.end("invalid byte range");
      return;
    }

    const controller = new AbortController();
    const abortRequest = () => controller.abort();
    const onPreHeaderClose = () => {
      if (!res.writableEnded) abortRequest();
    };
    req.once("aborted", abortRequest);
    res.once("close", onPreHeaderClose);
    try {
      const { response, abort } = await resolveRequest(name, rangeHeader, controller.signal);
      res.off("close", onPreHeaderClose);
      await streamUpstreamResponse(response, () => {
        abort();
        abortRequest();
      }, req, res, idleTimeoutMs);
    } catch (error) {
      if (!res.headersSent) {
        const message = error instanceof Error ? error.message : String(error);
        res.writeHead(502, { "content-type": "text/plain; charset=utf-8" });
        res.end(message || "upstream failed");
      } else if (!res.destroyed) {
        res.destroy(error instanceof Error ? error : undefined);
      }
    } finally {
      req.off("aborted", abortRequest);
      res.off("close", onPreHeaderClose);
    }
  });

  await new Promise((resolve, reject) => {
    const onError = (error) => reject(error);
    server.once("error", onError);
    server.listen(0, "127.0.0.1", () => {
      server.off("error", onError);
      resolve();
    });
  });

  const address = server.address();
  const url = `http://127.0.0.1:${address.port}`;
  const close = async () => {
    if (closed) return;
    closed = true;
    resolvedPackUrls.clear();
    server.closeIdleConnections?.();
    server.closeAllConnections?.();
    await new Promise((resolve) => {
      server.close(() => resolve());
    });
  };
  return { url, token, close };
}

module.exports = {
  BRIDGE_HOSTS,
  startUpdateDownloadBridge,
};
