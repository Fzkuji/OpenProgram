/** Opens a page in the person's own browser: from the desktop app through its bridge, on the web in a new tab. */
import { desktopBridge } from "./bridge/bridge-api";

export function openInBrowser(url: string): void {
  // The address can be one a server or a program behind it gave, such as that of a check.
  if (!/^https?:\/\//i.test(url)) return;
  const bridge = desktopBridge();
  if (bridge) bridge.openExternal(url);
  else window.open(url, "_blank", "noopener,noreferrer");
}
