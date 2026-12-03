// After yetone/magpie site/shares.js shell (MIT License, Copyright (c) yetone),
// served by OpenProgram's gateway (models/gateway/artifact_share.py).
// The link's page of a shared page that declares db, room or user, as its
// own script. It signs the viewer in by name, opens a session, shows who
// else has the page open, and holds the one socket, which it relays to
// the frame:
//   frame → here  {openprogram: "artifact-share", type: "hello", key} + a port
//   on the port:
//   frame → here  {openprogram: "artifact-share", type: "live", msg} a room message
//                 {openprogram: "artifact-share", type: "bye"} as it goes
//   here → frame  {openprogram: "artifact-share", type: "session", api, token, viewer, caps}
//                 {openprogram: "artifact-share", type: "live", msg} from the socket,
//                 and {t: "open"} or {t: "closed"} as it comes and goes
// The frame's origin is opaque, and a link in the frame opens another page
// in that same window, at the same opaque origin, so neither the origin
// nor the window tells the page's document from another. The frame is
// opened at #openprogram-share=<key>; its runtime says the key with hello
// and hands over a port it made, and nothing is sent but on that port,
// which only that document holds. One that says hello without the key
// (the page reloaded itself, or another page) gets the frame opened again,
// at a new key. Called with {id, key, base, visitors}.
(function (cfg) {
  "use strict";
  var ID = cfg.id, BASE = cfg.base, VISITORS = cfg.visitors, TAG = "artifact-share", BAR = "~";
  var frame = document.querySelector("iframe");
  var src = frame.getAttribute("src").split("#")[0];
  var key = cfg.key, reopened = [];
  var me = document.querySelector(".me"), peersEl = document.querySelector(".peers"), sheet = document.querySelector(".sheet");
  var field = sheet.querySelector("input");
  var store = {
    get: function (k) {
      try {
        return JSON.parse(localStorage.getItem(k) || "null");
      } catch (e) {
        return null;
      }
    },
    set: function (k, v) {
      try {
        if (v == null) localStorage.removeItem(k);
        else localStorage.setItem(k, JSON.stringify(v));
      } catch (e) {}
    },
  };
  var OWNER = "openprogram.share.owner." + ID, VISITOR = "openprogram.share.visitor";
  var code = (location.hash.match(/(?:^#|&)owner=([A-Za-z0-9_-]+)/) || [])[1] || "";
  if (code) history.replaceState(null, "", location.pathname + location.search);
  var session = null, port = null, ws = null, wait = 1000, timer = 0, renewal = 0;
  function toFrame(m) {
    if (port) port.postMessage(Object.assign({ openprogram: TAG }, m));
  }
  function give() {
    if (session) toFrame({ type: "session", api: session.api, token: session.token, viewer: session.viewer, caps: session.caps });
  }
  function drop() {
    if (port) port.close();
    port = null;
  }

  function open() {
    var v = store.get(VISITOR);
    fetch(BASE + "/_api/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ visitor: (v && v.key) || undefined, owner: store.get(OWNER) || undefined, code: code || undefined }),
    }).then(function (r) {
      code = "";
      if (r.status === 404) return location.reload();
      if (!r.ok) return later(open);
      return r.json().then(started);
    }, function () {
      later(open);
    });
  }
  function started(s) {
    var v = store.get(VISITOR);
    session = s;
    if (s.ownerKey) store.set(OWNER, s.ownerKey);
    if (v && !s.viewer.guest && !s.viewer.owner) store.set(VISITOR, null); // a visitor no more
    bar();
    give();
    // the token ends at exp: a new one ten minutes before, and a socket
    // that carries it (the old one's claims end with it)
    clearTimeout(renewal);
    renewal = setTimeout(open, Math.max(60000, (s.exp || 0) - Date.now() - 600000));
    if (ws) {
      ws.onclose = null;
      ws.close();
      ws = null;
      seen.clear();
      showPeers();
      toFrame({ type: "live", msg: { t: "closed" } });
    }
    connect();
  }
  // lapsed: the token is past or about to be, so a socket can't open on it
  function lapsed() {
    return !session || (session.exp || 0) - Date.now() < 60000;
  }
  function later(fn) {
    clearTimeout(timer);
    timer = setTimeout(fn, wait);
    wait = Math.min(wait * 2, 30000);
  }

  function connect() {
    var url = (location.protocol === "https:" ? "wss://" : "ws://") + location.host + BASE + "/_api/rt/live?t=" + encodeURIComponent(session.token);
    try {
      ws = new WebSocket(url);
    } catch (e) {
      return later(connect);
    }
    ws.onopen = function () {
      wait = 1000;
      if (session.viewer.id) ws.send(JSON.stringify({ t: "join", room: BAR }));
      toFrame({ type: "live", msg: { t: "open" } });
    };
    ws.onmessage = function (e) {
      var m;
      try {
        m = JSON.parse(e.data);
      } catch (err) {
        return;
      }
      if (m.t === "version") return location.reload();
      if (m.room === BAR) return heard(m);
      toFrame({ type: "live", msg: m });
    };
    ws.onclose = function (e) {
      ws = null;
      seen.clear();
      showPeers();
      toFrame({ type: "live", msg: { t: "closed" } });
      if (e.code === 4000 || e.code === 4001) return location.reload();
      if (e.code === 4002 || lapsed()) return later(open);
      later(connect);
    };
  }

  function reopen() {
    // at most three times a minute: a page that loses its key at once
    // isn't loaded over and over
    var now = Date.now();
    reopened = reopened.filter(function (t) { return now - t < 60000; });
    if (reopened.length >= 3) return;
    reopened.push(now);
    var b = new Uint8Array(18);
    crypto.getRandomValues(b);
    key = btoa(String.fromCharCode.apply(null, b)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    frame.src = src + "#openprogram-share=" + key;
  }
  addEventListener("message", function (e) {
    if (e.source !== frame.contentWindow || !e.data || e.data.openprogram !== TAG || e.data.type !== "hello") return;
    drop();
    if (e.data.key !== key || !e.ports[0]) return reopen();
    port = e.ports[0];
    port.onmessage = function (p) {
      var d = p.data;
      if (!d || d.openprogram !== TAG || p.target !== port) return;
      if (d.type === "bye") return drop();
      if (d.type !== "live") return;
      var m = d.msg;
      if (!m || typeof m !== "object" || m.room === BAR || !ws || ws.readyState !== 1) return;
      ws.send(JSON.stringify(m));
    };
    give();
    if (ws && ws.readyState === 1) toFrame({ type: "live", msg: { t: "open" } });
  });

  // who else has the page open, by the names they signed in with
  var seen = new Map();
  function heard(m) {
    if (m.t === "joined") {
      seen.clear();
      m.peers.forEach(function (p) { if (!p.sameTab) seen.set(p.peer, p.presence || {}); });
    } else if (m.t === "peer" && !m.peer.sameTab) seen.set(m.peer.peer, m.peer.presence || {});
    else if (m.t === "gone") seen.delete(m.peer);
    showPeers();
  }
  function showPeers() {
    var names = new Map();
    seen.forEach(function (p) { names.set((p.owner ? "o:" : "v:") + (p.name || ""), p); });
    peersEl.replaceChildren();
    var all = Array.from(names.values());
    all.slice(0, 4).forEach(function (p) {
      var s = document.createElement("span");
      s.textContent = (Array.from(p.name || "?")[0] || "?").toUpperCase();
      s.title = p.name || "";
      peersEl.append(s);
    });
    if (all.length > 4) {
      var s = document.createElement("span");
      s.textContent = "+" + (all.length - 4);
      peersEl.append(s);
    }
    peersEl.hidden = !all.length;
  }

  function bar() {
    me.textContent = session.viewer.name || "Sign in";
    me.hidden = false;
  }
  function show(on) {
    if (on === !sheet.hidden) return;
    if (!on) {
      sheet.hidden = true;
      return;
    }
    var v = store.get(VISITOR);
    field.value = (v && v.name) || "";
    sheet.querySelector(".out").hidden = !v && !store.get(OWNER);
    sheet.querySelector("[type=submit]").textContent = v ? "Save" : "Join";
    sheet.classList.add("in");
    sheet.hidden = false;
    requestAnimationFrame(function () { requestAnimationFrame(function () { sheet.classList.remove("in"); }); });
    field.focus();
  }
  me.addEventListener("click", function () { show(sheet.hidden); });
  addEventListener("keydown", function (e) { if (e.key === "Escape") show(false); });
  addEventListener("pointerdown", function (e) {
    if (!sheet.hidden && !sheet.contains(e.target) && e.target !== me) show(false);
  });
  function refused(r) {
    var say = function (text) {
      field.setCustomValidity(text || "Couldn't sign in; try again");
      field.reportValidity();
      field.addEventListener("input", function () { field.setCustomValidity(""); }, { once: true });
    };
    if (!r) return say("");
    r.json().then(function (j) { say(j && j.error && j.error.message); }, function () { say(""); });
  }
  sheet.addEventListener("submit", function (e) {
    e.preventDefault();
    var name = field.value.trim();
    if (!name) return;
    var v = store.get(VISITOR);
    var headers = { "Content-Type": "application/json" };
    if (v) headers.Authorization = "Bearer " + v.key;
    fetch(v ? VISITORS + "/me" : VISITORS, { method: v ? "PATCH" : "POST", headers: headers, body: JSON.stringify({ name: name }) })
      .then(function (r) {
        if (!r.ok) return refused(r);
        return r.json().then(function (got) {
          store.set(VISITOR, { key: v ? v.key : got.key, name: got.name });
          location.reload();
        });
      }, function () {
        refused(null);
      });
  });
  sheet.querySelector(".out").addEventListener("click", function () {
    store.set(VISITOR, null);
    store.set(OWNER, null);
    location.reload();
  });

  open();
})
