"use client";

import { useEffect, useState, type ReactNode } from "react";
import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { HoverTip } from "@/components/ui/tooltip";
import { copyText } from "@/lib/clipboard";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import styles from "../../approval/approval-mode.module.css";

/** Shared presentation for the command and its exact JSON arguments. */
export function OperationCode({ value, language }: { value: string; language: string }) {
  const { text } = useTranslation();
  const [status, setStatus] = useState<"idle" | "copied" | "error">("idle");
  useEffect(() => {
    setStatus("idle");
  }, [value]);
  useEffect(() => {
    if (status === "idle") return;
    const timer = setTimeout(() => setStatus("idle"), 2000);
    return () => clearTimeout(timer);
  }, [status]);
  const label = status === "copied" ? text("Copied", "已复制")
    : status === "error" ? text("Copy failed; select the code to copy", "复制失败，请选中代码复制")
      : text("Copy code", "复制代码");
  return (
    <div className={styles.codeBlock}>
      <div className={styles.codeHeader}>
        <span>{language}</span>
        <HoverTip label={label}>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={label}
            onClick={() => {
              void copyText(value).then((ok) => setStatus(ok ? "copied" : "error"));
            }}
          >
            {status === "copied" ? <SolarIcon name="check-circle" size={14} /> : <SolarIcon name="copy" size={14} />}
          </Button>
        </HoverTip>
      </div>
      <pre className={styles.codeContent}><code className={`language-${language}`}>{value}</code></pre>
      <span role="status" className="sr-only">{status === "idle" ? "" : label}</span>
    </div>
  );
}

/** Shared MotionDrawer disclosure for raw approval execution arguments. */
export function ExecutionDetails({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="m-0">
      <button
        type="button"
        className={styles.executionSummary}
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <SolarIcon
          name="alt-arrow-right"
          size={16}
          className={cn("op-disclosure-chev shrink-0", open && "rotate-90")}
          aria-hidden="true"
        />
        <span>{label}</span>
      </button>
      <MotionDrawer open={open}>
        <div className="pt-3">{children}</div>
      </MotionDrawer>
    </div>
  );
}
