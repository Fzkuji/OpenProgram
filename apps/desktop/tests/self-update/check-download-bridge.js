"use strict";

const assert = require("node:assert/strict");
const { startUpdateDownloadBridge } = require("../../main/self-update/download-bridge");

async function main() {
  const calls = [];
  let cdnRevision = 1;
  const packBytes = Buffer.from("0123456789abcdefghijklmnopqrstuvwxyz");
  const packName = "pack-0123456789ab.pack";

  const fakeFetch = async (requestUrl, options = {}) => {
    calls.push({ url: requestUrl, headers: options.headers || {} });
    if (requestUrl === "https://github.com/Fzkuji/OpenProgram/releases/download/updates/channel.json") {
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }
    if (requestUrl === "https://github.com/Fzkuji/OpenProgram/releases/download/updates/latest.json") {
      return new Response("missing", { status: 404 });
    }
    if (requestUrl === `https://github.com/Fzkuji/OpenProgram/releases/download/updates/${packName}`) {
      return new Response(null, {
        status: 302,
        headers: { location: `https://release-assets.githubusercontent.com/cdn-${cdnRevision}/${packName}` },
      });
    }
    const cdnMatch = /^https:\/\/release-assets\.githubusercontent\.com\/cdn-(\d+)\/pack-0123456789ab\.pack$/.exec(requestUrl);
    if (cdnMatch) {
      if (Number(cdnMatch[1]) !== cdnRevision) {
        return new Response("expired", { status: 403 });
      }
      const match = /^bytes=(\d+)-(\d+)$/.exec(options.headers?.Range || "");
      assert.ok(match, "pack request must forward Range header");
      const start = Number(match[1]);
      const end = Number(match[2]);
      return new Response(packBytes.subarray(start, end + 1), {
        status: 206,
        headers: { "content-range": `bytes ${start}-${end}/${packBytes.length}` },
      });
    }
    throw new Error(`unexpected URL: ${requestUrl}`);
  };

  const bridge = await startUpdateDownloadBridge({ fetchImpl: fakeFetch });
  try {
    const unauthorized = await fetch(`${bridge.url}/channel.json`);
    assert.equal(unauthorized.status, 403);

    const wrongToken = await fetch(`${bridge.url}/channel.json`, {
      headers: { Authorization: "Bearer wrong-token" },
    });
    assert.equal(wrongToken.status, 403);

    const wrongMethod = await fetch(`${bridge.url}/channel.json`, {
      method: "POST",
      headers: { Authorization: `Bearer ${bridge.token}` },
    });
    assert.equal(wrongMethod.status, 405);

    const badFile = await fetch(`${bridge.url}/../secret.txt`, {
      headers: { Authorization: `Bearer ${bridge.token}` },
    });
    assert.equal(badFile.status, 400);

    const badRange = await fetch(`${bridge.url}/${packName}`, {
      headers: { Authorization: `Bearer ${bridge.token}`, Range: "bytes=bad" },
    });
    assert.equal(badRange.status, 400);

    const channelRes = await fetch(`${bridge.url}/channel.json`, {
      headers: { Authorization: `Bearer ${bridge.token}` },
    });
    assert.equal(channelRes.status, 200);
    assert.deepEqual(await channelRes.json(), { ok: true });

    const missingRes = await fetch(`${bridge.url}/latest.json`, {
      headers: { Authorization: `Bearer ${bridge.token}` },
    });
    assert.equal(missingRes.status, 404);

    // First range resolves redirect once; second range reuses cached CDN URL.
    const r1 = await fetch(`${bridge.url}/${packName}`, {
      headers: { Authorization: `Bearer ${bridge.token}`, Range: "bytes=0-9" },
    });
    assert.equal(r1.status, 206);
    assert.equal(Buffer.from(await r1.arrayBuffer()).toString(), "0123456789");

    const r2 = await fetch(`${bridge.url}/${packName}`, {
      headers: { Authorization: `Bearer ${bridge.token}`, Range: "bytes=10-19" },
    });
    assert.equal(r2.status, 206);
    assert.equal(Buffer.from(await r2.arrayBuffer()).toString(), "abcdefghij");

    const redirectCalls = calls.filter((entry) => entry.url.endsWith(`/updates/${packName}`));
    assert.equal(redirectCalls.length, 1, "CDN URL should be cached across ranges");

    // When the cached CDN URL expires (403, 404, or 410), the bridge resolves a fresh CDN URL and returns 206.
    cdnRevision = 2;
    const r3 = await fetch(`${bridge.url}/${packName}`, {
      headers: { Authorization: `Bearer ${bridge.token}`, Range: "bytes=20-29" },
    });
    assert.equal(r3.status, 206);
    assert.equal(Buffer.from(await r3.arrayBuffer()).toString(), "klmnopqrst");

    const redirectCallsAfterRefresh = calls.filter((entry) => entry.url.endsWith(`/updates/${packName}`));
    assert.equal(redirectCallsAfterRefresh.length, 2, "expired CDN URL triggers one fresh redirect lookup");

    // 404 and 410 from stale CDN also invalidate cache and recover via fresh redirect.
    let staleStatus = 404;
    const recoveryPack = "pack-abcdef012345.pack";
    let recoveryRev = 1;
    let recoveryLookups = 0;
    const bridge2 = await startUpdateDownloadBridge({
      fetchImpl: async (requestUrl, options = {}) => {
        if (requestUrl.endsWith(`/${recoveryPack}`) && requestUrl.includes("/updates/")) {
          recoveryLookups += 1;
          return new Response(null, {
            status: recoveryRev === 1 ? 307 : 308,
            headers: { location: `https://release-assets.githubusercontent.com/rev-${recoveryRev}/${recoveryPack}` },
          });
        }
        if (requestUrl.includes("/rev-1/")) {
          if (recoveryRev !== 1) return new Response("gone", { status: staleStatus });
          return new Response(packBytes.subarray(0, 5), {
            status: 206,
            headers: { "content-range": `bytes 0-4/${packBytes.length}` },
          });
        }
        if (requestUrl.includes("/rev-2/")) {
          if (recoveryRev !== 2) return new Response("gone", { status: staleStatus });
          return new Response(packBytes.subarray(5, 10), {
            status: 206,
            headers: { "content-range": `bytes 5-9/${packBytes.length}` },
          });
        }
        if (requestUrl.includes("/rev-3/")) {
          return new Response(packBytes.subarray(10, 15), {
            status: 206,
            headers: { "content-range": `bytes 10-14/${packBytes.length}` },
          });
        }
        if (requestUrl.endsWith("/evil-redirect.pack") || requestUrl.includes("channel.json")) {
          return new Response(null, { status: 301, headers: { location: "https://evil.example/payload" } });
        }
        if (requestUrl.endsWith("/pack-111111111111.pack")) {
          return new Response(packBytes.subarray(0, 4), {
            status: 206,
            headers: {
              "content-length": "10",
              "content-range": `bytes 0-9/${packBytes.length}`,
            },
          });
        }
        if (requestUrl.endsWith("/pack-222222222222.pack")) {
          options.signal?.addEventListener("abort", () => {});
          return new Promise(() => {});
        }
        return new Response("not found", { status: 404 });
      },
    });
    try {
      const ok1 = await fetch(`${bridge2.url}/${recoveryPack}`, {
        headers: { Authorization: `Bearer ${bridge2.token}`, Range: "bytes=0-4" },
      });
      assert.equal(ok1.status, 206);
      assert.equal(Buffer.from(await ok1.arrayBuffer()).toString(), "01234");

      recoveryRev = 2;
      staleStatus = 404;
      const ok404 = await fetch(`${bridge2.url}/${recoveryPack}`, {
        headers: { Authorization: `Bearer ${bridge2.token}`, Range: "bytes=5-9" },
      });
      assert.equal(ok404.status, 206);
      assert.equal(Buffer.from(await ok404.arrayBuffer()).toString(), "56789");

      recoveryRev = 3;
      staleStatus = 410;
      const ok410 = await fetch(`${bridge2.url}/${recoveryPack}`, {
        headers: { Authorization: `Bearer ${bridge2.token}`, Range: "bytes=10-14" },
      });
      assert.equal(ok410.status, 206);
      assert.equal(Buffer.from(await ok410.arrayBuffer()).toString(), "abcde");
      assert.equal(recoveryLookups, 3);

      // Disallowed redirect target is blocked cleanly with 502.
      const blockedRedirect = await fetch(`${bridge2.url}/channel.json`, {
        headers: { Authorization: `Bearer ${bridge2.token}` },
      });
      assert.equal(blockedRedirect.status, 502);

      // Truncated upstream response is destroyed instead of completing cleanly.
      await assert.rejects(async () => {
        const truncated = await fetch(`${bridge2.url}/pack-111111111111.pack`, {
          headers: { Authorization: `Bearer ${bridge2.token}`, Range: "bytes=0-9" },
        });
        await truncated.arrayBuffer();
      });

      // Client disconnect during header wait aborts upstream fetch immediately.
      let upstreamAborted = false;
      const bridge3 = await startUpdateDownloadBridge({
        fetchImpl: (_url, options = {}) => new Promise((_resolve, reject) => {
          options.signal?.addEventListener("abort", () => {
            upstreamAborted = true;
            reject(new DOMException("Aborted", "AbortError"));
          }, { once: true });
        }),
      });
      try {
        const ac = new AbortController();
        const pending = fetch(`${bridge3.url}/pack-222222222222.pack`, {
          headers: { Authorization: `Bearer ${bridge3.token}`, Range: "bytes=0-9" },
          signal: ac.signal,
        });
        await new Promise((r) => setTimeout(r, 20));
        ac.abort();
        await assert.rejects(pending);
        await new Promise((r) => setTimeout(r, 20));
        assert.equal(upstreamAborted, true, "client abort during header wait aborts upstream");
      } finally {
        await bridge3.close();
      }
    } finally {
      await bridge2.close();
    }

    console.log("download bridge checks passed");
  } finally {
    await bridge.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
