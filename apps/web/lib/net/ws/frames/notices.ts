import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { sameFor, type FrameHandlers } from "./frame";

export const noticeFrames: FrameHandlers = {
  reminder: ({ data: d }) => {
    // A scheduled reminder came due (openprogram/runtime/scheduler/reminders.py).
    const message = typeof d?.message === "string" ? d.message : "";
    if (message) showToast(`⏰ ${message}`, { duration: 15000 });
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
  ...sameFor(["always_on_report", "always_on_update", "open_work_update"], ({ data: d }) => {
    // A conversation's report, wake, report delivery or open work changed
    // (openprogram/runtime/conversation/always_on, openprogram/runtime/conversation/open_work.py).
    const sid = d?.session_id;
    if (typeof sid === "string" && sid) {
      void import("@/lib/chat/conversation-work").then(({ notifyConversationWorkChanged }) => notifyConversationWorkChanged(sid));
    }
  }),
};
