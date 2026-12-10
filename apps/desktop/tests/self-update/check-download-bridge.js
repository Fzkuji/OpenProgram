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

    // When the cached CDN URL expires (403), the bridge resolves a fresh CDN URL and returns 206.
    cdnRevision = 2;
    const r3 = await fetch(`${bridge.url}/${packName}`, {
      headers: { Authorization: `Bearer ${bridge.token}`, Range: "bytes=20-29" },
    });
    assert.equal(r3.status, 206);
    assert.equal(Buffer.from(await r3.arrayBuffer()).toString(), "klmnopqrst");

    const redirectCallsAfterRefresh = calls.filter((entry) => entry.url.endsWith(`/updates/${packName}`));
    assert.equal(redirectCallsAfterRefresh.length, 2, "expired CDN URL triggers one fresh redirect lookup");

    console.log("download bridge checks passed");
  } finally {
    await bridge.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
