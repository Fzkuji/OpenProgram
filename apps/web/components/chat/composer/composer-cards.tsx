"use client";

/**
 * What can stand above a chat's input box. Most chats show none of it, so
 * each card's code is a part of its own (components/shell-part.tsx), drawn
 * once the chat has something for it. The draft is no concern of this
 * component: a typed letter draws none of these again.
 */
import { memo } from "react";

import { FolderNotice } from "@/components/folder-trust/folder-notice";
import { shellPart } from "@/components/shell-part";
import { useHarness } from "@/components/chat/top-bar/menus/harness-menu";
import { useBoundChat } from "@/components/chat/top-bar/bound-chat";
import { useLinkNotices } from "@/lib/chat/chat-link/link-notice";
import { useCompare } from "@/lib/chat/compare/compare-state";
import { useSideQuestions } from "@/lib/chat/side-question-state";
import { harnessNeeds } from "@/lib/models/harnesses";
import { useSessionResearch } from "@/lib/research/session-research";
import { useSessionStore } from "@/lib/session-store";
import { hasActiveSubAgents } from "./subagent-fleet-check";
import { useHarnessSetup } from "./harness-sign-in/harness-setup-store";

const SideQuestionPanel = shellPart(() => import("./side-question/side-question-panel").then((m) => m.SideQuestionPanel));
const CompareSetupCard = shellPart(() => import("../compare/compare-setup").then((m) => m.CompareSetupCard));
const ResearchBar = shellPart(() => import("@/components/research/research-bar").then((m) => m.ResearchBar));
const HarnessSignInNotice = shellPart(() => import("./harness-sign-in/harness-sign-in").then((m) => m.HarnessSignInNotice));
const LinkNotice = shellPart(() => import("./state/link-notice").then((m) => m.LinkNotice));
const SubAgentFleetStrip = shellPart(() => import("./subagent-fleet-strip").then((m) => m.SubAgentFleetStrip));

interface ComposerCardsProps {
  /** The conversation; null for a chat with no message yet. */
  sessionId: string | null;
  /** The conversation or the draft. */
  chat: string | null;
  /** False while a function's form has the input box. */
  comparing: boolean;
  pictures: number;
  files: number;
  /** Sends a command as this composer's message. */
  onCommand: (command: string) => void;
}

export const ComposerCards = memo(function ComposerCards({ sessionId, chat, comparing, pictures, files, onCommand }: ComposerCardsProps) {
  const asking = useSideQuestions((s) => Boolean(sessionId && s.open[sessionId]));
  const setup = useCompare((s) => Boolean(chat && s.setups[chat]));
  const research = useSessionResearch(chat);
  const linked = useLinkNotices((s) => Boolean(chat && s.byChat[chat]));
  const activeFleet = useSessionStore((s) =>
    Boolean(sessionId && hasActiveSubAgents(s.messageOrder[sessionId], s.rowsByView[sessionId])),
  );
  return (
    <>
      {asking ? <SideQuestionPanel sessionId={sessionId!} key={sessionId} /> : null}
      {comparing && setup ? <CompareSetupCard chat={chat!} pictures={pictures} files={files} /> : null}
      {research ? <ResearchBar sessionId={chat} onCommand={onCommand} /> : null}
      <HarnessNotice />
      <FolderNotice />
      {linked ? <LinkNotice chat={chat} /> : null}
      {activeFleet ? <SubAgentFleetStrip key={sessionId} sessionId={sessionId!} /> : null}
    </>
  );
});

/** An outside agent that is not ready, or whose commands for this computer are asked for. */
function HarnessNotice() {
  const { chatKey } = useBoundChat();
  const { removed, harness, error, entry } = useHarness();
  const asked = useHarnessSetup((s) => s.open !== null && s.open.chatKey === chatKey);
  return asked || removed || (harness && error) || harnessNeeds(entry) ? <HarnessSignInNotice /> : null;
}
