/**
 * The question `voice.cloud_policy = ask_before_cloud` asks before sound or
 * text goes to a cloud speech service for the first time. The Worker refuses
 * such a request by itself; asking first loses nothing that was said.
 */
import { jsonFetch } from "../net/fetch-client.ts";
import { showToast } from "../format-utils/toast.ts";
import { refreshSettings } from "../prefs/settings-cache.ts";
import { VOICE_STATUS_URL } from "../settings/settings-urls.ts";
import { serviceNames, VOICE_SETTINGS, type Text } from "./speech-service.ts";

/** Whether the services in `ids` (unapprovedServices) may be used; a yes is kept by the Worker. */
export async function askForCloud(ids: string[], text: Text): Promise<boolean> {
  const names = serviceNames(ids, text);
  const { confirmAction } = await import("@/components/ui/confirm-dialog");
  const allowed = await confirmAction({
    title: text(`Use ${names} for speech?`, `使用 ${names} 处理语音？`),
    description: text(
      `What you say or have read aloud is sent to ${names}. OpenProgram does not ask again; Settings → Voice takes the permission back.`,
      `你说的话或要朗读的文字会发送给 ${names}。以后不再询问，可以在 设置 → 语音 里撤销授权。`,
    ),
    confirmLabel: text(`Allow ${names}`, `允许 ${names}`),
  });
  if (!allowed) return false;
  try {
    for (const provider of ids) {
      await jsonFetch("/api/voice/cloud-consent", { method: "POST", body: JSON.stringify({ provider }) });
    }
  } catch (error) {
    const reason = error instanceof Error ? error.message : String(error);
    showToast(text(`The permission was not saved: ${reason}`, `授权没有保存：${reason}`), {
      tone: "error", link: { label: text("Settings", "设置"), href: VOICE_SETTINGS },
    });
    return false;
  }
  await refreshSettings(VOICE_STATUS_URL);
  return true;
}
