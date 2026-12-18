import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";

/** Recording needs the desktop shell's bar, which exists on macOS only. */
export function useRecordingAvailable(): boolean {
  const bridge = useDesktopBridge();
  return !!bridge?.recording && bridge.platform === "darwin";
}
