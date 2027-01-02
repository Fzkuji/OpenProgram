"use client";

/**
 * Before a demonstration recording starts: what is recorded, the
 * microphone switch and input device, and Start. A missing system grant
 * is shown with a button that opens the right settings pane. The
 * composer shows it as a dialog; the Workflow Recording window shows the
 * same setup on its page.
 */
import { useEffect, useState } from "react";
import { Camera, EyeOff, Mic, MousePointerClick } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { SimpleSelect } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { currentReturnPath, openPermissionsSettings } from "@/lib/access/open-permissions-settings";
import { useTranslation } from "@/lib/i18n";
import { startRecording, type RecordingStartError } from "@/lib/recording/recording-store";
import { unapprovedServices, type VoiceStatus } from "@/lib/voice/speech-service";

const MIC_PREF = "openprogram.recording.mic";

function readMicPref(): boolean {
  try {
    return localStorage.getItem(MIC_PREF) !== "0";
  } catch {
    return true;
  }
}

/** The setup's state and Start. `onStarted` runs once the recording is live.
 *  With `browser` the App's browser is recorded instead of the whole computer:
 *  it runs then too and answers with the new chat the recording is for. */
export function useRecordSetup(composer: string, onStarted: () => void, onNavigateToPermissions?: () => void,
  browser?: () => string) {
  const { text } = useTranslation();
  const [mic, setMic] = useState(readMicPref);
  const [devices, setDevices] = useState<{ value: string; label: string }[]>([]);
  const [deviceId, setDeviceId] = useState("");
  // null until the Worker has answered, or when it could not.
  const [voice, setVoice] = useState<VoiceStatus | null>(null);
  const engine = voice && !!voice.resolved_engine;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<RecordingStartError | null>(null);

  useEffect(() => {
    let live = true;
    fetch("/api/voice/status").then(async (r) => await r.json() as VoiceStatus | null)
      .then((status) => { if (live) setVoice(status ?? {}); })
      .catch(() => { if (live) setVoice(null); });
    navigator.mediaDevices?.enumerateDevices?.().then((list) => {
      if (!live) return;
      const inputs = list.filter((d) => d.kind === "audioinput" && d.deviceId && d.deviceId !== "default");
      setDevices(inputs.map((d, i) => ({ value: d.deviceId, label: d.label || `${text("Microphone", "麦克风")} ${i + 1}` })));
    }).catch(() => {});
    return () => { live = false; };
  }, [text]);

  const narration = mic && engine !== false;

  const start = async () => {
    setBusy(true);
    setError(null);
    try {
      localStorage.setItem(MIC_PREF, mic ? "1" : "0");
    } catch {
      /* the choice is only a convenience */
    }
    // Asked here: the floating bar that records the microphone has no room for a question.
    const unapproved = narration ? unapprovedServices(voice, voice?.resolved_engine) : [];
    const allowed = !unapproved.length
      || await (await import("@/lib/voice/cloud-consent")).askForCloud(unapproved, text);
    const failed = await startRecording(composer, { mic: narration && allowed, deviceId: deviceId || undefined, browser });
    setBusy(false);
    if (failed) {
      setError(failed);
      if (failed.capability && openPermissionsSettings(
        { capabilities: [failed.capability], returnTo: currentReturnPath(), source: "recording" },
        { auto: true },
      )) {
        onNavigateToPermissions?.();
      }
    } else {
      onStarted();
    }
  };

  const openSettings = () => {
    if (!error?.capability) return;
    openPermissionsSettings({
      capabilities: [error.capability],
      returnTo: currentReturnPath(),
      source: "recording",
    });
    onNavigateToPermissions?.();
  };

  const narrationRow = {
    icon: <Mic className="size-4" />,
    title: text("Your narration", "你的讲解"),
    detail: text("Transcribed to text as you speak. The audio is not kept.", "边说边转成文字，不保存音频。"),
  };
  const rows = browser ? [
    {
      icon: <MousePointerClick className="size-4" />,
      title: text("What you do on web pages", "你在网页上的操作"),
      detail: text("Pages you open, controls you press and what you enter, in the App's web tabs you look at.",
        "你查看的 App 网页标签里打开的页面、按下的控件和填写的内容。"),
    },
    {
      icon: <Camera className="size-4" />,
      title: text("Pictures of the page", "页面截图"),
      detail: text("At a click, so the agent sees what was there.", "在点击时截取，让 Agent 看到当时的页面。"),
    },
    narrationRow,
    {
      icon: <EyeOff className="size-4" />,
      title: text("Never recorded", "不会记录"),
      detail: text("Passwords, one-time codes, card numbers, and anything outside these web tabs.",
        "密码、一次性验证码、卡号，以及这些网页标签以外的任何内容。"),
    },
  ] : [
    {
      icon: <MousePointerClick className="size-4" />,
      title: text("Clicks, keys and typed text", "点击、按键和输入的文字"),
      detail: text("With the app, window and control each one went to.", "以及它们所在的应用、窗口和控件。"),
    },
    {
      icon: <Camera className="size-4" />,
      title: text("Screenshots", "截图"),
      detail: text("After clicks and Return, without OpenProgram's own windows.", "在点击和回车之后截取，不含 OpenProgram 自己的窗口。"),
    },
    narrationRow,
    {
      icon: <EyeOff className="size-4" />,
      title: text("Never recorded", "不会记录"),
      detail: text("Passwords, password managers and anything in OpenProgram.", "密码、密码管理器，以及 OpenProgram 里的操作。"),
    },
  ];

  return { text, mic, setMic, devices, deviceId, setDeviceId, engine, busy, error, start, openSettings, rows };
}

