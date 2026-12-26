import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";

/** Whether the microphone opens without asking the user: it is allowed already, and there is one. */
export async function microphoneReady(): Promise<boolean> {
  try {
    const bridge = desktopBridge();
    // In the App the page may always use it, whatever the system says: only the main process knows the system's answer.
    const allowed = bridge
      ? (await bridge.liveControl?.getHandoff?.())?.microphoneGranted === true
      : (await navigator.permissions.query({ name: "microphone" as PermissionName })).state === "granted";
    return allowed && (await navigator.mediaDevices.enumerateDevices()).some((device) => device.kind === "audioinput");
  } catch {
    return false;
  }
}
