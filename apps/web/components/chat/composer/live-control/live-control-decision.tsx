"use client";

import { useEffect, useRef, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { remainingConfirmSeconds } from "@/lib/live-control/live-control-application";
import { useLiveControlStore } from "@/lib/live-control/live-control-store";

import styles from "./live-control-strip.module.css";

/**
 * In-chat Live Control decision card docked in `.decisionColumn` above
 * `EnvironmentRow`. Appears ONLY when a real user decision is required:
 *  - high-risk physical action confirmation (delete / send / submit)
 *  - missing macOS Screen Recording or Accessibility permission
 *  - native dialog requiring a foreground click
 *  - dismissible error notice
 */
export function LiveControlDecision() {
  const { text } = useTranslation();
  const active = useLiveControlStore((s) => s.active);
  const floatingSurface = useLiveControlStore((s) => s.floatingSurface);
  const floatingRemote = useLiveControlStore((s) => s.floatingRemote);
  const floatingRevealed = useLiveControlStore((s) => s.floatingRevealed);
  const snapshot = useLiveControlStore((s) => s.snapshot);
  const missingPermission = useLiveControlStore((s) => s.missingPermission);
  const needsDrive = useLiveControlStore((s) => s.needsDrive);
  const confirmNotice = useLiveControlStore((s) => s.confirmNotice);
  const errorMsg = useLiveControlStore((s) => s.errorMsg);
  const answerConfirm = useLiveControlStore((s) => s.answerConfirm);
  const approveForegroundClick = useLiveControlStore((s) => s.approveForegroundClick);
  const dismissNeedsDrive = useLiveControlStore((s) => s.dismissNeedsDrive);
  const openSystemSettings = useLiveControlStore((s) => s.openSystemSettings);
  const clearError = useLiveControlStore((s) => s.clearError);
  const stop = useLiveControlStore((s) => s.stop);

  const pendingConfirm = snapshot?.pending_confirmations?.[0] ?? null;
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    if (!pendingConfirm) return;
    setNowMs(Date.now());
    const timer = setInterval(() => setNowMs(Date.now()), 500);
    return () => clearInterval(timer);
  }, [pendingConfirm]);

  const effectiveError = errorMsg || (snapshot?.error ? String(snapshot.error) : "");
  const surfaceAllowsDecision = !floatingRemote && (!floatingSurface || floatingRevealed);
  const visible =
    active
    && surfaceAllowsDecision
    && Boolean(pendingConfirm || missingPermission || needsDrive || effectiveError);

  let tone: "risk" | "neutral" = "neutral";
  let content: React.ReactNode = null;

  if (pendingConfirm) {
    tone = "risk";
    const secs = remainingConfirmSeconds(pendingConfirm, nowMs);
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="danger-triangle" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1">
          <div className={styles.decisionTitle}>
            {pendingConfirm.reason || text("Confirm sensitive desktop action", "确认高危桌面操作")}
          </div>
          <div className={styles.decisionSub}>
            {pendingConfirm.command} · {text(`${secs}s left`, `剩余 ${secs} 秒`)}
          </div>
          {confirmNotice && confirmNotice.confirmId === pendingConfirm.id ? (
            <div className={styles.decisionNotice}>{confirmNotice.text}</div>
          ) : null}
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <Button
            type="button"
            variant="elevated"
            size="sm"
            onClick={() => void answerConfirm(pendingConfirm.id, false)}
          >
            {text("Cancel", "取消")}
          </Button>
          <Button
            type="button"
            variant="destructive"
            size="sm"
            onClick={() => void answerConfirm(pendingConfirm.id, true)}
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
        <div className="min-w-0 flex-1">
          <div className={styles.decisionTitle}>
            {text("macOS permission needed", "需要授予 macOS 系统权限")}
          </div>
          <div className={styles.decisionSub}>{missingPermission.reason}</div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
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
    content = (
      <>
        <div className={styles.decisionIcon}>
          <SolarIcon name="cursor" size={16} fit="fill" aria-hidden="true" />
        </div>
        <div className="min-w-0 flex-1">
          <div className={styles.decisionTitle}>
            {text(`${appName} needs a foreground click`, `${appName} 的当前弹窗需要前台点击`)}
          </div>
          <div className={styles.decisionSub}>
            {text("Allow clicking this dialog? Move mouse anytime to take back control.", "允许操作这个弹窗？执行时移动鼠标可随时接管。")}
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <Button type="button" variant="elevated" size="sm" onClick={() => void dismissNeedsDrive()}>
            {text("Cancel", "取消")}
          </Button>
          <Button type="button" variant="default" size="sm" onClick={() => void approveForegroundClick()}>
            {text("Allow click", "允许点击")}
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
        <div className="min-w-0 flex-1">
          <div className={styles.decisionTitle}>{text("Live Control", "实时控制")}</div>
          <div className={styles.decisionSub}>{effectiveError}</div>
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          <Button type="button" variant="elevated" size="sm" onClick={clearError}>
            {text("Dismiss", "知道了")}
          </Button>
        </div>
      </>
    );
  }

  // Preserve the last rendered decision content while MotionDrawer animates
  // closed so dismissing/confirming never flashes an empty card shell.
  const lastRenderedRef = useRef<{ tone: "risk" | "neutral"; content: React.ReactNode } | null>(null);
  if (visible && content) {
    lastRenderedRef.current = { tone, content };
  }
  const activeTone = visible && content ? tone : (lastRenderedRef.current?.tone ?? tone);
  const activeContent = visible && content ? content : (lastRenderedRef.current?.content ?? null);

  return (
    <MotionDrawer open={visible} slidePx={6}>
      <div className="mx-auto mb-2.5 max-w-[var(--chat-column-max)]" data-live-control-decision="">
        <div className={styles.decisionCard} data-tone={activeTone} role="alert">
          {activeContent}
        </div>
      </div>
    </MotionDrawer>
  );
}
