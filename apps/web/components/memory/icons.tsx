"use client";

/**
 * Small icons + the colored TypeBadge used in the Memory page
 * tree row and preview header.
 */

import { SolarIcon } from "@/components/solar-icons";
import styles from "./memory-page.module.css";

export const TYPE_COLORS: Record<string, string> = {
  concept: "var(--accent-purple)",
  entity: "var(--accent-blue)",
  event: "var(--accent-yellow)",
  relation: "var(--accent-green)",
  procedure: "var(--accent-cyan)",
  user: "var(--lane-8)",
  source: "var(--accent-orange)",
  query: "var(--lane-10)",
  synthesis: "var(--lane-13)",
  attribute: "var(--text-secondary)",
  meta: "var(--accent-red)",
  index: "var(--lane-3)",
};

export function TypeBadge({ type }: { type: string }) {
  if (!type) return null;
  const color = TYPE_COLORS[type.toLowerCase()] ?? "var(--text-secondary)";
  return (
    <span
      className={styles.typeBadge}
      style={{
        background: `color-mix(in srgb, ${color} 14%, transparent)`,
        color,
        borderColor: `color-mix(in srgb, ${color} 32%, transparent)`,
      }}
    >
      {type}
    </span>
  );
}

export function DocIcon({ className, size = 16 }: { className?: string; size?: number }) {
  return <SolarIcon name="file-text" size={size} motionPreset="none" className={className} aria-hidden="true" />;
}

export function ClockIcon({ className, size = 16 }: { className?: string; size?: number }) {
  return <SolarIcon name="clock-circle" size={size} motionPreset="none" className={className} aria-hidden="true" />;
}

