"use client";

/**
 * Shared Permission Rules panel with collapsible advanced diagnostics
 * (security presets, posture overview, dry-run rule tester, and audit log).
 * Supports both Global (`scope="global"`, config.json tools.permission_rules)
 * and Project (`scope="project"`, <project>/.openprogram/settings.json).
 */
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { ChevronRight, XIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { ManageIconButton } from "@/components/ui/manage-page";
import { SimpleSelect } from "@/components/ui/select";
import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { computerUseRuleApp } from "@/lib/computer-use/computer-use-rule";
import { retryDelay } from "@/lib/abilities/kept-read";
import { useTranslation } from "@/lib/i18n";
import { dateText } from "@/lib/i18n/format";
import { wsRequest } from "@/lib/net/ws/ws-request";
import { cn } from "@/lib/utils";

type Behavior = "deny" | "ask" | "allow";
type Rules = Record<Behavior, string[]>;
type Scope = "global" | "project";

interface PermissionPreset {
  id: string;
  name: string;
  name_zh: string;
  description: string;
  description_zh: string;
  rules: Rules;
}

interface RuleTestMatch {
  decision: Behavior;
  rule: string;
  source?: "global" | "project" | "both";
}

interface RuleTestResult {
  tool: string;
  decision: Behavior | "unmatched";
  matches: RuleTestMatch[];
}

interface SecurityCheck {
  id: string;
  status: "pass" | "optional";
  label: string;
  label_zh: string;
  detail: string;
  detail_zh: string;
}

interface SecurityPosture {
  level: "hardened" | "standard" | "permissive";
  sandbox_mode: string;
  checks: SecurityCheck[];
}

interface SecurityAuditEvent {
  ts: number;
  type: string;
  session_id?: string;
  tool?: string;
  layer?: string;
  reason_code?: string;
  source?: string;
  reason?: string;
}

const GLOBAL_PROJECT_ID = "__global__";
const EMPTY: Rules = { deny: [], ask: [], allow: [] };

const BEHAVIORS: { key: Behavior; en: string; zh: string; dot: string; placeholderEn: string; placeholderZh: string }[] = [
  {
    key: "deny",
    en: "Deny",
    zh: "拒绝",
    dot: "bg-[var(--permission-deny)]",
    placeholderEn: "e.g. bash(rm:*) or read_file(**/.env*)",
    placeholderZh: "如 bash(rm:*) 或 read_file(**/.env*)",
  },
  {
    key: "ask",
    en: "Ask",
    zh: "询问",
    dot: "bg-[var(--permission-ask)]",
    placeholderEn: "e.g. bash(sudo:*) or web_fetch(domain:github.com)",
    placeholderZh: "如 bash(sudo:*) 或 web_fetch(domain:github.com)",
  },
  {
    key: "allow",
    en: "Allow",
    zh: "允许",
    dot: "bg-[var(--permission-allow)]",
    placeholderEn: "e.g. bash(git:*) or mcp__docs__*",
    placeholderZh: "如 bash(git:*) 或 mcp__docs__*",
  },
];

const TEST_TOOL_VALUES = [
  "bash",
  "read_file",
  "write_file",
  "edit_file",
  "apply_patch",
  "web_fetch",
  "custom",
] as const;

const AUDIT_TYPES: Record<string, [string, string]> = {
  "security.permission_denied": ["Permission denied", "权限拒绝"],
  permission_denied: ["Permission denied", "权限拒绝"],
  "security.path_violation": ["Path violation", "路径违规"],
  path_violation: ["Path violation", "路径违规"],
  "security.sandbox_violation": ["Sandbox block", "沙箱拦截"],
  "sandbox.violation": ["Sandbox block", "沙箱拦截"],
  sandbox_violation: ["Sandbox block", "沙箱拦截"],
  "security.delegated_approval": ["Delegated approval", "委托审批"],
  delegated_approval: ["Delegated approval", "委托审批"],
  "security.rule_blocked": ["Rule blocked", "规则拦截"],
  rule_blocked: ["Rule blocked", "规则拦截"],
};

const AUDIT_REASONS: Record<string, [string, string]> = {
  permission_denied: ["Permission denied", "权限拒绝"],
  path_outside_workspace: ["Outside workspace", "超出工作区"],
  path_violation: ["Outside workspace", "超出工作区"],
  sandbox_blocked: ["Blocked by sandbox", "沙箱拦截"],
  sandbox_violation: ["Blocked by sandbox", "沙箱拦截"],
  rule_deny: ["Denied by rule", "命中拒绝规则"],
  denied_by_rule: ["Denied by rule", "命中拒绝规则"],
  delegated_risky_call: ["Delegated risky call", "委托高风险调用"],
  sensitive_path: ["Sensitive path", "敏感路径"],
};

type RulesReply = Partial<Rules> & {
  scope?: Scope;
  project_id?: string;
  status?: string;
  error?: string;
  added_count?: number;
  preset_id?: string;
  global_rules?: Partial<Rules>;
};

type PresetsReply = { status?: string; error?: string; presets?: PermissionPreset[] };
type TestReply = { status?: string; error?: string; tool?: string; decision?: Behavior | "unmatched"; matches?: RuleTestMatch[] };
type PostureReply = Partial<SecurityPosture> & { status?: string; error?: string };
type AuditReply = { status?: string; error?: string; events?: SecurityAuditEvent[] };

function formatDecisionLabel(decision: Behavior, text: (en: string, zh: string) => string): string {
  if (decision === "deny") return text("Deny", "拒绝");
  if (decision === "ask") return text("Ask", "询问");
  return text("Allow", "允许");
}

function auditTypeVariant(evType: string): "destructive" | "warning" | "secondary" {
  if (evType === "security.permission_denied" || evType === "security.path_violation") return "destructive";
  if (evType === "sandbox.violation") return "warning";
  return "secondary";
}

function verdictVariant(decision: Behavior | "unmatched"): "destructive" | "warning" | "success" | "secondary" {
  if (decision === "deny") return "destructive";
  if (decision === "ask") return "warning";
  if (decision === "allow") return "success";
  return "secondary";
}

export function PermissionRulesPanel({
  scope,
  projectId,
}: {
  scope: Scope;
  projectId?: string;
}) {
  const targetId = scope === "global" ? GLOBAL_PROJECT_ID : (projectId || "");
  return <PermissionRulesPanelInner key={targetId} scope={scope} targetId={targetId} />;
}

function PermissionRulesPanelInner({
  scope,
  targetId,
}: {
  scope: Scope;
  targetId: string;
}) {
  const { text } = useTranslation();
  const advancedPanelId = useId();
  const currentTarget = useRef(targetId);

  const [pending, setPending] = useState(false);
  const busy = useRef(false);
  const [notice, setNotice] = useState("");
  const [rules, setRules] = useState<Rules>(EMPTY);
  const [globalRules, setGlobalRules] = useState<Rules>(EMPTY);
  const [draft, setDraft] = useState<Record<Behavior, string>>({ deny: "", ask: "", allow: "" });

  // Collapsed by default: enterprise posture grader, presets, dry-run tester, and audit log.
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [presets, setPresets] = useState<PermissionPreset[]>([]);
  const [posture, setPosture] = useState<SecurityPosture | null>(null);
  const [auditEvents, setAuditEvents] = useState<SecurityAuditEvent[]>([]);
  const [diagnosticsLoading, setDiagnosticsLoading] = useState(false);
  const [diagnosticsError, setDiagnosticsError] = useState("");
  const diagnosticsLoaded = useRef(false);

  // Interactive dry-run tester state
  const [testTool, setTestTool] = useState("bash");
  const [customTool, setCustomTool] = useState("mcp__slack__post_message");
  const [testInput, setTestInput] = useState("git status && rm -rf /");
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<RuleTestResult | null>(null);
  const [testError, setTestError] = useState("");

  const requestRules = useCallback(async (action: string, payload: Record<string, unknown> = {}) => {
    const scopePayload = scope === "global"
      ? { scope: "global", project_id: GLOBAL_PROJECT_ID }
      : { scope: "project", project_id: targetId };
    return wsRequest<RulesReply>(
      action,
      { ...scopePayload, ...payload },
      "permission_rules",
      (d) => d.project_id === targetId,
      10000,
      { requestId: true },
    );
  }, [scope, targetId]);

  const loadDiagnostics = useCallback(async () => {
    setDiagnosticsLoading(true);
    setDiagnosticsError("");
    const fallbackError = text("Failed to load security diagnostics.", "加载安全诊断信息失败。");
    try {
      const presetsPromise = wsRequest<PresetsReply>("list_permission_presets", {}, "permission_presets", undefined, 10000, { requestId: true });
      if (scope !== "global") {
        const p = await presetsPromise;
        if (currentTarget.current !== targetId) return;
        if (p && p.status !== "error" && Array.isArray(p.presets)) {
          setPresets(p.presets);
          diagnosticsLoaded.current = true;
        } else {
          setDiagnosticsError(p?.error || fallbackError);
        }
        return;
      }
      const [p, postureRes, auditRes] = await Promise.all([
        presetsPromise,
        wsRequest<PostureReply>("get_security_posture", {}, "security_posture", undefined, 10000, { requestId: true }),
        wsRequest<AuditReply>("list_security_audit_events", { limit: 25 }, "security_audit_events", undefined, 10000, { requestId: true }),
      ]);
      if (currentTarget.current !== targetId) return;
      const errors: string[] = [];
      if (p && p.status !== "error" && Array.isArray(p.presets)) {
        setPresets(p.presets);
      } else {
        errors.push(p?.error || fallbackError);
      }
      if (postureRes && postureRes.status !== "error" && postureRes.level && Array.isArray(postureRes.checks)) {
        setPosture({
          level: postureRes.level,
          sandbox_mode: postureRes.sandbox_mode || "off",
          checks: postureRes.checks,
        });
      } else {
        errors.push(postureRes?.error || fallbackError);
      }
      if (auditRes && auditRes.status !== "error" && Array.isArray(auditRes.events)) {
        setAuditEvents(auditRes.events);
      } else {
        errors.push(auditRes?.error || fallbackError);
      }
      if (errors.length > 0) {
        setDiagnosticsError(errors[0]);
      } else {
        diagnosticsLoaded.current = true;
      }
    } catch (err) {
      if (currentTarget.current === targetId) {
        setDiagnosticsError(err instanceof Error && err.message ? err.message : fallbackError);
      }
    } finally {
      if (currentTarget.current === targetId) setDiagnosticsLoading(false);
    }
  }, [scope, targetId, text]);

  useEffect(() => {
    if (!targetId) return;
    const controller = new AbortController();

    const refresh = async () => {
      for (let attempt = 0; !controller.signal.aborted; attempt++) {
        const d = await requestRules("list_permission_rules");
        if (controller.signal.aborted) return;
        if (d && d.status !== "error") {
          setRules({ deny: d.deny ?? [], ask: d.ask ?? [], allow: d.allow ?? [] });
          if (d.global_rules) {
            setGlobalRules({
              deny: d.global_rules.deny ?? [],
              ask: d.global_rules.ask ?? [],
              allow: d.global_rules.allow ?? [],
            });
          }
          return;
        }
        if (d && d.status === "error") {
          setNotice(d.error || text("Failed to load permission rules.", "加载权限规则失败。"));
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, retryDelay(attempt)));
      }
    };

    function onRules(e: WindowEventMap["op:permission-rules"]) {
      const d = e.detail as RulesReply;
      if (!d || d.status === "error") return;
      if (d.project_id === targetId) {
        setRules({ deny: d.deny ?? [], ask: d.ask ?? [], allow: d.allow ?? [] });
      } else if (scope === "project" && d.project_id === GLOBAL_PROJECT_ID) {
        setGlobalRules({ deny: d.deny ?? [], ask: d.ask ?? [], allow: d.allow ?? [] });
      }
    }

    window.addEventListener("op:permission-rules", onRules);
    void refresh();
    return () => {
      controller.abort();
      window.removeEventListener("op:permission-rules", onRules);
    };
  }, [scope, targetId, requestRules, text]);

  const toggleAdvanced = () => {
    const next = !advancedOpen;
    setAdvancedOpen(next);
    if (next && targetId && !diagnosticsLoaded.current) void loadDiagnostics();
  };

  const mutate = async (behavior: Behavior, rule: string, add: boolean) => {
    if (!rule || busy.current) return;
    busy.current = true;
    setPending(true);
    setNotice("");
    try {
      const d = await requestRules(add ? "add_permission_rule" : "remove_permission_rule", { behavior, rule });
      if (currentTarget.current !== targetId) return;
      if (!d || d.status === "error") {
        setNotice(
          d?.error || text(
            "Save not confirmed. Your input is preserved; retry after reconnecting.",
            "尚未确认保存，输入已保留；恢复连接后可重试。",
          ),
        );
        return;
      }
      setRules({ deny: d.deny ?? [], ask: d.ask ?? [], allow: d.allow ?? [] });
      if (add) setDraft((old) => ({ ...old, [behavior]: old[behavior].trim() === rule ? "" : old[behavior] }));
      setNotice(text("Saved", "已保存"));
      if (scope === "global") {
        if (advancedOpen) void loadDiagnostics();
        else diagnosticsLoaded.current = false;
      }
    } finally {
      busy.current = false;
      setPending(false);
    }
  };

  const applyPreset = async (preset: PermissionPreset) => {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    setNotice("");
    try {
      const d = await requestRules("apply_permission_preset", { preset_id: preset.id });
      if (currentTarget.current !== targetId) return;
      if (!d || d.status === "error") {
        setNotice(d?.error || text("Failed to apply preset.", "应用预设失败。"));
        return;
      }
      setRules({ deny: d.deny ?? [], ask: d.ask ?? [], allow: d.allow ?? [] });
      const count = typeof d.added_count === "number" ? d.added_count : 0;
      const presetLabel = text(preset.name, preset.name_zh);
      setNotice(
        count > 0
          ? text(`Applied "${presetLabel}": added ${count} rule(s).`, `已应用“${presetLabel}”：新增 ${count} 条规则。`)
          : text(`"${presetLabel}" is already active.`, `“${presetLabel}”规则已全部存在。`),
      );
      if (scope === "global") {
        if (advancedOpen) void loadDiagnostics();
        else diagnosticsLoaded.current = false;
      }
    } finally {
      busy.current = false;
      setPending(false);
    }
  };

  const onToolSelect = (next: string) => {
    setTestTool(next);
    setTestResult(null);
    setTestError("");
    if (next === "bash") setTestInput("git status && rm -rf /");
    else if (next === "web_fetch") setTestInput("https://api.github.com/user");
    else if (next === "read_file" || next === "write_file" || next === "edit_file" || next === "apply_patch") {
      setTestInput(".env.local");
    } else {
      setTestInput("{}");
    }
  };

  const runDryTest = async () => {
    setTesting(true);
    setTestError("");
    try {
      const toolName = testTool === "custom" ? customTool.trim() : testTool;
      if (!toolName) {
        setTestError(text("Enter a tool name.", "请输入工具名称。"));
        return;
      }
      let args: Record<string, unknown> = {};
      const val = testInput.trim();
      if (testTool === "bash") {
        args = { command: val };
      } else if (testTool === "read_file" || testTool === "write_file" || testTool === "edit_file") {
        args = { path: val };
      } else if (testTool === "apply_patch") {
        args = { patch: `*** Begin Patch\n*** Update File: ${val}\n*** End Patch` };
      } else if (testTool === "web_fetch") {
        args = { url: val };
      } else if (val) {
        try {
          const parsed = JSON.parse(val);
          if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
            setTestError(text("Args must be a JSON object.", "参数必须是 JSON 对象。"));
            return;
          }
          args = parsed as Record<string, unknown>;
        } catch {
          setTestError(text("Invalid JSON args.", "JSON 参数格式无效。"));
          return;
        }
      }

      const payload = scope === "global"
        ? { scope: "global", project_id: GLOBAL_PROJECT_ID, tool: toolName, args }
        : { scope: "project", project_id: targetId, tool: toolName, args };
      const res = await wsRequest<TestReply>(
        "test_permission_rule",
        payload,
        "permission_rule_test",
        undefined,
        10000,
        { requestId: true },
      );
      if (!res || res.status === "error") {
        setTestError(res?.error || text("Rule check failed.", "规则测试失败。"));
        return;
      }
      setTestResult({
        tool: res.tool || toolName,
        decision: res.decision || "unmatched",
        matches: res.matches || [],
      });
    } finally {
      setTesting(false);
    }
  };

  const add = (behavior: Behavior) => void mutate(behavior, draft[behavior].trim(), true);
  const remove = (behavior: Behavior, rule: string) => void mutate(behavior, rule, false);
  const shown = (behavior: Behavior) => (
    scope === "project" && behavior === "allow"
      ? rules.allow.filter((rule) => computerUseRuleApp(rule) === null)
      : rules[behavior]
  );

  const inheritedCount = globalRules.deny.length + globalRules.ask.length + globalRules.allow.length;
  const title = text("Permission Rules", "权限规则");
  const description = scope === "global"
    ? text(
        "Optional deny, ask, and allow rules across all conversations (deny > ask > allow). Supports bash(cmd:*), bash(risk:high), read_file(**/.env*), web_fetch(domain:...), and mcp__server__*.",
        "对所有对话生效的可选拒绝、询问与允许规则（拒绝 > 询问 > 允许）。支持 bash(命令:*)、bash(risk:high)、read_file(**/.env*)、web_fetch(domain:...) 与 mcp__server__*。",
      )
    : text(
        "Rules travel with the project. Supports bash(cmd:*), bash(risk:high), read_file(**/.env*), web_fetch(domain:host), and mcp__server__*.",
        "规则跟随项目保存。支持 bash(命令:*)、bash(risk:high)、read_file(**/.env*)、web_fetch(domain:域名) 与 mcp__server__*。",
      );

  return (
    <div aria-busy={pending} className="flex flex-col gap-3">
      {notice && <p role="status" className="text-fs-base text-text-muted">{notice}</p>}
      <SettingsSection title={title} description={description}>
        {BEHAVIORS.map(({ key, en, zh, dot, placeholderEn, placeholderZh }) => (
          <SettingsRow
            key={key}
            stacked
            label={
              <span className="flex items-center gap-2">
                <span className={cn("size-2 rounded-full", dot)} aria-hidden="true" />
                {text(en, zh)}
              </span>
            }
          >
            {shown(key).length === 0 ? (
              <p className="text-fs-base text-text-muted">{text("No rules.", "暂无规则。")}</p>
            ) : (
              <ul className="flex flex-col gap-1">
                {shown(key).map((rule) => (
                  <li key={rule} className="flex min-w-0 items-center justify-between gap-2 rounded-md border px-3 py-1">
                    <code className="min-w-0 truncate font-mono text-fs-base">{rule}</code>
                    <ManageIconButton
                      label={text(`Remove ${rule}`, `删除 ${rule}`)}
                      tooltip={text("Remove", "删除")}
                      disabled={pending}
                      danger
                      onClick={() => remove(key, rule)}
                    >
                      <XIcon />
                    </ManageIconButton>
                  </li>
                ))}
              </ul>
            )}
            <div className="flex gap-2">
              <Input
                disabled={pending}
                aria-label={`${text(en, zh)} ${text("rule", "规则")}`}
                value={draft[key]}
                onChange={(e) => setDraft((d) => ({ ...d, [key]: e.target.value }))}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) add(key);
                }}
                placeholder={text(placeholderEn, placeholderZh)}
              />
              <Button variant="elevated" disabled={pending || !draft[key].trim()} onClick={() => add(key)}>
                {text("Add", "添加")}
              </Button>
            </div>
          </SettingsRow>
        ))}

        {scope === "project" && inheritedCount > 0 && (
          <SettingsRow
            stacked
            label={text("Inherited Global Rules", "继承的全局规则")}
            description={text(
              "Also active alongside project rules (manage in Settings > Permissions).",
              "与当前项目规则合并生效（可在 设置 > 权限 中修改）。",
            )}
          >
            <div className="flex flex-wrap gap-1.5">
              {BEHAVIORS.flatMap(({ key, en, zh }) =>
                globalRules[key].map((rule) => (
                  <Badge key={`${key}:${rule}`} variant={verdictVariant(key)}>
                    {text(en, zh)}: {rule}
                  </Badge>
                )),
              )}
            </div>
          </SettingsRow>
        )}

        <SettingsRow
          stacked
          label={scope === "global"
            ? text("Advanced security & diagnostics", "高级安全与诊断")
            : text("Advanced rule tools", "高级规则工具")}
          description={scope === "global"
            ? text(
                "Optional security presets, posture overview, dry-run rule tester, and audit log.",
                "可选的安全预设、安全状态检查、规则沙盘测试与审计日志。",
              )
            : text(
                "Optional security presets and dry-run rule tester.",
                "可选的安全预设与规则沙盘测试。",
              )}
        >
          <div className="flex flex-col gap-2">
            <Button
              type="button"
              variant="ghost"
              size="xs"
              aria-expanded={advancedOpen}
              aria-controls={advancedPanelId}
              className="self-start px-0 text-text-muted"
              onClick={toggleAdvanced}
            >
              <ChevronRight
                data-icon="inline-start"
                aria-hidden="true"
                className={cn("op-disclosure-chev", advancedOpen && "rotate-90")}
              />
              <MorphLabel
                text={advancedOpen
                  ? text("Hide advanced tools", "收起高级工具")
                  : text("Show advanced tools", "展开高级工具")}
              />
            </Button>

            <MotionDrawer id={advancedPanelId} open={advancedOpen} innerClassName="flex flex-col gap-4 border-t pt-3">
              {scope !== "global" && diagnosticsError && (
                <p role="alert" className="text-fs-base text-danger-soft">{diagnosticsError}</p>
              )}
              {presets.length > 0 && (
                <div className="flex flex-col gap-2">
                  <div>
                    <div className="text-fs-sm font-medium">{text("Security Presets", "安全策略预设")}</div>
                    <p className="text-fs-xs text-text-muted">
                      {text(
                        "Merge an optional curated baseline into your rules without overwriting existing entries.",
                        "按需将常用安全基线合并到当前规则，不会覆盖已有配置。",
                      )}
                    </p>
                  </div>
                  <div className="flex flex-col gap-1.5">
                    {presets.map((preset) => (
                      <div
                        key={preset.id}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="text-fs-base font-medium">{text(preset.name, preset.name_zh)}</div>
                          <p className="text-fs-xs text-text-muted">{text(preset.description, preset.description_zh)}</p>
                        </div>
                        <Button
                          variant="elevated"
                          size="sm"
                          disabled={pending}
                          onClick={() => void applyPreset(preset)}
                        >
                          {text("Apply", "应用")}
                        </Button>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {scope === "global" && posture && (
                <div className="flex flex-col gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-fs-sm font-medium">{text("Security Posture", "安全状态")}</span>
                    <Badge variant={posture.level === "hardened" ? "success" : "secondary"}>
                      {posture.level === "hardened"
                        ? text("Hardened", "已加固")
                        : posture.level === "standard"
                          ? text("Standard", "标准")
                          : text("Default", "默认")}
                    </Badge>
                  </div>
                  <div className="flex flex-col gap-1.5">
                    {posture.checks.map((item) => (
                      <div
                        key={item.id}
                        className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-1.5"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="text-fs-base font-medium">{text(item.label, item.label_zh)}</div>
                          <p className="text-fs-xs text-text-muted">{text(item.detail, item.detail_zh)}</p>
                        </div>
                        <Badge variant={item.status === "pass" ? "success" : "secondary"} dot={item.status === "pass"}>
                          {item.status === "pass" ? text("Active", "已开启") : text("Optional", "未开启")}
                        </Badge>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              <div className="flex flex-col gap-2">
                <div>
                  <div className="text-fs-sm font-medium">{text("Rule Tester (Dry-Run)", "规则沙盘测试")}</div>
                  <p className="text-fs-xs text-text-muted">
                    {text(
                      "Verify which rule triggers without executing any tool.",
                      "模拟一次工具调用，立即查看命中的策略与规则来源，不会真正执行。",
                    )}
                  </p>
                </div>
                <div className="flex flex-wrap gap-2">
                  <SimpleSelect
                    value={testTool}
                    onValueChange={onToolSelect}
                    aria-label={text("Test tool", "测试工具")}
                    options={TEST_TOOL_VALUES.map((value) => ({
                      value,
                      label: value === "custom" ? text("Custom / MCP", "自定义 / MCP") : value,
                    }))}
                  />
                  {testTool === "custom" && (
                    <Input
                      className="max-w-56"
                      value={customTool}
                      onChange={(e) => setCustomTool(e.target.value)}
                      placeholder={text("e.g. mcp__slack__post_message", "如 mcp__slack__post_message")}
                      aria-label={text("Custom tool name", "自定义工具名")}
                    />
                  )}
                  <Input
                    className="min-w-48 flex-1"
                    value={testInput}
                    onChange={(e) => setTestInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.nativeEvent.isComposing && e.keyCode !== 229) void runDryTest();
                    }}
                    placeholder={
                      testTool === "bash"
                        ? text("Command to test", "要测试的命令")
                        : testTool === "web_fetch"
                          ? text("URL to test", "要测试的网址")
                          : testTool === "custom"
                            ? text("JSON arguments", "JSON 参数对象")
                            : text("File path to test", "要测试的文件路径")
                    }
                    aria-label={text("Test arguments", "测试参数")}
                  />
                  <Button variant="elevated" disabled={testing} onClick={() => void runDryTest()}>
                    {testing ? text("Testing…", "测试中…") : text("Test", "测试")}
                  </Button>
                </div>
                {testError && <p className="text-fs-xs text-danger-soft">{testError}</p>}
                {testResult && (
                  <div className="flex flex-col gap-1.5 rounded-md border px-3 py-2">
                    <div className="flex items-center gap-2">
                      <span className="text-fs-xs text-text-muted">{text("Result:", "判定结果：")}</span>
                      <Badge variant={verdictVariant(testResult.decision)} dot>
                        {testResult.decision === "unmatched"
                          ? text("Unmatched (falls back to mode)", "未命中规则（交由模式判定）")
                          : formatDecisionLabel(testResult.decision, text)}
                      </Badge>
                    </div>
                    {testResult.matches.length > 0 && (
                      <div className="flex flex-wrap gap-1.5">
                        {testResult.matches.map((m, idx) => (
                          <Badge key={`${m.decision}:${m.rule}:${idx}`} variant="outline">
                            {formatDecisionLabel(m.decision, text)}: {m.rule}
                            {m.source
                              ? ` (${m.source === "global"
                                ? text("Global", "全局")
                                : m.source === "project"
                                  ? text("Project", "项目")
                                  : text("Both", "全局+项目")})`
                              : ""}
                          </Badge>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {scope === "global" && (
                <div className="flex flex-col gap-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div>
                      <div className="text-fs-sm font-medium">{text("Security Audit Log", "安全审计日志")}</div>
                      <p className="text-fs-xs text-text-muted">
                        {text(
                          "Recent metadata-only security events (no sensitive arguments stored).",
                          "近期仅含元数据的安全事件（不展示敏感参数原文）。",
                        )}
                      </p>
                    </div>
                    <Button
                      variant="elevated"
                      size="sm"
                      disabled={diagnosticsLoading}
                      onClick={() => void loadDiagnostics()}
                    >
                      {diagnosticsLoading ? text("Refreshing…", "刷新中…") : text("Refresh", "刷新")}
                    </Button>
                  </div>
                  {diagnosticsError && (
                    <p role="alert" className="text-fs-base text-danger-soft">{diagnosticsError}</p>
                  )}
                  {diagnosticsLoading && auditEvents.length === 0 ? (
                    <p className="text-fs-base text-text-muted">
                      {text("Loading security diagnostics…", "正在加载安全诊断信息…")}
                    </p>
                  ) : auditEvents.length === 0 ? (
                    diagnosticsError ? null : (
                      <p className="text-fs-base text-text-muted">
                        {text("No security audit events recorded yet.", "暂无安全审计事件记录。")}
                      </p>
                    )
                  ) : (
                    <ul className="flex max-h-64 flex-col gap-1 overflow-y-auto">
                      {auditEvents.map((ev, idx) => {
                        const typeLabel = AUDIT_TYPES[ev.type];
                        const reasonLabel = ev.reason_code ? AUDIT_REASONS[ev.reason_code] : undefined;
                        return (
                          <li
                            key={`${ev.type}:${ev.ts}:${idx}`}
                            className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-1.5"
                          >
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <Badge variant={auditTypeVariant(ev.type)}>
                                {typeLabel ? text(typeLabel[0], typeLabel[1]) : ev.type}
                              </Badge>
                              {ev.tool && <code className="font-mono text-fs-xs">{ev.tool}</code>}
                              {ev.reason_code && (
                                <Badge variant="outline">
                                  {reasonLabel ? text(reasonLabel[0], reasonLabel[1]) : ev.reason_code}
                                </Badge>
                              )}
                              {ev.reason && <span className="text-fs-xs text-text-muted">{ev.reason}</span>}
                            </div>
                            <span className="text-fs-xs text-text-muted">
                              {dateText(text, ev.ts, "exact")}
                            </span>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              )}
            </MotionDrawer>
          </div>
        </SettingsRow>
      </SettingsSection>
    </div>
  );
}

export function SecurityPolicySection() {
  return <PermissionRulesPanel scope="global" />;
}
