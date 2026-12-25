"use client";

import { memo, useEffect, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { noticeForPrompt } from "@/lib/live-control/confirmations";
import { remainingConfirmSeconds } from "@/lib/live-control/live-control-application";
import { liveControlNoticeText, liveControlQuestion, liveControlRefusal } from "@/lib/live-control/live-control-text";
import { isWindowsPlatform } from "@/lib/shortcut-keys";
import { cn } from "@/lib/utils";
import { canShowLiveControlDecision, useLiveControlStore, watchDecisionDeadline } from "@/lib/live-control/live-control-store";

import styles from "./live-control-strip.module.css";

function ConfirmationCountdown({ deadline }: { deadline: number }) {
  const { text } = useTranslation();
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => clearInterval(timer);
  }, []);
  const secs = remainingConfirmSeconds({ deadline_at: deadline }, now);
  return text(`${secs}s left`, `剩余 ${secs} 秒`);
}

// MotionDrawer unmounts at the end of the fade. Keep the last committed
// content until then, without reading or mutating refs during render.
const DecisionBody = memo(function DecisionBody({ tone, children }: {
  tone: "risk" | "neutral";
  children: React.ReactNode;
}) {
  return <div className={cn(styles.decisionCard, "max-[680px]:flex-wrap")} data-tone={tone} role="alert">{children}</div>;
}, (_, next) => next.children === null);

/**
 * In-chat Live Control decision card docked in `.decisionColumn` above
 * `EnvironmentRow`. Appears ONLY when a real user decision is required:
 *  - high-risk physical action confirmation (delete / send / submit)
 *  - missing macOS Screen Recording or Accessibility permission
 *  - a program Live Control has not operated before
 *  - native dialog requiring a foreground click
 *  - a step that was not sent, and why
 *  - dismissible error notice
 */
