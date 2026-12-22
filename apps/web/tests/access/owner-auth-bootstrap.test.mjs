// The owner token arrives once in the URL fragment. The bootstrap removes it
// from the address bar before anything else, exchanges it for an HttpOnly
// cookie with one POST, keeps it only in memory (never Web Storage, never a
// URL), and holds the application until the exchange succeeds.
import assert from "node:assert/strict";
import { after, before, describe, test } from "node:test";

import { createOwnerAuthBootstrapCoordinator } from "../../lib/net/auth/owner-auth-bootstrap.ts";

const TOKEN = "A".repeat(43);

function browserState(hash) {
  const events = [];
  const location = { hash, pathname: "/chat", search: "?profile=worker" };
  const history = {
    state: { navigation: "kept" },
    replaceState(state, title, url) {
      events.push({ type: "replace", state, title, url });
      location.hash = "";
    },
  };
  return { events, history, location };
}

function coordinatorFor(browser, fetch) {
  return createOwnerAuthBootstrapCoordinator({ location: browser.location, history: browser.history, fetch });
}

describe("owner auth bootstrap", () => {
  // Any read of Web Storage fails the test: the token lives only in memory.
  before(() => {
    for (const name of ["localStorage", "sessionStorage"]) {
      Object.defineProperty(globalThis, name, {
        configurable: true,
        get() { throw new Error(`owner bootstrap must not read ${name}`); },
      });
    }
  });
  after(() => {
    delete globalThis.localStorage;
    delete globalThis.sessionStorage;
  });

  test("removes the token fragment at once, then POSTs it in the body and gates the app until the reply", async () => {
    const browser = browserState(`#token=${TOKEN}`);
    let releaseResponse;
    const response = new Promise((resolve) => { releaseResponse = resolve; });
    const coordinator = coordinatorFor(browser, async (url, init) => {
      browser.events.push({ type: "fetch", url, init, hash: browser.location.hash });
      return response;
    });

    assert.deepEqual(browser.events, [{ type: "replace", state: { navigation: "kept" }, title: "", url: "/chat?profile=worker" }]);

    const first = coordinator.wait();
    assert.strictEqual(coordinator.wait(), first, "concurrent consumers share one request");
    const [, request] = browser.events;
    assert.equal(request.hash, "", "the fragment is gone before the request");
    assert.equal(request.url, "/api/auth/bootstrap");
    assert.deepEqual(request.init, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: TOKEN }),
      credentials: "same-origin",
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "no-referrer",
    });

    let released = false;
    void first.then(() => { released = true; browser.events.push({ type: "ready" }); });
    await Promise.resolve();
    assert.equal(released, false, "the application waits while the request is pending");

    releaseResponse({ status: 204 });
    await first;
    await Promise.resolve();
    assert.deepEqual(browser.events.map((event) => event.type), ["replace", "fetch", "ready"]);
  });

  test("without a token fragment it sends nothing and leaves other fragments alone", async () => {
    const browser = browserState("#settings");
    let fetches = 0;
    await coordinatorFor(browser, async () => { fetches += 1; return { status: 204 }; }).wait();
    assert.equal(fetches, 0);
    assert.equal(browser.location.hash, "#settings");
    assert.deepEqual(browser.events, []);
  });

  test("adoptToken exchanges a rotated token without writing it into the URL, and rejects a malformed one", async () => {
    const browser = browserState("#settings");
    const requests = [];
    const coordinator = coordinatorFor(browser, async (url, init) => { requests.push({ url, body: init.body }); return { status: 204 }; });
    await coordinator.wait();
    await coordinator.adoptToken(TOKEN);
    assert.deepEqual(requests.map(({ url, body }) => [url, JSON.parse(body).token]), [["/api/auth/bootstrap", TOKEN]]);
    assert.equal(browser.location.hash, "#settings");
    assert.throws(() => coordinator.adoptToken("short"), /Owner authentication failed/);
  });

  for (const fragment of [`#token=${TOKEN}&extra=1`, `#token=${TOKEN}&token=${TOKEN}`, "#token=short"]) {
    test(`a malformed fragment (${fragment.slice(0, 12)}…${fragment.slice(-8)}) is removed and never sent`, async () => {
      const browser = browserState(fragment);
      let fetches = 0;
      const coordinator = coordinatorFor(browser, async () => { fetches += 1; return { status: 204 }; });
      assert.equal(browser.location.hash, "");
      await assert.rejects(coordinator.wait(), /Invalid owner authentication URL/);
      assert.equal(fetches, 0);
    });
  }

  test("a pairing fragment is removed at once and redeemed for a device cookie", async () => {
    const browser = browserState(`#pair=${TOKEN}`);
    const requests = [];
    const coordinator = coordinatorFor(browser, async (url, init) => {
      requests.push({ url, init, hash: browser.location.hash });
      return { status: 204 };
    });
    assert.equal(browser.location.hash, "");
    await coordinator.wait();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/api/auth/pair");
    assert.equal(requests[0].hash, "");
    assert.deepEqual(JSON.parse(requests[0].init.body), { code: TOKEN });
    assert.equal(requests[0].init.credentials, "same-origin");
  });

  test("a pairing link naming the computer's other addresses redeems the same code", async () => {
    const browser = browserState(`#pair=${TOKEN}&via=https%3A%2F%2Fstudio.tail1.ts.net`);
    const bodies = [];
    const coordinator = coordinatorFor(browser, async (url, init) => {
      bodies.push(JSON.parse(init.body));
      return { status: 204 };
    });
    assert.equal(browser.location.hash, "");
    await coordinator.wait();
    assert.deepEqual(bodies, [{ code: TOKEN }]);
  });

  test("a spent pairing link still opens on a device that is already paired", async () => {
    const urls = [];
    const coordinator = coordinatorFor(browserState(`#pair=${TOKEN}`), async (url) => {
      urls.push(url);
      return { status: url === "/api/auth/pair" ? 401 : 204 };
    });
    await coordinator.wait();
    assert.deepEqual(urls, ["/api/auth/pair", "/api/auth/session"]);
  });

  test("a spent pairing link on an unpaired device says so without repeating the code", async () => {
    const coordinator = coordinatorFor(browserState(`#pair=${TOKEN}`), async () => ({ status: 401 }));
    await assert.rejects(coordinator.wait(), (error) => {
      assert.match(String(error), /pairing link has expired/);
      assert.equal(String(error).includes(TOKEN), false);
      return true;
    });
  });

  test("a refused exchange fails without repeating the token in the error", async () => {
    const coordinator = coordinatorFor(browserState(`#token=${TOKEN}`), async () => ({ status: 401 }));
    await assert.rejects(coordinator.wait(), (error) => {
      assert.match(String(error), /Owner authentication failed/);
      assert.equal(String(error).includes(TOKEN), false);
      return true;
    });
  });

  test("recentlyBootstrapped reports true only right after a successful token or pair exchange", async () => {
    const plain = coordinatorFor(browserState(""), async () => ({ status: 204 }));
    assert.equal(plain.recentlyBootstrapped(), false);
    await plain.wait();
    assert.equal(plain.recentlyBootstrapped(), false);

    const tokenCoordinator = coordinatorFor(browserState(`#token=${TOKEN}`), async () => ({ status: 204 }));
    assert.equal(tokenCoordinator.recentlyBootstrapped(), false);
    await tokenCoordinator.wait();
    assert.equal(tokenCoordinator.recentlyBootstrapped(), true);

    const pairCoordinator = coordinatorFor(browserState(`#pair=${TOKEN}`), async () => ({ status: 204 }));
    assert.equal(pairCoordinator.recentlyBootstrapped(), false);
    await pairCoordinator.wait();
    assert.equal(pairCoordinator.recentlyBootstrapped(), true);
  });

  test("in Desktop, a stale initial token (401) refreshes via IPC and retries bootstrap seamlessly", async () => {
    const fresh = "B".repeat(43);
    const seenTokens = [];
    let refreshes = 0;
    const sleepCalls = [];
    const coordinator = createOwnerAuthBootstrapCoordinator({
      location: browserState(`#token=${TOKEN}`).location,
      history: browserState(`#token=${TOKEN}`).history,
      refreshDesktopToken: async () => {
        refreshes += 1;
        return fresh;
      },
      sleep: async (ms) => { sleepCalls.push(ms); },
      retryDelaysMs: [0, 100, 200],
      fetch: async (_url, init) => {
        const body = JSON.parse(init.body);
        seenTokens.push(body.token);
        return { status: body.token === fresh ? 204 : 401 };
      },
    });

    assert.equal(coordinator.isDesktop(), true);
    await coordinator.wait();
    assert.equal(refreshes, 1);
    assert.deepEqual(sleepCalls, [0], "immediate refresh runs before waiting on backoff");
    assert.deepEqual(seenTokens, [TOKEN, fresh]);
    assert.equal(coordinator.recentlyBootstrapped(), true);
  });

  test("in Desktop, transient 503/network errors and null IPC refreshes retry with bounded backoff until worker is ready", async () => {
    const fresh = "C".repeat(43);
    const seenTokens = [];
    const sleepCalls = [];
    let refreshAttempt = 0;
    let bootstrapAttempt = 0;
    const coordinator = createOwnerAuthBootstrapCoordinator({
      location: browserState(`#token=${TOKEN}`).location,
      history: browserState(`#token=${TOKEN}`).history,
      refreshDesktopToken: async () => {
        refreshAttempt += 1;
        if (refreshAttempt === 1) return null; // worker still restarting
        if (refreshAttempt === 2) return TOKEN; // still old token, should not re-POST after 401? Wait: initial was 503
        return fresh;
      },
      sleep: async (ms) => { sleepCalls.push(ms); },
      retryDelaysMs: [0, 50, 150, 300],
      fetch: async (_url, init) => {
        bootstrapAttempt += 1;
        const body = JSON.parse(init.body);
        seenTokens.push(body.token);
        if (bootstrapAttempt === 1) throw new Error("ECONNREFUSED");
        if (bootstrapAttempt === 2) return { status: 503 };
        if (bootstrapAttempt === 3) return { status: 401 };
        return { status: body.token === fresh ? 204 : 401 };
      },
    });

    await coordinator.wait();
    assert.equal(refreshAttempt, 3);
    assert.deepEqual(sleepCalls, [0, 50, 150]);
    assert.deepEqual(seenTokens, [TOKEN, TOKEN, TOKEN, fresh]);
  });

  test("in Desktop, bounded retries fail cleanly after exhausting backoff, and retry() recovers once worker returns", async () => {
    const fresh = "D".repeat(43);
    const sleepCalls = [];
    let workerUp = false;
    let refreshes = 0;
    const coordinator = createOwnerAuthBootstrapCoordinator({
      location: browserState(`#token=${TOKEN}`).location,
      history: browserState(`#token=${TOKEN}`).history,
      refreshDesktopToken: async () => {
        refreshes += 1;
        return workerUp ? fresh : null;
      },
      sleep: async (ms) => { sleepCalls.push(ms); },
      retryDelaysMs: [0, 25, 75],
      fetch: async (_url, init) => {
        const body = JSON.parse(init.body);
        return { status: workerUp && body.token === fresh ? 204 : 401 };
      },
    });

    await assert.rejects(coordinator.wait(), /Owner authentication failed/);
    assert.equal(refreshes, 3);
    assert.deepEqual(sleepCalls, [0, 25, 75]);

    workerUp = true;
    await coordinator.retry();
    assert.equal(refreshes, 4);
    assert.equal(coordinator.recentlyBootstrapped(), true);
  });

  test("recoverOwnerAuth deduplicates concurrent 401 refreshes and supports auth.refreshOwnerToken fallback", async () => {
    const { recoverOwnerAuth } = await import("../../lib/net/auth/owner-auth-recovery.ts");
    let refreshes = 0;
    let release;
    const pending = new Promise((resolve) => { release = resolve; });
    const prevWindow = globalThis.window;
    globalThis.window = {
      openprogramDesktop: {
        auth: {
          refreshOwnerToken: () => {
            refreshes += 1;
            return pending;
          },
        },
      },
    };
    try {
      const p1 = recoverOwnerAuth();
      const p2 = recoverOwnerAuth();
      release("E".repeat(43));
      assert.deepEqual(await Promise.all([p1, p2]), [true, true]);
      assert.equal(refreshes, 1, "concurrent 401s share one IPC token refresh");
      assert.equal(await recoverOwnerAuth(), true);
      assert.equal(refreshes, 2, "a 401 after a settled recovery refreshes again");
    } finally {
      if (prevWindow === undefined) delete globalThis.window;
      else globalThis.window = prevWindow;
    }
  });
});
