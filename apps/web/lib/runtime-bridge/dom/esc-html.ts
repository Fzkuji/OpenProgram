/** Escape text for insertion as HTML. Kept apart from markdown-render so
 *  callers that only escape (the sidebar's session handlers) do not pull
 *  marked and KaTeX into the first-load bundle. */
export function escHtml(s: unknown): string {
  if (typeof s !== "string") s = String(s ?? "");
  const div = document.createElement("div");
  div.textContent = s as string;
  return div.innerHTML;
}
