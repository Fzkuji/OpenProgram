"use client";

/**
 * 权限规则管理（按项目）。列出某项目的 allow / deny / ask 规则、安全预设、继承的全局规则与规则沙盘测试。
 * 规则跟项目走（<project>/.openprogram/settings.json）。
 */
import { PermissionRulesPanel } from "@/components/settings/sections/security-policy-section";

export function PermissionsSection({ projectId }: { projectId: string }) {
  return <PermissionRulesPanel scope="project" projectId={projectId} />;
}
