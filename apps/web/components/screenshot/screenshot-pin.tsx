"use client";

/** The picture inside a pinned screenshot's window; see app/menu-overlay/screenshot-pin. */
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { X } from "lucide-react";

import { Button } from "@/components/ui/button";
import { POPOVER_SURFACE } from "@/components/ui/menu/menu-styles";
import { HoverTip, TipBody } from "@/components/ui/tooltip";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { useTranslation } from "@/lib/i18n";
import { cn } from "@/lib/utils";
import styles from "./screenshot-pin.module.css";

const KEYBOARD_ZOOM_STEP_DELTA = 120;
const subscribeNoop = () => () => {};
const getClientMounted = () => true;
const getServerMounted = () => false;

export function ScreenshotPin() {
  const { text } = useTranslation();
  const mounted = useSyncExternalStore(subscribeNoop, getClientMounted, getServerMounted);
  const [src, setSrc] = useState<string | null>(null);
  const zoomStepsRef = useRef(0);

  useEffect(() => {
    document.documentElement.style.background = "transparent";
    document.body.style.background = "transparent";
  }, []);

  const bridge = mounted ? desktopBridge()?.screenshot : undefined;

  useEffect(() => {
    if (!bridge) return;
    let url: string | null = null;
    void bridge.pinImage().then((image) => {
      if (!image) return;
      url = URL.createObjectURL(new Blob([image.png as BlobPart], { type: "image/png" }));
      setSrc(url);
    });
    return () => { if (url) URL.revokeObjectURL(url); };
  }, [bridge]);

  const zoomByStep = useCallback((direction: 1 | -1) => {
    if (!bridge) return;
    zoomStepsRef.current += direction;
    bridge.pinWheel({ deltaY: direction > 0 ? -KEYBOARD_ZOOM_STEP_DELTA : KEYBOARD_ZOOM_STEP_DELTA, opacity: false });
  }, [bridge]);

  const resetZoom = useCallback(() => {
    if (!bridge) return;
    const steps = zoomStepsRef.current;
    if (steps === 0) return;
    zoomStepsRef.current = 0;
    const deltaY = steps > 0 ? KEYBOARD_ZOOM_STEP_DELTA : -KEYBOARD_ZOOM_STEP_DELTA;
    for (let i = 0; i < Math.abs(steps); i += 1) {
      bridge.pinWheel({ deltaY, opacity: false });
    }
  }, [bridge]);

  useEffect(() => {
    if (!bridge) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        bridge.pinClose();
      } else if (event.key === "+" || event.key === "=") {
        event.preventDefault();
        zoomByStep(1);
      } else if (event.key === "-" || event.key === "_") {
        event.preventDefault();
        zoomByStep(-1);
      } else if (event.key === "0") {
        event.preventDefault();
        resetZoom();
      }
    };
    const end = () => bridge.pinDrag("end");
    window.addEventListener("keydown", onKey);
    window.addEventListener("pointerup", end);
    window.addEventListener("blur", end);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("blur", end);
    };
  }, [bridge, resetZoom, zoomByStep]);

  if (!bridge || !src) return null;

  const closeLabel = text("Close", "关闭");

  return (
    <div
      data-screenshot-pin=""
      role="region"
      tabIndex={0}
      aria-label={text("Pinned screenshot", "置顶截图")}
      className={cn(styles.frame, "fixed inset-0 h-screen w-screen overflow-hidden rounded-xl")}
      onPointerDown={(event) => {
        if ((event.target as HTMLElement).closest("button")) return;
        if (event.button === 0) bridge.pinDrag("start");
      }}
      onPointerUp={() => bridge.pinDrag("end")}
      onDoubleClick={(event) => {
        if ((event.target as HTMLElement).closest("button")) return;
        bridge.pinClose();
      }}
      onWheel={(event) => {
        const opacity = event.metaKey || event.ctrlKey;
        if (!opacity && event.deltaY !== 0) {
          zoomStepsRef.current += event.deltaY < 0 ? 1 : -1;
        }
        bridge.pinWheel({ deltaY: event.deltaY, opacity });
      }}
      onContextMenu={(event) => {
        event.preventDefault();
        bridge.pinMenu({
          copy: text("Copy", "复制"),
          save: text("Save…", "保存…"),
          actualSize: text("Actual size", "原始大小"),
          close: closeLabel,
        });
      }}
    >
      <img src={src} alt={text("Pinned screenshot", "置顶截图")} draggable={false} className={cn(styles.image, "h-full w-full")} />
      {/* Concentric floating close toolbar: rounded-xl (12px) = p-1 (4px) + rounded-md (8px) icon-xs Button. */}
      <div
        data-screenshot-pin-toolbar=""
        className={cn(styles.toolbar, POPOVER_SURFACE, "absolute top-1.5 right-1.5 flex items-center rounded-xl p-1")}
        onPointerDown={(event) => event.stopPropagation()}
        onDoubleClick={(event) => event.stopPropagation()}
      >
        <HoverTip label={<TipBody title={closeLabel} detail="Esc" />} side="left">
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={closeLabel}
            onClick={() => bridge.pinClose()}
          >
            <X size={12} aria-hidden="true" />
          </Button>
        </HoverTip>
      </div>
    </div>
  );
}
