"use client";

import { memo, useRef } from "react";

import { GoalChip } from "../../badges/goal-chip";
import { ProjectBadge, WorkingDirChips } from "../../top-bar";
import { ChannelChip } from "./chips/channel-chip";
import { CommandsChip } from "./chips/commands-chip";
import { EnvironmentChip } from "./chips/environment-chip";
import { HiddenSecretsChip } from "./chips/hidden-secrets-chip";
import { PrivateChip } from "./chips/private-chip";
import { PreviewChip } from "./chips/preview-chip";
import { WebSurfaceChip } from "./chips/web-surface-chip";
import { WorktreeChip } from "./chips/worktree-chip";
import { useCompactEnvironmentRow } from "./use-compact-environment-row";
import styles from "./environment-row.module.css";

interface EnvironmentRowProps {
  sessionId: string | null;
}

// Memoized: the composer redraws on every keystroke and settings frame;
// the chips read their own state.
export const EnvironmentRow = memo(function EnvironmentRow({ sessionId }: EnvironmentRowProps) {
  const rowRef = useRef<HTMLDivElement | null>(null);
  useCompactEnvironmentRow(rowRef);

  return (
    <div
      ref={rowRef}
      className={`${styles.envChips} -mt-[6px] mb-[4px] min-[761px]:mx-auto min-[761px]:max-w-[min(calc(var(--chat-column-max)_+_12px),calc(100%_-_2_*_var(--composer-column-gutter,var(--chat-column-gutter))_+_12px))] max-[760px]:-mx-[6px] max-[760px]:w-[calc(100%_+_12px)] max-[760px]:max-w-none`}
      data-environment-row
    >
      <PrivateChip />
      <EnvironmentChip />
      {/* Checkout or the branch's own worktree (Codex's Local / Worktree). */}
      <WorktreeChip />
      <ChannelChip />
      <WorkingDirChips mainFolder={ProjectBadge} />
      <PreviewChip />
      <CommandsChip />
      <HiddenSecretsChip />
      <GoalChip />
      {/* Web tab access; restores the floating preview: right-aligned (CSS). */}
      <WebSurfaceChip sessionId={sessionId} />
    </div>
  );
});
