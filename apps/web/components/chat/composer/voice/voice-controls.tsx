"use client";

/**
 * The composer's voice input pieces: a round microphone button in the
 * bottom-left corner of the input box (mirroring the send button in the
 * bottom-right),
 * and, while recording, a live strip before the send button — a dot for
 * every quiet moment, a bar sized by loudness while you speak, newest on
 * the right. Engine, model and language live in Settings → Voice only.
 */
import { useShortcutLabel } from "@/lib/keybindings/use-keybindings";
import { buttonVariants } from "@/components/ui/button";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { SolarIcon } from "@/components/solar-icons";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";

import type { VoiceLevel, VoiceState } from "./use-voice-input";
import styles from "./voice.module.css";

export function MicButton({ state, onToggle, sending = false }: {
  state: VoiceState;
  onToggle: () => void;
  sending?: boolean;
}) {
  const { text } = useTranslation();
  const holdKey = useShortcutLabel("input.voice");
  const submitKey = useShortcutLabel("input.submit");
  const active = state === "recording" || state === "starting";
  const label = active
    ? text("Stop voice input", "停止语音输入")
    : state === "finishing"
      ? sending
        ? text("Transcribing and sending…", "正在转写并发送…")
        : text("Transcribing…", "正在转写…")
      : text("Voice input", "语音输入");
  return (
    <HoverTip
      label={
        <TipBody
          title={label}
          detail={active
            ? submitKey
              ? text(`${submitKey} finishes and sends · Esc discards.`, `按 ${submitKey} 停止并发送 · 按 Esc 放弃。`)
              : text("Esc discards this recording.", "按 Esc 放弃这段录音。")
            : holdKey
              ? text(`Click, or hold ${holdKey} while typing. Text stays in the box to edit.`,
                `点击，或在输入时按住 ${holdKey}。文字留在输入框里，可以改完再发。`)
              : text("Click to talk. Text stays in the box to edit.", "点击说话。文字留在输入框里，可以改完再发。")}
        />
      }
    >
      <button
        type="button"
        className={cn(buttonVariants({ variant: "ghost", size: "icon-sm" }), styles.micBtn)}
        data-composer-mic=""
        data-state={state}
        aria-pressed={active}
        aria-label={label}
        disabled={state === "finishing"}
        onMouseDown={(event) => event.preventDefault()}
        onClick={onToggle}
      >
        <SolarIcon name="microphone-2" size={16} fit="fill" aria-hidden="true" />
      </button>
    </HoverTip>
  );
}

/** Room for a VoiceStrip outside the composer, whose tokens place it otherwise. */
export const STRIP_ROOM = "relative h-(--ui-button-h-sm) w-[98px] shrink-0 [--composer-action-gap:-28px] [--composer-action-inset:0px] [--composer-action-size:28px] [--composer-action-top:0px]";

export function VoiceStrip({ state, levels, sending = false, modelProgress = null }: {
  state: VoiceState;
  levels: VoiceLevel[];
  sending?: boolean;
  /** How much of the speech model is here, 0 to 1, while the phrases wait for it. */
  modelProgress?: number | null;
}) {
  const { text } = useTranslation();
  if (state === "idle") return null;
  if (state === "finishing") {
    return (
      <div className={styles.strip} role="status" data-voice-strip="">
        <span className={styles.finishing}>
          {modelProgress !== null
            ? text(`Downloading ${Math.round(modelProgress * 100)}%`, `正在下载 ${Math.round(modelProgress * 100)}%`)
            : sending ? text("Sending…", "转写并发送…") : text("Transcribing…", "正在转写…")}
        </span>
      </div>
    );
  }
  return (
    <div className={styles.strip} role="status" data-voice-strip="" aria-label={text("Listening", "正在听")}>
      {levels.map((sample, index) =>
        sample.speaking ? (
          <i
            key={index}
            className={styles.bar}
            style={{
              clipPath: `inset(${Math.max(0, (18 - (4 + sample.level * 14)) / 2).toFixed(2)}px 0 round var(--radius-2xs))`,
            }}
          />
        ) : (
          <i key={index} className={styles.dot} />
        ),
      )}
    </div>
  );
}
