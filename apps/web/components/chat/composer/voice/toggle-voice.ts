import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";
import { endVoiceConversation, startVoiceConversation, useVoiceConversation } from "@/lib/voice/on-demand";

/** Start a voice conversation with `chat`, or end the one it has: the shortcut and `/voice`. */
export function toggleVoiceConversation(chat: string): void {
  if (useVoiceConversation.getState().chat === chat) {
    void endVoiceConversation();
    return;
  }
  if (useLiveControlStore.getState().active) {
    showToast(translateText("Live Control uses the microphone. End it first.", "实时控制正在使用麦克风，请先结束它。"), { tone: "warn" });
    return;
  }
  void startVoiceConversation(chat);
}