/** What is recorded, the microphone choice and any start error. */
export function RecordSetupFields({ setup }: { setup: ReturnType<typeof useRecordSetup> }) {
  const { text, mic, setMic, devices, deviceId, setDeviceId, engine, busy, error, openSettings, rows } = setup;
  return (
    <>
      <ul className="flex flex-col gap-3 py-1">
        {rows.map((row) => (
          <li key={row.title} className="flex items-start gap-3">
            <span className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-md bg-muted text-text-muted">
              {row.icon}
            </span>
            <span className="min-w-0">
              <span className="block text-fs-base font-medium text-text-primary">{row.title}</span>
              <span className="block text-fs-xs text-text-muted">{row.detail}</span>
            </span>
          </li>
        ))}
      </ul>

      <div className="flex flex-col gap-2 rounded-lg border border-border p-3">
        <label className="flex items-center justify-between gap-3 text-fs-base">
          <span>{text("Narrate with the microphone", "用麦克风讲解")}</span>
          <Switch checked={mic} onCheckedChange={setMic} disabled={busy} />
        </label>
        {mic && devices.length > 1 ? (
          <SimpleSelect
            className="max-w-none"
            value={deviceId}
            onValueChange={setDeviceId}
            aria-label={text("Microphone", "麦克风")}
            options={[{ value: "", label: text("The microphone of Settings → Voice", "设置 → 语音 里的麦克风") }, ...devices]}
          />
        ) : null}
        {mic && engine === false ? (
          <p className="text-fs-xs text-text-muted">
            {text(
              "No speech engine is set up, so narration is off. Choose one in Settings → Voice.",
              "还没有可用的语音识别服务，讲解不会录制。请在 设置 → 语音 里选择。",
            )}
          </p>
        ) : null}
      </div>

      {error ? (
        <div className="flex items-start justify-between gap-3 rounded-lg border border-destructive/40 bg-destructive/5 p-3 text-fs-xs text-destructive">
          <span>{error.message}</span>
          {error.capability ? (
            <Button type="button" variant="elevated" onClick={openSettings}>
              {text("Open Permissions", "前往权限设置")}
            </Button>
          ) : null}
        </div>
      ) : null}
    </>
  );
}

export function RecordDialog({ composer, onClose }: { composer: string; onClose(): void }) {
  const setup = useRecordSetup(composer, onClose, onClose);
  const { text, busy, start } = setup;
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
      <DialogContent className="sm:max-w-[440px]">
        <DialogHeader>
          <DialogTitle>{text("Record a workflow", "录制 Workflow")}</DialogTitle>
          <DialogDescription>
            {text(
              "Do the task once, the way you always do it. The agent turns the recording into a workflow and asks about anything unclear.",
              "按平时的做法把这件事做一遍。agent 会把录制做成 workflow，不清楚的地方会先问你。",
            )}
          </DialogDescription>
        </DialogHeader>

        <RecordSetupFields setup={setup} />

        <DialogFooter>
          <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>
            {text("Cancel", "取消")}
          </Button>
          <Button type="button" disabled={busy} onClick={start}>
            {busy ? text("Starting…", "正在开始…") : text("Start recording", "开始录制")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
