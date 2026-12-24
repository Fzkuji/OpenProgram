"use client";

/**
 * Whether a conversation a usage limit stopped goes on by itself, on the
 * failed reply's card: "Continues automatically at 14:30  [Cancel]". Without
 * a known reset the server keeps no continuation and nothing is drawn. A
 * `limit_continuation` frame renews it (lib/net/ws/frames/providers.ts).
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { changeLimitContinuation, fetchLimitContinuation, limitContinuationText } from "@/lib/models/limit-continuation";

export function LimitContinuation({ sessionId, replyId }: { sessionId: string | undefined; replyId: string }) {
  const { text } = useTranslation();
  const [busy, setBusy] = useState(false);
  const { data, refetch } = useQuery({
    queryKey: ["limit-continuation", sessionId, replyId],
    queryFn: () => fetchLimitContinuation(sessionId ?? "", replyId),
    enabled: !!sessionId,
  });
  if (!sessionId || !data) return null;
  const { line, action, label } = limitContinuationText(data, text);

  async function change() {
    if (!sessionId || !action || busy) return;
    setBusy(true);
    try {
      await changeLimitContinuation(sessionId, replyId, action);
      await refetch();
    } catch (error) {
      showToast(text("Not changed: ", "未能更改：") + String(error), { tone: "error" });
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-wrap items-center gap-1.5 text-fs-xs text-text-secondary" data-limit-continuation={data.state}>
      <span role="status">{line}</span>
      {action ? (
        <Button variant="ghost" size="xs" disabled={busy} onClick={() => void change()} data-limit-action={action}>
          {label}
        </Button>
      ) : null}
    </div>
  );
}
