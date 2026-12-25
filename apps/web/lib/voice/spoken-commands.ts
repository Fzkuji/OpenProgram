/**
 * The few things said in a voice conversation that are commands and not
 * messages. Only a whole utterance counts: "stop" ends the running turn,
 * "stop using tabs" is a message. Live Control matches its commands the same
 * way (programs/applications/live_control/voice_commands.py). Pure, so tests
 * load it as it is.
 */

export type SpokenCommand =
  /** End the running turn. */
  | "stop"
  /** Read no further; the turn goes on. */
  | "silence"
  /** End the voice conversation. */
  | "end";

const COMMANDS: Record<SpokenCommand, readonly string[]> = {
  stop: [
    "stop", "stop it", "stop now", "please stop", "stop please", "stop the task", "cancel that",
    "停", "停下", "停下来", "停止", "停一下", "快停", "请停止", "别做了", "停止任务",
  ],
  silence: [
    "be quiet", "quiet", "stop reading", "stop talking", "silence", "shut up",
    "安静", "别说了", "不用念了", "别念了", "停止朗读",
  ],
  end: [
    "end conversation", "end the conversation", "end voice conversation", "stop listening", "goodbye",
    "结束对话", "结束语音对话", "结束语音", "不用听了", "再见",
  ],
};

/** `text` without spaces, punctuation and case: how two utterances are compared. */
export function spokenKey(text: string): string {
  return text.normalize("NFKC").replace(/[\s\p{P}\p{S}\p{C}]+/gu, "").toLowerCase();
}

const BY_KEY = new Map(
  (Object.entries(COMMANDS) as [SpokenCommand, readonly string[]][])
    .flatMap(([command, phrases]) => phrases.map((phrase) => [spokenKey(phrase), command] as const)),
);

export function spokenCommand(text: string): SpokenCommand | null {
  return BY_KEY.get(spokenKey(text)) ?? null;
}
