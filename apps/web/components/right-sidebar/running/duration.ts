/** How long something ran, in words. Apart from the other words of the
 *  Running panel, so a card in the chat brings no more code than this. */
import { whenChanges } from "@/lib/clock/use-now";
import type { Text } from "./running-rows";

/** When `duration` of a running time next reads differently. */
export const DURATION_CADENCE = whenChanges(elapsed => duration(elapsed / 1000, en => en));

export function duration(seconds: number, text: Text): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return text(`${s} s`, `${s} 秒`);
  const m = Math.round(s / 60);
  if (m < 60) return text(`${m} min`, `${m} 分钟`);
  const h = Math.floor(m / 60), rest = m % 60;
  return rest ? text(`${h} h ${rest} min`, `${h} 小时 ${rest} 分`) : text(`${h} h`, `${h} 小时`);
}
