"use client";

/**
 * The microphone of Settings → Voice: which one is used on this device, and a
 * test that shows its level and writes down one phrase, so that a muted
 * microphone, a missing permission and an engine without a key are seen here
 * and not in the middle of a message.
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { VOICE_STRIP_SAMPLES, type VoiceLevel } from "@/components/chat/composer/voice/use-voice-input";
import { STRIP_ROOM, VoiceStrip } from "@/components/chat/composer/voice/voice-controls";
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import { chooseMicrophone, useMicrophoneChoice } from "@/lib/voice/microphone-choice";
import { microphoneErrorText } from "@/lib/voice/microphone-error";
import { VoiceRecorder } from "@/lib/voice/recorder";
import { recognizerProblem, transcribePhrase, unapprovedServices, type VoiceStatus } from "@/lib/voice/speech-service";
import { SettingsRow } from "../settings-ui";
import { SettingsDropdown } from "./general-section";

/** A test without a phrase ends by itself. */
const TEST_MS = 10_000;
/** The name the default has in the list: Radix takes no empty value for an option. */
const DEFAULT = "default";
const SILENT: VoiceLevel[] = Array(VOICE_STRIP_SAMPLES).fill({ level: 0, speaking: false });

/** The microphones the browser names. It names none before a page of this site has used one. */
function useMicrophones(): [MediaDeviceInfo[], () => void] {
  const [found, setFound] = useState<MediaDeviceInfo[]>([]);
  const read = useCallback(() => {
    void navigator.mediaDevices?.enumerateDevices?.()
      .then((all) => {
        const named = all.filter((one) =>
          one.kind === "audioinput" && one.deviceId && one.deviceId !== DEFAULT && one.deviceId !== "communications");
        setFound((shown) => (shown.length || named.length ? named : shown));
      })
      .catch(() => {});
  }, []);
  useEffect(() => {
    read();
    const devices = navigator.mediaDevices as MediaDevices | undefined;
    devices?.addEventListener?.("devicechange", read);
    return () => devices?.removeEventListener?.("devicechange", read);
  }, [read]);
  return [found, read];
}

export function MicrophoneSetting({ status }: { status: VoiceStatus }) {
  const { text } = useTranslation();
  const chosen = useMicrophoneChoice((s) => s.id);
  const [microphones, readMicrophones] = useMicrophones();
  const [phase, setPhase] = useState<"idle" | "recording" | "finishing">("idle");
  const [levels, setLevels] = useState(SILENT);
  const [outcome, setOutcome] = useState<{ message: string; failed: boolean } | null>(null);
  const recorder = useRef<VoiceRecorder | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);

  const end = useCallback(() => {
    clearTimeout(timer.current);
    recorder.current?.cancel();
    recorder.current = null;
    setPhase("idle");
  }, []);
  useEffect(() => end, [end]);

  async function test() {
    end();
    setOutcome(null);
    setLevels(SILENT);
    const fail = (message: string) => { end(); setOutcome({ message, failed: true }); };
    let heard = false;
    const mine = recorder.current = new VoiceRecorder({
      onLevel: (level, speaking) => {
        heard ||= speaking;
        setLevels((shown) => [...shown.slice(1), { level, speaking }]);
      },
      onPhrase: async (wav) => {
        if (recorder.current !== mine) return;
        clearTimeout(timer.current);
        // The microphone closes; `mine` stays the test under way until its words are here.
        mine.cancel();
        const problem = recognizerProblem(status, text);
        if (problem) return fail(text(`The microphone works. ${problem.message}`, `麦克风正常。${problem.message}`));
        setPhase("finishing");
        const unapproved = unapprovedServices(status, status.resolved_engine);
        if (unapproved.length) {
          const allowed = await (await import("@/lib/voice/cloud-consent")).askForCloud(unapproved, text);
          if (recorder.current !== mine) return;
          if (!allowed) {
            end();
            return setOutcome({ message: text("The microphone works. What you said was not sent.", "麦克风正常。你说的话没有发送。"), failed: false });
          }
        }
        try {
          const said = await transcribePhrase(wav, text);
          if (recorder.current !== mine) return;
          end();
          setOutcome(said
            ? { message: text(`Understood: ${said}`, `识别结果：${said}`), failed: false }
            : { message: text("The microphone works, but no words were recognized.", "麦克风正常，但没有识别出文字。"), failed: true });
        } catch (error) {
          if (recorder.current === mine) fail(error instanceof Error ? error.message : String(error));
        }
      },
      onEnded: () => { if (recorder.current === mine) fail(text("The microphone was disconnected.", "麦克风已断开。")); },
    }, undefined, true);
    setPhase("recording");
    try {
      await mine.start();
    } catch (error) {
      mine.cancel();
      if (recorder.current === mine) fail(microphoneErrorText(error, text));
      return;
    }
    if (recorder.current !== mine) return mine.cancel();
    readMicrophones();
    timer.current = setTimeout(() => fail(heard
      ? text("The microphone hears a sound without a pause, so no phrase ended. Try a quieter place, or another microphone.",
        "麦克风一直有声音，没有停顿，无法断句。请换一个安静的地方，或换一个麦克风。")
      : text("Nothing was heard. The microphone may be muted, or another one is meant.",
        "没有听到声音。麦克风可能已静音，或者应该选另一个。")), TEST_MS);
  }

  const connected = microphones.some((one) => one.deviceId === chosen);
  const options = [
    { value: DEFAULT, label: text("System default", "系统默认") },
    ...microphones.map((one, at) => ({ value: one.deviceId, label: one.label || text(`Microphone ${at + 1}`, `麦克风 ${at + 1}`) })),
    ...(chosen && !connected ? [{ value: chosen, label: text("Not connected", "未连接") }] : []),
  ];
  return (
    <>
      <SettingsRow
        label={text("Microphone", "麦克风")}
        description={chosen && !connected && microphones.length
          ? text("The chosen microphone is not connected, so the system's default is used.", "所选麦克风没有连接，目前使用系统默认麦克风。")
          : microphones.length
            ? text("For this device. Dictation, voice conversations, Live Control and meetings use it too.",
              "只对这台设备生效，听写、语音对话、实时控制和会议也使用它。")
            : text("Test the microphone once to list the ones that are connected.", "先测试一次麦克风，这里才会列出已连接的麦克风。")}
      >
        <SettingsDropdown
          label={text("Microphone", "麦克风")}
          value={chosen || DEFAULT}
          options={options}
          onChange={(id) => { end(); setOutcome(null); chooseMicrophone(id === DEFAULT ? "" : id); }}
        />
      </SettingsRow>
      <SettingsRow
        label={text("Test the microphone", "测试麦克风")}
        description={(
          <span role="status" className={cn(outcome?.failed && "text-danger-soft")}>
            {outcome?.message ?? (phase === "idle"
              ? text("Say a sentence and see what is understood.", "说一句话，看看识别结果。")
              : phase === "recording" ? text("Say a sentence, then pause.", "请说一句话，然后停顿。") : text("Transcribing…", "正在转写…"))}
          </span>
        )}
      >
        <div className="flex items-center gap-2">
          {phase === "recording" ? <div className={STRIP_ROOM}><VoiceStrip state="recording" levels={levels} /></div> : null}
          <Button variant="elevated" size="sm" onClick={() => { if (phase === "idle") void test(); else end(); }}>
            {phase === "idle" ? text("Test", "测试") : text("Stop", "停止")}
          </Button>
        </div>
      </SettingsRow>
    </>
  );
}
