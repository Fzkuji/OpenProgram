/**
 * Remove a recording that waits in a composer. It was never sent, so nothing
 * else shows it: its steps and pictures are deleted, after a question. One
 * taken from the list of recordings goes back there.
 */
import { confirmAction } from "@/components/ui/confirm-dialog";
import type { RecordingSummary } from "@/lib/desktop/bridge/bridge-api";
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";
import { useRecordingStore } from "@/lib/recording/recording-store";

export async function discardRecording(composer: string, recording: RecordingSummary): Promise<void> {
  if (recording.saved) {
    useRecordingStore.getState().setPending(composer, null);
    return;
  }
  if (recording.steps && !(await confirmAction({
    title: translateText("Delete this recording?", "删除这次录制？"),
    description: translateText("Its steps and pictures are deleted from this computer. This cannot be undone.", "它的步骤和截图会从这台电脑上删除。此操作无法撤销。"),
    confirmLabel: translateText("Delete", "删除"),
    destructive: true,
  }))) return;
  const { pending, setPending } = useRecordingStore.getState();
  if (pending[composer]?.id === recording.id) setPending(composer, null);
  const response = await fetch(`/api/recordings/${encodeURIComponent(recording.id)}/discard`, { method: "POST" }).catch(() => null);
  if (!response || (!response.ok && response.status !== 404)) {
    showToast(translateText(`The files of the recording were not deleted. They are in recordings/${recording.id}.`,
      `录制的文件没有删除，位于 recordings/${recording.id}。`), { tone: "error" });
  }
}
