import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { sameFor, type FrameHandlers } from "./frame";

export const noticeFrames: FrameHandlers = {
  always_on_report: ({ data: d }, connection) => {
    const report = d?.report as { id?: unknown; session_id?: unknown; title?: unknown } | undefined;
    const sid = report?.session_id;
    // The server decides from the Agent's notify rules whether this
    // kind of report raises a desktop notification (lib/desktop/attention).
    // The desktop App says it took the notification; without that answer
    // the worker posts it itself.
    if (typeof sid === "string" && sid && typeof report?.id === "string") {
      const reportId = report.id;
      void import("@/lib/desktop/attention").then(({ reportAttention, reportNotifiesDesktop }) => {
        if (!connection.current()) return;
        if (!reportNotifiesDesktop(d)) return;
        const shown = reportAttention({
          kind: "report", sessionId: sid, key: `always-on-report:${reportId}`,
          title: typeof d?.agent_name === "string" ? d.agent_name : undefined,
          detail: typeof report.title === "string" ? report.title : undefined,
        });
        if (shown) connection.send({ action: "reminder_shown", id: reportId });
      });
    }
    if (typeof sid === "string" && sid) {
      void import("@/lib/chat/conversation-work").then(({ notifyConversationWorkChanged }) => notifyConversationWorkChanged(sid));
    }
  },
  reminder: ({ data: d }, connection) => {
    // A scheduled reminder came due (openprogram/runtime/scheduler/reminders.py).
    const reminderId = typeof d?.id === "string" ? d.id : "";
    const message = typeof d?.message === "string" ? d.message : "";
    if (reminderId && message) {
      const sid = typeof d?.session_id === "string" ? d.session_id : "";
      void import("@/lib/format-utils/toast").then(({ showToast }) =>
        showToast(`⏰ ${message}`, { duration: 15000 }));
      // The desktop App posts the system notification and says so;
      // without that answer the worker posts it itself.
      void import("@/lib/desktop/attention").then(({ reportAttention }) => {
        if (!connection.current()) return;
        const shown = reportAttention({
          kind: "reminder", sessionId: sid, key: `reminder:${reminderId}`,
          title: translateText("Reminder", "提醒"), detail: message,
        });
        if (shown) connection.send({ action: "reminder_shown", id: reminderId });
      });
    }
  },
  memory_writer_failed: ({ data: d }) => {
    // The background memory writer failed in a way its own repairs and
    // retries do not cover (openprogram/state/memory/runtime/writer_status.py);
    // said once per streak.
    const reason = typeof d?.reason_code === "string" ? d.reason_code : "";
    void import("@/components/memory/writer-health").then(({ writerFailureText }) =>
      import("@/lib/format-utils/toast").then(({ showToast }) => showToast(
        translateText("Conversations are not reaching memory: ", "对话没有写进记忆：") + writerFailureText(reason),
        { tone: "error", duration: 12000, link: { label: translateText("Open Memory", "打开记忆"), href: "/memory" } },
      )));
  },
  ...sameFor(["always_on_update", "open_work_update"], ({ data: d }) => {
    // A conversation's wake, report delivery or open work changed
    // (openprogram/runtime/conversation/always_on, openprogram/runtime/conversation/open_work.py).
    const sid = d?.session_id;
    if (typeof sid === "string" && sid) {
      void import("@/lib/chat/conversation-work").then(({ notifyConversationWorkChanged }) => notifyConversationWorkChanged(sid));
    }
  }),
};
