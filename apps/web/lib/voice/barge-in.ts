/**
 * Tells the user's voice from the assistant's own, which the microphone hears
 * too when it comes from loudspeakers. The browser's echo cancellation removes
 * audio the page plays; a system voice is spoken outside the page and may
 * remain. Its loudness is learned while it plays, and only a voice clearly
 * louder than that, for a quarter of a second, counts as the user's.
 * Pure: one call per microphone frame (64 ms).
 */

/** Frames the assistant's voice is still in the room after it ended. */
const TAIL = 5;
/** Frames of a voice that are only listened to, to learn its loudness. */
const LEARN = 8;
/** How much louder than the echo the user is, on the 0..1 scale (7 dB). */
const MARGIN = 0.15;
/** Frames the louder voice must last: a click or a cough is shorter. */
const ONSET = 4;

export class BargeIn {
  private echo = 0;
  private heard = 0;
  private louder = 0;
  private sinceVoice = TAIL;

  /** Whether the assistant's voice is in the room. */
  get voiceInAir(): boolean {
    return this.sinceVoice < TAIL;
  }

  /** Take one frame; true when the user began to speak over the assistant. */
  push(level: number, speaking: boolean, sounding: boolean): boolean {
    this.sinceVoice = sounding ? 0 : this.sinceVoice + 1;
    if (!this.voiceInAir) return false;
    this.heard += 1;
    if (!speaking || this.heard <= LEARN || level <= this.echo + MARGIN) {
      this.louder = Math.max(0, this.louder - 1);
      this.echo = Math.max(this.echo * 0.99, level);
      return false;
    }
    this.louder += 1;
    if (this.louder < ONSET) return false;
    this.louder = 0;
    return true;
  }
}
