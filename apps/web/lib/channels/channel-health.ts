/** Health of the channel account the shown conversation is bound to, or will
 *  be with its first message. Read when the Worker says that account's status
 *  changed (`channels` keyed `<channel>:<account>`), not on a timer. */
import { draftChannelChoiceHost } from "@/lib/runtime-bridge/actions/draft-channel-choice";
import { onChanged } from "@/lib/net/ws/changes";
import { useSessionStore } from "@/lib/session-store";

type Health = "ok" | "warn" | "err" | "unknown";

let followed: { key: string; stop(): void } | null = null;

function show(health: Health): void {
  useSessionStore.getState().setChannelHealth(health);
}

export function followShownChannel(): void {
  const sid = useSessionStore.getState().currentSessionId;
  const bound = sid ? useSessionStore.getState().conversations[sid] : null;
  const choice = bound?.channel ? bound : draftChannelChoiceHost._pendingChannelChoice;
  if (choice?.channel) follow(choice.channel, choice.account_id || "default");
  else stop();
}

function stop(): void {
  if (!followed) return;
  followed.stop();
  followed = null;
  show("unknown");
}

function follow(channel: string, account: string): void {
  const key = `${channel}:${account}`;
  if (followed?.key === key) return;
  stop();
  const current = () => followed?.key === key;

  function probe(): void {
    if (!current()) return;
    fetch(`/api/channels/${encodeURIComponent(channel)}/${encodeURIComponent(account)}/status`, { cache: "no-store" })
      .then((reply) => reply.json() as Promise<{ alive?: unknown; state?: unknown }>)
      .then((status) => {
        if (!current()) return;
        // One that reconnects by itself is not one that stopped.
        show(status.alive ? "ok" : status.state === "unknown" || status.state === "reconnecting" ? "warn" : "err");
      })
      .catch(() => { if (current()) show("err"); });
  }

  const off = onChanged("channels", (keys) => {
    if (keys === null || keys.includes(key)) probe();
  });
  followed = { key, stop: off };
  probe();
}
