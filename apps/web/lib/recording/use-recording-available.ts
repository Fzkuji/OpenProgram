import { useApplicationList } from "@/lib/net/application-list";
import { recordingEnabled } from "@/lib/recording/recording-application";
import { useDesktopBridge } from "@/lib/desktop/use-desktop-bridge";

/** Recording the whole computer needs its capture backend, which exists on macOS only. */
export function useRecordingAvailable(): boolean {
  const bridge = useDesktopBridge();
  return !!bridge?.recording && bridge.platform === "darwin";
}

/** Whether a task can be shown once in the App's browser: in the desktop App,
 *  on any system, while the recorder's application is enabled. */
export function useShowOnceAvailable(): boolean {
  const { builtin } = useApplicationList();
  return useDesktopBridge()?.recording?.browser === true && recordingEnabled(builtin);
}
