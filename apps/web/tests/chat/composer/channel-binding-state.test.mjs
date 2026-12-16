import assert from "node:assert/strict";
import { describe, test } from "node:test";

import { installLoader, STUBS } from "../../_support/load.mjs";

installLoader({
  stubs: { "@/lib/i18n": STUBS.i18n },
});

const { runtimeState } = await import("../../../lib/runtime-bridge/state.ts");
const { useSessionStore } = await import("../../../lib/session-store/index.ts");
const {
  rememberChannelRollback,
  confirmChannelRollback,
  consumeChannelRollback,
  drainAllChannelRollbacks,
  clearChannelRollback,
} = await import("../../../lib/runtime-bridge/actions/draft-channel-choice.ts");
const {
  applyConversationChannelState,
  readConversationChannelState,
} = await import("../../../lib/runtime-bridge/session/conversations.ts");

describe("channel binding store sync and rollback", () => {
  test("eviction updates store-only sidebar sessions and failure rolls back cleanly", () => {
    runtimeState.conversations = {
      active_chat: {
        id: "active_chat",
        title: "Active",
        channel: "telegram",
        account_id: "work",
        peer: "bob",
        peer_display: "Bob",
      },
    };
    runtimeState.currentSessionId = "active_chat";
    useSessionStore.getState().setConversations([
      {
        id: "active_chat",
        title: "Active",
        channel: "telegram",
        account_id: "work",
        peer: "bob",
        peer_display: "Bob",
      },
      {
        id: "evicted_sidebar_only",
        title: "Sidebar Only",
        channel: "wechat",
        account_id: "default",
        peer: "owner-1",
        peer_display: "Owner 1",
      },
    ]);

    // 1. Eviction arrives for a conversation not loaded in runtimeState.conversations.
    applyConversationChannelState("evicted_sidebar_only", {
      channel: null,
      account_id: null,
      peer: null,
      peer_display: null,
    });
    const evicted = useSessionStore.getState().conversations.evicted_sidebar_only;
    assert.equal(evicted.channel, undefined);
    assert.equal(evicted.account_id, undefined);
    assert.equal(evicted.peer, undefined);
    assert.equal(evicted.peer_display, undefined);

    // 2. Optimistic switch on active_chat records rollback, then failure restores prior state.
    rememberChannelRollback("active_chat", {
      channel: "telegram",
      account_id: "work",
      peer: "bob",
      peer_display: "Bob",
    });
    applyConversationChannelState("active_chat", {
      channel: "wechat",
      account_id: "default",
      peer: null,
      peer_display: null,
    });
    assert.equal(useSessionStore.getState().conversations.active_chat.channel, "wechat");

    const snap = consumeChannelRollback("active_chat");
    assert.ok(snap);
    applyConversationChannelState("active_chat", snap);

    const restoredConv = runtimeState.conversations.active_chat;
    const restoredSummary = useSessionStore.getState().conversations.active_chat;
    assert.equal(restoredConv.channel, "telegram");
    assert.equal(restoredConv.account_id, "work");
    assert.equal(restoredConv.peer, "bob");
    assert.equal(restoredConv.peer_display, "Bob");
    assert.equal(restoredSummary.channel, "telegram");
    assert.equal(restoredSummary.peer, "bob");
    assert.equal(restoredSummary.peer_display, "Bob");
    assert.equal(consumeChannelRollback("active_chat"), null);

    // 3. Success clears rollback snapshot.
    rememberChannelRollback("active_chat", snap);
    clearChannelRollback("active_chat");
    assert.equal(consumeChannelRollback("active_chat"), null);
  });

  test("rapid clicks rebase rollback onto confirmed intermediate state and drain on disconnect", () => {
    const p0 = { channel: null, account_id: null, peer: null, peer_display: null };
    const p1 = { channel: "wechat", account_id: "default", peer: "u1", peer_display: null };
    const p2 = { channel: "telegram", account_id: "work", peer: null, peer_display: null };

    // Click 1 -> wechat, Click 2 -> telegram while click 1 is still in flight.
    rememberChannelRollback("rapid", p0);
    rememberChannelRollback("rapid", { channel: "wechat", account_id: "default", peer: null, peer_display: null });

    // Click 1 succeeds: returns false because click 2 is still pending; click 2's rollback becomes p1.
    assert.equal(confirmChannelRollback("rapid", p1), false);
    // Click 2 fails: rolls back to p1 (confirmed intermediate), NOT p0.
    assert.deepEqual(consumeChannelRollback("rapid"), p1);
    assert.equal(consumeChannelRollback("rapid"), null);

    // If click 1 fails while click 2 is in flight, UI waits for click 2; if click 2 also fails, rolls back to p0.
    rememberChannelRollback("rapid", p0);
    rememberChannelRollback("rapid", p1);
    assert.equal(consumeChannelRollback("rapid"), null);
    assert.deepEqual(consumeChannelRollback("rapid"), p0);

    // Disconnect drains remaining rollbacks.
    rememberChannelRollback("rapid", p1);
    assert.deepEqual(drainAllChannelRollbacks(), [["rapid", p1]]);
    assert.deepEqual(drainAllChannelRollbacks(), []);

    // readConversationChannelState normalizes object peers too.
    runtimeState.conversations.obj_peer = {
      id: "obj_peer",
      channel: "wechat",
      account_id: "default",
      peer: { kind: "direct", id: "wx-owner" },
      peer_display: "Owner",
    };
    assert.deepEqual(readConversationChannelState("obj_peer"), {
      channel: "wechat",
      account_id: "default",
      peer: "wx-owner",
      peer_display: "Owner",
    });
  });
});
