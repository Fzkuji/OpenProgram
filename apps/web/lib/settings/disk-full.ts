/** Something could not be saved because the disk is full: the notice about it is read at once
 *  (components/settings/disk-notices.tsx). */
export const DISK_FULL_EVENT = "op:disk-full";

/** The sentence for a message, a retry or an edit refused with `code`, and that notice; undefined for
 *  every other reason. The Worker's own sentence is English. */
export function diskFullRefusal(code: unknown, text: (...variants: string[]) => string): string | undefined {
  if (code !== "disk_full") return undefined;
  window.dispatchEvent(new CustomEvent(DISK_FULL_EVENT));
  return text(
    "The disk is full, so nothing was sent. Free some space, for example in Settings, Storage, then try again.",
    "磁盘已满，未发送任何内容。请先释放空间（例如在“设置”的“存储”里），然后重试。");
}
