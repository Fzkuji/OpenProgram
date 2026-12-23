/** A read larger than one frame arrives as numbered fragments; this puts them
 *  together and keeps the frames around them in order. */
type Notification = {
  type?: string;
  request_id?: unknown;
  data?: {
    type?: string; request_id?: unknown; session_id?: unknown;
    run_seq?: unknown; run_active?: unknown; run_task?: Record<string, unknown> | null;
  };
};

/** Mirror QueuedWebSocket's priority rules. Sequence numbers order run
 * observations only. User messages, acknowledgements and execution updates
 * are independent of that sequence and must retain their wire order. */
function notificationOrder(message: Notification | null): "heartbeat" | "probe" | "progress" | "ordered" {
  const data = message?.data;
  if (message?.request_id || data?.request_id) return "ordered";
  if (message?.type === "pong") return "heartbeat";
  if (message?.type === "run_state" && data
      && typeof data.session_id === "string" && data.session_id.trim()
      && typeof data.run_seq === "number" && Number.isSafeInteger(data.run_seq) && data.run_seq > 0
  ) {
    const task = data.run_task;
    if (data.run_active === false && task == null) return "probe";
    if (data.run_active === true && task && [task.msg_id, task.execution_id, task.op_id]
      .some(id => typeof id === "string" && id.trim())) return "probe";
  }
  const kind = message?.type === "chat_response" ? data?.type : message?.type;
  return kind === "progress" || kind === "context_stats" ? "progress" : "ordered";
}

/** Preserve logical response order across fragments and live notifications. */
export function createHistoryFragmentDecoder(onWhole?: (wire: string) => void) {
  type Slot = { wire?: string; size: number; barrier?: boolean };
  const order: Slot[] = [];
  const pending = new Map<string, { index: number; parts: string[]; slot: Slot }>();
  let total = 0;
  const clear = () => { pending.clear(); order.length = 0; total = 0; };
  const reserve = (size: number) => {
    if (total + size > 64 * 1024 * 1024 || order.length >= 1024) {
      throw new Error('History response exceeds the connection transfer budget');
    }
    total += size;
  };
  const drain = (): string[] => {
    const ready: string[] = [];
    while (order[0]?.wire !== undefined) {
      const slot = order.shift()!;
      total -= slot.size;
      ready.push(slot.wire!);
    }
    return ready;
  };
  return {
    clear,
    /** `parsed` is `wire` already parsed by the caller, so it is not parsed twice. */
    receive(wire: string, parsed?: unknown): string[] {
      try {
        const message = (parsed === undefined ? JSON.parse(wire) : parsed) as ReturnType<typeof JSON.parse>;
        if (message?.type !== 'history_fragment') {
          if (!order.length) return [wire];
          const kind = notificationOrder(message);
          if (kind === "heartbeat" || (kind === "probe" && !order.some(slot => slot.barrier))) return [wire];
          reserve(wire.length);
          order.push({ wire, size: wire.length, barrier: kind !== "progress" });
          return drain();
        }
        const data = message.data;
        if (!data || typeof data.id !== 'string' || typeof data.text !== 'string'
            || !Number.isSafeInteger(data.index) || typeof data.final !== 'boolean') {
          throw new Error('Invalid history fragment');
        }
        let entry = pending.get(data.id);
        if (!entry) {
          if (data.index !== 0 || pending.size >= 8) throw new Error('Invalid history fragment order');
          const slot: Slot = { size: 0 };
          entry = { index: 0, parts: [], slot };
          pending.set(data.id, entry);
          order.push(slot);
        }
        if (entry.index !== data.index) throw new Error('Invalid history fragment order');
        reserve(data.text.length);
        entry.parts.push(data.text); entry.index++; entry.slot.size += data.text.length;
        if (data.final) {
          entry.slot.wire = entry.parts.join('');
          pending.delete(data.id);
          onWhole?.(entry.slot.wire);
        }
        return drain();
      } catch (error) {
        clear();
        throw error;
      }
    },
  };
}
