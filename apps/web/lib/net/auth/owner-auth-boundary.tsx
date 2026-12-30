"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import {
  isDesktopOwnerAuth,
  PAIRING_FAILURE,
  retryOwnerAuthBootstrap,
  waitForOwnerAuthBootstrap,
} from "@/lib/net/auth/owner-auth-bootstrap";

const DESKTOP_AUTO_RETRY_MS = 3_000;

type BoundaryFailure =
  | { kind: "desktop" }
  | { kind: "pairing" }
  | { kind: "browser" };

export interface OwnerAuthBoundaryProps {
  children: ReactNode;
  waitForBootstrap?: () => Promise<void>;
  retryBootstrap?: () => Promise<void>;
  isDesktop?: () => boolean;
  autoRetryMs?: number;
}

export function OwnerAuthBoundary({
  children,
  waitForBootstrap = waitForOwnerAuthBootstrap,
  retryBootstrap = retryOwnerAuthBootstrap,
  isDesktop = isDesktopOwnerAuth,
  autoRetryMs = DESKTOP_AUTO_RETRY_MS,
}: OwnerAuthBoundaryProps) {
  const { text } = useTranslation();
  const [failed, setFailed] = useState<BoundaryFailure | null>(null);
  const [retrying, setRetrying] = useState(false);
  const mountedRef = useRef(true);
  const retryingRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    let active = true;
    void waitForBootstrap().then(
      () => {},
      (error: unknown) => {
        if (!active) return;
        if (error instanceof Error && error.message === PAIRING_FAILURE) {
          setFailed({ kind: "pairing" });
          return;
        }
        if (isDesktop()) {
          setFailed({ kind: "desktop" });
          return;
        }
        setFailed({ kind: "browser" });
      },
    );
    return () => {
      active = false;
    };
  }, [isDesktop, waitForBootstrap]);

  const attemptRetry = useCallback(async () => {
    if (retryingRef.current) return;
    retryingRef.current = true;
    if (mountedRef.current) setRetrying(true);
    try {
      await retryBootstrap();
      if (mountedRef.current) setFailed(null);
    } catch {
      // Keep the retryable Desktop state; the next scheduled retry or manual click retries.
    } finally {
      retryingRef.current = false;
      if (mountedRef.current) setRetrying(false);
    }
  }, [retryBootstrap]);

  useEffect(() => {
    if (failed?.kind !== "desktop" || retrying || autoRetryMs <= 0) return;
    const timer = setTimeout(() => {
      void attemptRetry();
    }, autoRetryMs);
    return () => clearTimeout(timer);
  }, [attemptRetry, autoRetryMs, failed, retrying]);

  if (failed !== null) {
    if (failed.kind === "desktop") {
      return (
        <main
          role="alert"
          className="flex min-h-screen w-full items-center justify-center bg-bg-secondary p-6 text-text-primary"
        >
          <div className="w-full max-w-md rounded-xl border border-border bg-card p-6 shadow-raised">
            <h1 className="text-fs-md font-semibold text-text-primary">
              {text("Connecting to OpenProgram…", "正在连接 OpenProgram…")}
            </h1>
            <p className="mt-2 text-fs-sm text-text-secondary">
              {text(
                "The background service is restarting or temporarily unavailable. Retrying automatically…",
                "后台服务正在重启或暂时不可用，正在自动重连…",
              )}
            </p>
            <div className="mt-5 flex items-center gap-3">
              <Button
                type="button"
                size="sm"
                onClick={() => void attemptRetry()}
                disabled={retrying}
              >
                {retrying ? (
                  <Spinner />
                ) : (
                  <svg
                    width={14}
                    height={14}
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth={2}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8" />
                    <path d="M21 3v5h-5" />
                    <path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16" />
                    <path d="M8 16H3v5" />
                  </svg>
                )}
                <span>{retrying ? text("Retrying…", "正在重试…") : text("Retry now", "立即重试")}</span>
              </Button>
            </div>
          </div>
        </main>
      );
    }

    return (
      <main
        role="alert"
        className="flex min-h-screen w-full items-center justify-center bg-bg-secondary p-6 text-text-primary"
      >
        <div className="w-full max-w-md rounded-xl border border-border bg-card p-6 shadow-raised">
          <h1 className="text-fs-md font-semibold text-text-primary">
            {failed.kind === "pairing"
              ? text("Pairing link unavailable", "配对链接已失效")
              : text("Authentication required", "需要重新认证")}
          </h1>
          <p className="mt-2 text-fs-sm text-text-secondary">{failed.kind === "pairing"
            ? text("This pairing link has expired or was already used. Create a new one on the computer.", "此配对链接已过期或已被使用。请在电脑上新建一个。")
            : text("Owner authentication failed. Open a new authenticated URL and try again.", "身份认证失败。请打开新的认证链接后重试。")}</p>
        </div>
      </main>
    );
  }

  return children;
}
