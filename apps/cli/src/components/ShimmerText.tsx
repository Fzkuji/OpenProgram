import React from 'react';
import { Text } from '../runtime/index';
import { getGraphemeSegmenter } from '../runtime/utils/intl.js';
import { useColors } from '../theme/ThemeProvider.js';

export type ShimmerTier = 'base' | 'accent' | 'highlight';

/**
 * Compute per-grapheme shimmer tiers across a 5-cell sweeping band with a
 * short pause between sweeps.
 */
export function shimmerTiers(length: number, phase: number): ShimmerTier[] {
  if (length <= 0) return [];
  const cycle = length + 10;
  const normalized = ((phase % cycle) + cycle) % cycle;
  const center = normalized - 2;
  const tiers: ShimmerTier[] = [];
  for (let i = 0; i < length; i++) {
    const dist = Math.abs(i - center);
    if (dist <= 1.2) tiers.push('highlight');
    else if (dist <= 2.8) tiers.push('accent');
    else tiers.push('base');
  }
  return tiers;
}

export const ShimmerText: React.FC<{ text: string; phase: number }> = ({ text, phase }) => {
  const colors = useColors();
  const graphemes = React.useMemo(
    () => Array.from(getGraphemeSegmenter().segment(text), (s) => s.segment),
    [text],
  );
  const tiers = shimmerTiers(graphemes.length, phase);
  const spans: Array<{ tier: ShimmerTier; text: string }> = [];
  for (let i = 0; i < graphemes.length; i++) {
    const tier = tiers[i] ?? 'base';
    const last = spans[spans.length - 1];
    if (last && last.tier === tier) {
      last.text += graphemes[i]!;
    } else {
      spans.push({ tier, text: graphemes[i]! });
    }
  }
  return (
    <>
      {spans.map((span, idx) => (
        <Text
          key={idx}
          color={
            span.tier === 'highlight'
              ? colors.shimmer.highlight
              : span.tier === 'accent'
                ? colors.shimmer.accent
                : colors.shimmer.base
          }
          bold={span.tier === 'highlight'}
        >
          {span.text}
        </Text>
      ))}
    </>
  );
};
