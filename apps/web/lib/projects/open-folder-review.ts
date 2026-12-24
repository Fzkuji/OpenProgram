/** Opening the review of the files a chat's folder brings from outside its notice: `/trust`, the command palette. */
const EVENT = "op:review-folder";

/** Show the review of `chat`'s folder, the focused one's for null. False when no composer shows a chat. */
export function openFolderReview(chat: string | null): boolean {
  return !window.dispatchEvent(new CustomEvent(EVENT, { cancelable: true, detail: chat }));
}

export function onOpenFolderReview(chat: string | null, open: () => void): () => void {
  const listen = (event: Event) => {
    const wanted = (event as CustomEvent<string | null>).detail;
    if (event.defaultPrevented || (wanted && chat && wanted !== chat)) return;
    event.preventDefault();
    open();
  };
  window.addEventListener(EVENT, listen);
  return () => window.removeEventListener(EVENT, listen);
}
