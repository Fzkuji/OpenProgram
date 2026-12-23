"use client";

/**
 * Shared Permission Rules, Security Policy Presets & Interactive Dry-Run Rule Tester.
 * Supports both Global (`scope="global"`, persisted in config.json tools.permission_rules)
 * and Project (`scope="project"`, persisted in <project>/.openprogram/settings.json).
 */
import { useCallback, useEffect, useRef, useState } from "react";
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

function formatDecisionLabel(decision: Behavior, text: (en: string, zh: string) => string): string {
  if (decision === "deny") return text("Deny", "拒绝");
  if (decision === "ask") return text("Ask", "询问");
  return text("Allow", "允许");
}

function formatAuditType(type: string, text: (en: string, zh: string) => string): string {
  switch (type) {
    case "security.permission_denied":
    case "permission_denied":
      return text("Permission denied", "权限拒绝");
    case "security.path_violation":
    case "path_violation":
      return text("Path violation", "路径违规");
    case "security.sandbox_violation":
    case "sandbox.violation":
    case "sandbox_violation":
      return text("Sandbox block", "沙箱拦截");
    case "security.delegated_approval":
    case "delegated_approval":
      return text("Delegated approval", "委托审批");
    case "security.rule_blocked":
    case "rule_blocked":
      return text("Rule blocked", "规则拦截");
    default:
      return type;
  }
}

function formatAuditReasonCode(code: string, text: (en: string, zh: string) => string): string {
  switch (code) {
    case "permission_denied":
      return text("Permission denied", "权限拒绝");
    case "path_outside_workspace":
    case "path_violation":
      return text("Outside workspace", "超出工作区");
    case "sandbox_blocked":
    case "sandbox_violation":
      return text("Blocked by sandbox", "沙箱拦截");
    case "rule_deny":
    case "denied_by_rule":
      return text("Denied by rule", "命中拒绝规则");
    case "delegated_risky_call":
      return text("Delegated risky call", "委托高风险调用");
    case "sensitive_path":
      return text("Sensitive path", "敏感路径");
    default:
      return code;
  }
}

type RulesReply = Partial<Rules> & {
  scope?: Scope;
  project_id?: string;
  status?: string;
  error?: string;
  added_count?: number;
  preset_id?: string;
  global_rules?: Partial<Rules>;
};

type PresetsReply = {
  status?: string;
  error?: string;
  presets?: PermissionPreset[];
};

type TestReply = {
  status?: string;
  error?: string;
  tool?: string;
  decision?: Behavior | "unmatched";
  matches?: RuleTestMatch[];
};

type PostureReply = Partial<SecurityPosture> & {
  status?: string;
  error?: string;
};

type AuditReply = {
  status?: string;
  error?: string;
  events?: SecurityAuditEvent[];
};

function postureVariant(level: SecurityPosture["level"]): "success" | "secondary" {
  if (level === "hardened") return "success";
  return "secondary";
}

function auditTypeVariant(evType: string): "destructive" | "warning" | "secondary" {
  if (evType === "security.permission_denied" || evType === "security.path_violation") return "destructive";
  if (evType === "sandbox.violation") return "warning";
  return "secondary";
}

function formatAuditTime(ts: number): string {
  if (!Number.isFinite(ts) || ts <= 0) return "";
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return "";
  }
}

