"use client";

import { useState, type ReactNode } from "react";
import { SolarIcon } from "@/components/solar-icons";
import { cn } from "@/lib/utils";

const RADIUS_CLASS = {
  sm: "rounded-[4px]",
  md: "rounded-[8px]",
  lg: "rounded-[10px]",
} as const;

export function ProjectIcon({
  logoUrl,
  icon,
  size = 16,
  open = false,
  radius = "sm",
  fallback,
  className,
}: {
  logoUrl?: string | null;
  icon?: string | null;
  size?: number;
  open?: boolean;
  radius?: keyof typeof RADIUS_CLASS;
  fallback?: ReactNode;
  className?: string;
}) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const src = (logoUrl || "").trim();

  if (src && failedUrl !== src) {
    return (
      <img
        src={src}
        alt=""
        aria-hidden="true"
        width={size}
        height={size}
        style={{ width: size, height: size }}
        onError={() => setFailedUrl(src)}
        className={cn("block shrink-0 aspect-square object-cover", RADIUS_CLASS[radius], className)}
      />
    );
  }

  if (icon) {
    return (
      <span className={cn("truncate leading-none", className)} aria-hidden="true">
        {icon}
      </span>
    );
  }

  if (fallback) return <>{fallback}</>;

  return (
    <SolarIcon
      name={open ? "folder-open" : "folder"}
      size={size}
      motionPreset="none"
      className={cn("text-[var(--folder-color)]", className)}
      aria-hidden="true"
    />
  );
}