export function LiveControlDecision() {
  const { text } = useTranslation();
  const surfaceAllowsDecision = useLiveControlStore(canShowLiveControlDecision);
  const snapshot = useLiveControlStore((s) => s.snapshot);
  const missingPermission = useLiveControlStore((s) => s.missingPermission);
  const needsDrive = useLiveControlStore((s) => s.needsDrive);
  const confirmNotice = useLiveControlStore((s) => noticeForPrompt(s.snapshot, s.confirmNotice));
  const errorMsg = useLiveControlStore((s) => s.errorMsg);
  const seenError = useLiveControlStore((s) => s.seenError);
  const respondToConfirmation = useLiveControlStore((s) => s.respondToConfirmation);
  const approveForegroundClick = useLiveControlStore((s) => s.approveForegroundClick);
  const dismissNeedsDrive = useLiveControlStore((s) => s.dismissNeedsDrive);
  const openSystemSettings = useLiveControlStore((s) => s.openSystemSettings);
  const clearError = useLiveControlStore((s) => s.clearError);
  const stop = useLiveControlStore((s) => s.stop);
  const closeNotice = useLiveControlStore((s) => s.closeNotice);
  const notice = useLiveControlStore((s) => (s.snapshot?.notice && s.snapshot.notice.at !== s.seenNotice ? s.snapshot.notice : null));

  useEffect(() => watchDecisionDeadline(snapshot), [snapshot]);

  const pendingConfirm = snapshot?.pending_confirmations?.[0] ?? null;
  const sessionError = snapshot?.error && snapshot.error !== seenError ? String(snapshot.error) : "";
  const effectiveError = errorMsg || liveControlRefusal(sessionError) || sessionError;
  const visible = surfaceAllowsDecision
    && Boolean(pendingConfirm || missingPermission || needsDrive || effectiveError || notice);

  let tone: "risk" | "neutral" = "neutral";
  let content: React.ReactNode = null;

  if (snapshot && pendingConfirm?.kind === "program") {
    const app = pendingConfirm.app || text("this program", "该程序");
    const answer = (approved: boolean, always = false) =>
      void respondToConfirmation(snapshot.id, pendingConfirm.id, approved, always);
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="cursor" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1 max-[680px]:basis-4/5">
          <div className={styles.decisionTitle}>
            {text(`Let Live Control operate ${app}?`, `允许实时控制操作 ${app}？`)}
          </div>
          <div className={styles.decisionSub}>
            {pendingConfirm.can_always
              ? text("Always allow is kept in Settings → Permissions.", "“始终允许”会保存到 设置 → 权限。")
              : text("The answer holds until Live Control ends.", "本次实时控制期间有效。")}
            {" · "}<ConfirmationCountdown key={snapshot.id + "/" + pendingConfirm.id} deadline={pendingConfirm.deadline_at} />
          </div>
          {confirmNotice?.text ? <div className={styles.decisionNotice}>{confirmNotice.text}</div> : null}
        </div>
        <div className="flex shrink-0 items-center gap-1.5 max-[680px]:ml-auto">
          <Button type="button" variant="elevated" size="sm" disabled={confirmNotice?.pending} onClick={() => answer(false)}>
            {text("Don't allow", "不允许")}
          </Button>
          {pendingConfirm.can_always ? (
            <Button type="button" variant="elevated" size="sm" disabled={confirmNotice?.pending} onClick={() => answer(true, true)}>
              {text("Always allow", "始终允许")}
            </Button>
          ) : null}
          <Button type="button" variant="default" size="sm" disabled={confirmNotice?.pending} onClick={() => answer(true)}>
            {text("Allow", "允许")}
          </Button>
        </div>
      </>
    );
  } else if (snapshot && pendingConfirm) {
    tone = "risk";
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="danger-triangle" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1 max-[680px]:basis-4/5">
          <div className={styles.decisionTitle}>
            {liveControlQuestion(pendingConfirm)}
          </div>
          <div className={styles.decisionSub}>
            {pendingConfirm.command} · <ConfirmationCountdown
              key={snapshot.id + "/" + pendingConfirm.id} deadline={pendingConfirm.deadline_at}
            />
          </div>
          {confirmNotice?.text ? (
            <div className={styles.decisionNotice}>{confirmNotice.text}</div>
          ) : null}
        </div>
        <div className="flex shrink-0 items-center gap-1.5 max-[680px]:ml-auto">
          <Button
            type="button"
            variant="elevated"
            size="sm"
            disabled={confirmNotice?.pending}
            onClick={() => void respondToConfirmation(snapshot.id, pendingConfirm.id, false)}
          >
            {text("Cancel", "取消")}
          </Button>
          <Button
            type="button"
            variant="destructive"
            size="sm"
            disabled={confirmNotice?.pending}
            onClick={() => void respondToConfirmation(snapshot.id, pendingConfirm.id, true)}
          >
            {text("Allow", "允许执行")}
          </Button>
        </div>
      </>
    );
  } else if (missingPermission) {
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="shield-check" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1 max-[680px]:basis-4/5">
          <div className={styles.decisionTitle}>
            {text("macOS permission needed", "需要授予 macOS 系统权限")}
          </div>
          <div className={styles.decisionSub}>{missingPermission.reason}</div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5 max-[680px]:ml-auto">
          <Button type="button" variant="elevated" size="sm" onClick={() => void stop()}>
            {text("Close", "关闭")}
          </Button>
          <Button
            type="button"
            variant="default"
            size="sm"
            onClick={() => void openSystemSettings(missingPermission.capability)}
          >
            {text("Open System Settings", "打开系统设置")}
          </Button>
        </div>
      </>
    );
  } else if (needsDrive) {
    const appName = snapshot?.target_app?.trim() || text("This window", "当前窗口");
    const windows = isWindowsPlatform();
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="cursor" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1 max-[680px]:basis-4/5">
          <div className={styles.decisionTitle}>
            {windows
              ? text(`${appName} takes only the real mouse and keyboard`, `${appName}只接受真实的鼠标和键盘输入`)
              : text(`${appName} needs a foreground click`, `${appName} 的当前弹窗需要前台点击`)}
          </div>
          <div className={styles.decisionSub}>
            {windows
              ? text("You were using them, so nothing was sent. Hand them over? Move the mouse anytime to take back control.",
                "你正在使用它们，因此没有发送操作。是否交给实时控制？随时移动鼠标即可接管。")
              : text("Allow clicking this dialog? Move mouse anytime to take back control.", "允许操作这个弹窗？执行时移动鼠标可随时接管。")}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5 max-[680px]:ml-auto">
          <Button type="button" variant="elevated" size="sm" onClick={() => void dismissNeedsDrive()}>
            {text("Cancel", "取消")}
          </Button>
          <Button type="button" variant="default" size="sm" onClick={() => void approveForegroundClick()}>
            {windows ? text("Hand over", "交给实时控制") : text("Allow click", "允许点击")}
          </Button>
        </div>
      </>
    );
  } else if (effectiveError) {
    tone = "risk";
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="danger-triangle" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1 max-[680px]:basis-4/5">
          <div className={styles.decisionTitle}>{text("Live Control", "实时控制")}</div>
          <div className={styles.decisionSub}>{effectiveError}</div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5 max-[680px]:ml-auto">
          <Button type="button" variant="elevated" size="sm" onClick={clearError}>
            {text("Dismiss", "知道了")}
          </Button>
        </div>
      </>
    );
  } else if (notice) {
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="danger-triangle" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1 max-[680px]:basis-4/5">
          <div className={styles.decisionTitle}>{notice.code === "no_input_monitor" || notice.code === "hold_ended"
            ? text("Live Control", "实时控制") : text("A step was not sent", "有一步操作没有发送")}</div>
          <div className={styles.decisionSub}>{liveControlNoticeText(notice)}</div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5 max-[680px]:ml-auto">
          <Button type="button" variant="elevated" size="sm" onClick={closeNotice}>
            {text("Dismiss", "知道了")}
          </Button>
        </div>
      </>
    );
  }

  return (
    <MotionDrawer open={visible} slidePx={6}>
      <div className="mx-auto mb-2.5 max-w-[var(--chat-column-max)]" data-live-control-decision="" inert={!visible}>
        <DecisionBody tone={tone}>{visible ? content : null}</DecisionBody>
      </div>
    </MotionDrawer>
  );
}