function verdictVariant(decision: Behavior | "unmatched"): "destructive" | "warning" | "success" | "secondary" {
  switch (decision) {
    case "deny": return "destructive";
    case "ask": return "warning";
    case "allow": return "success";
    default: return "secondary";
  }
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
  const currentTarget = useRef(targetId);

  const [pending, setPending] = useState(false);
  const busy = useRef(false);
  const [notice, setNotice] = useState("");
  const [rules, setRules] = useState<Rules>(EMPTY);
  const [globalRules, setGlobalRules] = useState<Rules>(EMPTY);
  const [presets, setPresets] = useState<PermissionPreset[]>([]);
  const [draft, setDraft] = useState<Record<Behavior, string>>({ deny: "", ask: "", allow: "" });

  // Interactive dry-run tester state
  const [testTool, setTestTool] = useState("bash");
  const [customTool, setCustomTool] = useState("mcp__slack__post_message");
  const [testInput, setTestInput] = useState("git status && rm -rf /");
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<RuleTestResult | null>(null);
  const [testError, setTestError] = useState("");

  // Security posture & audit log state (global scope)
  const [posture, setPosture] = useState<SecurityPosture | null>(null);
  const [postureDetailsOpen, setPostureDetailsOpen] = useState(false);
  const [auditEvents, setAuditEvents] = useState<SecurityAuditEvent[]>([]);
  const [auditLoading, setAuditLoading] = useState(false);

  const loadPostureAndAudit = useCallback(async () => {
    if (scope !== "global") return;
    setAuditLoading(true);
    try {
      const [postureRes, auditRes] = await Promise.all([
        wsRequest<PostureReply>("get_security_posture", {}, "security_posture", undefined, 10000, { requestId: true }),
        wsRequest<AuditReply>("list_security_audit_events", { limit: 25 }, "security_audit_events", undefined, 10000, { requestId: true }),
      ]);
      if (postureRes && postureRes.status !== "error" && postureRes.level && Array.isArray(postureRes.checks)) {
        setPosture({
          level: postureRes.level,
          sandbox_mode: postureRes.sandbox_mode || "off",
          checks: postureRes.checks,
        });
      }
      if (auditRes && auditRes.status !== "error" && Array.isArray(auditRes.events)) {
        setAuditEvents(auditRes.events);
      }
    } finally {
      setAuditLoading(false);
    }
  }, [scope]);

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

  useEffect(() => {
    if (!targetId) return;
    const controller = new AbortController();
    let auditTimer: number | undefined;

    const refresh = async () => {
      for (let attempt = 0; !controller.signal.aborted; attempt++) {
        const [d, p] = await Promise.all([
          requestRules("list_permission_rules"),
          wsRequest<PresetsReply>("list_permission_presets", {}, "permission_presets", undefined, 10000, { requestId: true }),
        ]);
        if (controller.signal.aborted) return;
        if (p && p.status !== "error" && Array.isArray(p.presets)) {
          setPresets(p.presets);
        }
        if (d && d.status !== "error") {
          setRules({ deny: d.deny ?? [], ask: d.ask ?? [], allow: d.allow ?? [] });
          if (d.global_rules) {
            setGlobalRules({
              deny: d.global_rules.deny ?? [],
              ask: d.global_rules.ask ?? [],
              allow: d.global_rules.allow ?? [],
            });
          }
          if (scope === "global") {
            auditTimer = window.setTimeout(() => {
              if (!controller.signal.aborted) void loadPostureAndAudit();
            }, 100);
          }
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
      if (auditTimer !== undefined) window.clearTimeout(auditTimer);
      window.removeEventListener("op:permission-rules", onRules);
    };
  }, [scope, targetId, requestRules]);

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
      if (scope === "global") void loadPostureAndAudit();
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
      if (scope === "global") void loadPostureAndAudit();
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
  const title = scope === "global"
    ? text("Global Security Policy & Rules", "全局安全策略与权限规则")
    : text("Permission Rules", "权限规则");
  const description = scope === "global"
    ? text(
        "Applies to all conversations and projects (deny > ask > allow). Supports compound bash deny/ask checks, web_fetch(domain:...), paths, and MCP wildcards (mcp__server__*).",
        "对所有对话与项目生效（拒绝 > 询问 > 允许）。支持复合终端命令分段拦截、web_fetch(domain:...) 域名规则、路径模式与 MCP 通配符（mcp__server__*）。",
      )
    : text(
        "Rules travel with the project. Supports bash(cmd:*), read_file(**/.env*), web_fetch(domain:host), and mcp__server__*.",
        "规则跟随项目保存。支持 bash(命令:*)、read_file(**/.env*)、web_fetch(domain:域名) 与 mcp__server__*。",
      );

  return (
    <div aria-busy={pending} className="flex flex-col gap-3">
      {notice && <p role="status" className="text-fs-base text-text-muted">{notice}</p>}
      <SettingsSection title={title} description={description}>
        {scope === "global" && posture && (
          <SettingsRow
            stacked
            label={
              <span className="flex flex-wrap items-center gap-2">
                <span>{text("Security Posture", "安全状态")}</span>
                <Badge variant={postureVariant(posture.level)}>
                  {posture.level === "hardened"
                    ? text("Hardened", "已加固")
                    : posture.level === "standard"
                      ? text("Standard", "标准")
                      : text("Default", "默认")}
                </Badge>
              </span>
            }
            description={text(
              "Overview of control-plane auth, OS sandbox defaults, and silent guardrails (no approval popups).",
              "当前控制面鉴权、沙箱与静默防护状态（默认不中断弹窗）。",
            )}
          >
            <div className="flex flex-col gap-1.5">
              <Button
                type="button"
                variant="ghost"
                size="xs"
                aria-expanded={postureDetailsOpen}
                className="self-start px-0 text-text-muted"
                onClick={() => setPostureDetailsOpen((open) => !open)}
              >
                <ChevronRight
                  data-icon="inline-start"
                  aria-hidden="true"
                  className={cn("op-disclosure-chev", postureDetailsOpen && "rotate-90")}
                />
                <MorphLabel
                  text={postureDetailsOpen
                    ? text("Hide configuration details", "收起配置详情")
                    : text("Show configuration details", "查看各项配置详情")}
                />
              </Button>
              <MotionDrawer open={postureDetailsOpen} innerClassName="mt-1.5 flex flex-col gap-1.5">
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
              </MotionDrawer>
            </div>
          </SettingsRow>
        )}

        {presets.length > 0 && (
          <SettingsRow
            stacked
            label={text("Security Presets", "安全策略预设")}
            description={text(
              "Merge a curated baseline into your rules without overwriting existing entries.",
              "一键将常用安全基线合并到当前规则，不会覆盖已有配置。",
            )}
          >
            <div className="flex flex-col gap-2">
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
          </SettingsRow>
        )}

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
                onKeyDown={(e) => { if (e.key === "Enter") add(key); }}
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
          label={text("Rule Tester (Dry-Run)", "规则沙盘测试")}
          description={text(
            "Verify which rule triggers without executing any tool.",
            "模拟一次工具调用，立即查看命中的策略与规则来源，不会真正执行。",
          )}
        >
          <div className="flex flex-col gap-2">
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
                onKeyDown={(e) => { if (e.key === "Enter") void runDryTest(); }}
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
                    {testResult.decision === "deny"
                      ? text("Deny", "拒绝")
                      : testResult.decision === "ask"
                        ? text("Ask", "询问")
                        : testResult.decision === "allow"
                          ? text("Allow", "允许")
                          : text("Unmatched (falls back to mode)", "未命中规则（交由模式判定）")}
                  </Badge>
                </div>
                {testResult.matches.length > 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    {testResult.matches.map((m, idx) => (
                      <Badge key={`${m.decision}:${m.rule}:${idx}`} variant="outline">
                        {formatDecisionLabel(m.decision, text)}: {m.rule}
                        {m.source ? ` (${m.source === "global" ? text("Global", "全局") : m.source === "project" ? text("Project", "项目") : text("Both", "全局+项目")})` : ""}
                      </Badge>
                    ))}
                  </div>
                )}
              </div>
            )}
          </div>
        </SettingsRow>

        {scope === "global" && (
          <SettingsRow
            stacked
            label={text("Security Audit Log", "安全审计日志")}
            action={(
              <Button
                variant="elevated"
                size="sm"
                disabled={auditLoading}
                onClick={() => void loadPostureAndAudit()}
              >
                {auditLoading ? text("Refreshing…", "刷新中…") : text("Refresh", "刷新")}
              </Button>
            )}
            description={text(
              "Recent metadata-only security events (denials, delegated risky calls, path violations, sandbox blocks; no sensitive arguments stored).",
              "近期仅含元数据的安全事件（拒绝、委托高风险调用、路径违规与沙箱拦截；不展示敏感参数原文）。",
            )}
          >
            {auditEvents.length === 0 ? (
              <p className="text-fs-base text-text-muted">
                {text("No security audit events recorded yet.", "暂无安全审计事件记录。")}
              </p>
            ) : (
              <ul className="flex max-h-64 flex-col gap-1 overflow-y-auto">
                {auditEvents.map((ev, idx) => (
                  <li
                    key={`${ev.type}:${ev.ts}:${idx}`}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-1.5"
                  >
                    <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                      <Badge variant={auditTypeVariant(ev.type)}>{formatAuditType(ev.type, text)}</Badge>
                      {ev.tool && <code className="font-mono text-fs-xs">{ev.tool}</code>}
                      {ev.reason_code && <Badge variant="outline">{formatAuditReasonCode(ev.reason_code, text)}</Badge>}
                      {ev.reason && <span className="text-fs-xs text-text-muted">{ev.reason}</span>}
                    </div>
                    <span className="text-fs-xs text-text-muted">
                      {formatAuditTime(ev.ts)}
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </SettingsRow>
        )}
      </SettingsSection>
    </div>
  );
}

export function SecurityPolicySection() {
  return <PermissionRulesPanel scope="global" />;
}
