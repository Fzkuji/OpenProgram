"use client";

/**
 * Dedicated Settings → Permissions tab: single unified destination for
 * inspecting, enabling, and returning from all OS permission confirmations.
 */
import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { DelayedLoading } from "@/components/ui/delayed-skeleton";
import { Switch } from "@/components/ui/switch";
import {
  PERMISSIONS_CONTEXT_EVENT,
  clearPermissionsRedirectContext,
  readPermissionsRedirectContext,
  type PermissionsRedirectContext,
} from "@/lib/access/open-permissions-settings";
import { desktopBridge } from "@/lib/desktop/desktop-bridge";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { useSettingsData } from "@/lib/prefs/settings-cache";
import { SETTINGS_URL } from "@/lib/settings/settings-urls";
import { systemAccessQuery, type Capability, type SettingRow } from "@/lib/settings/system-page-queries";
import {
  ALLOW_ANY_APP,
  PAIRED_DEVICES,
  WHAT_IT_DOES,
  capabilityName,
  displayable,
  permissionsReady,
  switchable,
  turnOnAllCapabilities,
  turnOnCapability,
  updateAllowAnyAppSetting,
  updatePairedDevicesSetting,
} from "./devices/this-computer-dialog";
import { SchemaSettings } from "./sections/schema-settings";
import { SecurityPolicySection } from "./sections/security-policy-section";
import { SettingsPage, SettingsRow, SettingsSection } from "./settings-ui";

export function PermissionsSettings() {
  const { text } = useTranslation();
  const [asked, setAsked] = useState<string[]>([]);
  const [restarting, setRestarting] = useState(false);
  const [context, setContext] = useState<PermissionsRedirectContext | null>(() => readPermissionsRedirectContext());

  useEffect(() => {
    const syncContext = () => {
      setContext(readPermissionsRedirectContext());
    };
    window.addEventListener(PERMISSIONS_CONTEXT_EVENT, syncContext);
    window.addEventListener("popstate", syncContext);
    return () => {
      window.removeEventListener(PERMISSIONS_CONTEXT_EVENT, syncContext);
      window.removeEventListener("popstate", syncContext);
    };
  }, []);

  const access = useQuery({
    ...systemAccessQuery,
    refetchInterval: (query) => {
      if (!asked.length) return false;
      const data = query.state.data;
      const caps = data?.capabilities ?? [];
      const hasMissing = switchable(caps).some((row) => row.status !== "granted");
      const restartPending = Boolean(data?.process_restart_required || caps.some((row) => row.restart_required));
      return hasMissing || restartPending ? 1500 : false;
    },
  });

  const allRows = access.data?.capabilities ?? [];
  const rawRows = displayable(allRows);
  const requestedSet = new Set(context?.capabilities ?? []);
  const rows = requestedSet.size > 0
    ? [...rawRows.filter((r) => requestedSet.has(r.id)), ...rawRows.filter((r) => !requestedSet.has(r.id))]
    : rawRows;

  const requestedRows = rawRows.filter((r) => requestedSet.has(r.id));
  const requestedPending = requestedRows.filter((r) => r.status !== "granted" || r.restart_required);
  const requestedReady = requestedRows.length > 0 && requestedPending.length === 0;
  const requestedActionable = switchable(requestedPending).filter((r) => r.status !== "granted");

  const actionable = switchable(allRows);
  const missingActionable = actionable.filter((row) => row.status !== "granted");
  const readyState = permissionsReady(access.data?.capabilities);
  const needsRestart = Boolean(
    access.data?.process_restart_required
    || allRows.some((row) => row.restart_required),
  );
  const settings = useSettingsData<{ settings?: SettingRow[] }>(SETTINGS_URL);
  const allowAnyAppOn = settings?.settings?.find((row) => row.key === ALLOW_ANY_APP)?.value === true;
  const pairedOn = settings?.settings?.find((row) => row.key === PAIRED_DEVICES)?.value === true;
  const canRelaunch = Boolean(desktopBridge()?.relaunchForPermissions);

  async function turnOn(row: Capability) {
    setAsked((list) => (list.includes(row.id) ? list : [...list, row.id]));
    await turnOnCapability(row);
    void access.refetch();
  }

  async function turnOnTargets(targets: Capability[]) {
    if (!targets.length) return;
    setAsked((list) => [...new Set([...list, ...targets.map((r) => r.id)])]);
    if (targets.length === 1) {
      await turnOnCapability(targets[0]);
    } else {
      await turnOnAllCapabilities(access.data?.platform, targets);
    }
    void access.refetch();
  }

  async function handleRelaunch() {
    const relaunch = desktopBridge()?.relaunchForPermissions;
    if (!relaunch) return;
    setRestarting(true);
    await relaunch().catch(() => {
      setRestarting(false);
    });
  }

  function returnToPrevious() {
    const target = context?.returnTo;
    clearPermissionsRedirectContext();
    setContext(null);
    if (target) {
      navigate(target);
    }
  }

  function dismissContext() {
    clearPermissionsRedirectContext();
    setContext(null);
  }

  const hostLabel = access.data?.host || text("This computer", "这台电脑");
  const platformLabel = access.data?.platform || "";
  const identityValue = access.data?.identity?.bundle_id || access.data?.executable || "";
  const requestedLabelsEn = requestedPending.map((r) => capabilityName(r, (en) => en));
  const requestedLabelsZh = requestedPending.map((r) => capabilityName(r, (_en, zh) => zh));
  const targetApp = context?.targetApp?.trim();

  return (
    <SettingsPage
      title={text("Permissions", "权限")}
      description={text(
        "Manage OS permissions on this computer, default execution permission mode, global security rules, and sandbox isolation.",
        "管理这台电脑的系统权限、默认执行权限模式、全局安全策略与沙箱隔离。",
      )}
      actions={(
        <div className="flex flex-wrap items-center gap-2">
          {context?.returnTo ? (
            <Button variant="ghost" size="sm" onClick={returnToPrevious}>
              {text("Back", "返回")}
            </Button>
          ) : null}
          <Button
            variant="elevated"
            size="sm"
            disabled={access.isFetching}
            onClick={() => void access.refetch()}
          >
            {access.isFetching ? text("Checking…", "检查中…") : text("Refresh", "刷新状态")}
          </Button>
          {missingActionable.length >= 1 ? (
            <Button size="sm" onClick={() => void turnOnTargets(missingActionable)}>
              {missingActionable.length === 1
                ? text("Turn on missing", "开启缺失权限")
                : text("Turn on all", "一键开启全部权限")}
            </Button>
          ) : null}
        </div>
      )}
    >
      {needsRestart ? (
        <div
          className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-accent-yellow/30 bg-accent-yellow/10 px-4 py-3 text-fs-sm"
          role="status"
        >
          <span className="min-w-0 flex-1 text-text-primary">
            {text(
              "Screen Recording is enabled. Restart OpenProgram once to apply it.",
              "屏幕录制已开启，重启一次 OpenProgram 即可生效。",
            )}
          </span>
          {canRelaunch ? (
            <Button size="sm" variant="elevated" disabled={restarting} onClick={() => void handleRelaunch()}>
              {restarting ? text("Restarting…", "正在重启…") : text("Restart OpenProgram", "重启 OpenProgram")}
            </Button>
          ) : null}
        </div>
      ) : null}

      {requestedRows.length > 0 ? (
        requestedReady ? (
          <div
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-accent-green/30 bg-accent-green/10 px-4 py-3 text-fs-sm"
            role="status"
          >
            <span className="inline-flex min-w-0 flex-1 items-center gap-2 text-text-primary">
              <SolarIcon name="check-circle" size={16} className="shrink-0 text-accent-green" aria-hidden="true" />
              {text("Required permissions are ready.", "所需权限已就绪。")}
            </span>
            {context?.returnTo ? (
              <Button size="sm" onClick={returnToPrevious}>
                {text("Return", "返回继续")}
              </Button>
            ) : (
              <Button size="sm" variant="elevated" onClick={dismissContext}>
                {text("Done", "完成")}
              </Button>
            )}
          </div>
        ) : (
          <div
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-accent-blue/30 bg-accent-blue/10 px-4 py-3 text-fs-sm"
            role="status"
          >
            <span className="min-w-0 flex-1 text-text-primary">
              {targetApp
                ? text(
                  `Confirm ${requestedLabelsEn.join(", ")} to continue using ${targetApp}.`,
                  `请在此开启「${requestedLabelsZh.join("、")}」权限以继续操作 ${targetApp}。`,
                )
                : text(
                  `Confirm ${requestedLabelsEn.join(", ")} to continue.`,
                  `请在此开启「${requestedLabelsZh.join("、")}」权限以继续当前任务。`,
                )}
            </span>
            {requestedActionable.length > 0 ? (
              <Button size="sm" onClick={() => void turnOnTargets(requestedActionable)}>
                {text("Turn on needed", "开启所需权限")}
              </Button>
            ) : null}
          </div>
        )
      ) : null}

      <SettingsSection
        title={text("This computer", "这台电脑")}
        description={text(
          "Current host status and app identity used for OS permission grants.",
          "当前设备状态以及系统授权绑定的应用身份。",
        )}
      >
        <SettingsRow
          label={hostLabel}
          description={[platformLabel, identityValue].filter(Boolean).join(" · ") || undefined}
        >
          {readyState === true ? (
            <Badge variant="success" dot>{text("Ready", "已就绪")}</Badge>
          ) : readyState === false ? (
            <Badge variant="warning" dot>
              {needsRestart ? text("Restart to apply", "需重启生效") : text("Needs attention", "需授权")}
            </Badge>
          ) : null}
        </SettingsRow>
      </SettingsSection>

      <SettingsSection
        title={text("System capabilities", "系统权限")}
        description={text(
          "Each capability reflects live OS status and refreshes when you return from System Settings.",
          "每项能力都会显示实时系统状态，从系统设置切回后自动刷新。",
        )}
      >
        {rows.length === 0 ? (
          access.isLoading ? (
            <DelayedLoading loading rows={4} compact className="py-2" />
          ) : (
            <SettingsRow
              label={text("No OS capability entries", "暂无可配置的系统权限项")}
              description={access.isError ? text("Could not reach local worker permission probe.", "暂时无法连接到本地权限检测服务。") : undefined}
            />
          )
        ) : (
          rows.map((row) => {
            const ready = row.status === "granted" && !row.restart_required;
            const highlighted = requestedSet.has(row.id) && !ready;
            const what = WHAT_IT_DOES[row.id];
            const helpText = row.instruction || row.detail;
            const extraHelp = !ready && row.request_mode === "none" && helpText
              ? text(helpText, row.instruction_zh || row.detail_zh || helpText) : undefined;
            const descParts = [what ? text(...what) : undefined, extraHelp].filter(Boolean);
            return (
              <SettingsRow
                key={row.id}
                label={(
                  <span className="inline-flex flex-wrap items-center gap-2">
                    <span>{capabilityName(row, text)}</span>
                    {highlighted ? (
                      <Badge variant="accent">
                        {text("Requested", "当前需要")}
                      </Badge>
                    ) : null}
                  </span>
                )}
                description={descParts.length ? descParts.join(" — ") : undefined}
              >
                {ready ? (
                  <Badge variant="success" dot data-capability={row.id}>
                    {text("On", "已打开")}
                  </Badge>
                ) : row.restart_required ? (
                  <Badge variant="warning" dot data-capability={row.id}>
                    {text("Restart to apply", "需重启生效")}
                  </Badge>
                ) : row.request_mode === "native" ? (
                  <Button variant="elevated" data-capability={row.id} onClick={() => void turnOn(row)}>
                    {text("Turn on", "打开")}
                  </Button>
                ) : row.request_mode === "settings" && row.settings_available ? (
                  <Button variant="elevated" data-capability={row.id} onClick={() => void turnOn(row)}>
                    {text("Open Settings", "打开设置")}
                  </Button>
                ) : (
                  <span className="text-fs-sm text-text-muted" data-capability={row.id}>
                    {row.status === "unsupported" ? text("Unsupported", "不支持") : text("Unavailable", "不可用")}
                  </span>
                )}
              </SettingsRow>
            );
          })
        )}
      </SettingsSection>

      <SettingsSection
        title={text("Desktop automation", "桌面自动化")}
        description={text(
          "What computer_use may operate on this computer, and how.",
          "computer_use 在这台电脑上可以操作什么，以及如何操作。",
        )}
      >
        <SettingsRow
          htmlFor="permissions-allow-any-app"
          label={text("Allow operating any application", "允许操作任意应用")}
          description={text(
            "When on, operating local apps no longer asks per application. Password fields, system authentication windows, OpenProgram's own windows, browsers, and apps in the refused list remain protected or still ask.",
            "打开后，操作本机应用不再逐个询问。密码框、系统认证窗口、OpenProgram 自己的窗口和拒绝列表中的应用仍然拒绝，浏览器仍按原有规则询问。",
          )}
        >
          <Switch
            id="permissions-allow-any-app"
            data-setting={ALLOW_ANY_APP}
            aria-label={text("Allow operating any application", "允许操作任意应用")}
            checked={allowAnyAppOn}
            disabled={!settings}
            onCheckedChange={(on) => void updateAllowAnyAppSetting(on)}
          />
        </SettingsRow>
        <SchemaSettings group="Computer use" only="computer_use.refused_apps" />
        <SettingsRow
          htmlFor="permissions-paired-devices"
          label={text("Let paired devices operate this computer", "允许配对的设备操作这台电脑")}
          description={text(
            "Their computer_use calls run here, with these permissions and this computer's rules.",
            "它们的电脑操作在这里执行，使用这里的权限和规则。",
          )}
        >
          <Switch
            id="permissions-paired-devices"
            data-setting={PAIRED_DEVICES}
            aria-label={text("Let paired devices operate this computer", "允许配对的设备操作这台电脑")}
            checked={pairedOn}
            disabled={!settings}
            onCheckedChange={(on) => void updatePairedDevicesSetting(on)}
          />
        </SettingsRow>
        <SchemaSettings group="Computer use" only="computer_use.whole_screen" />
        <SchemaSettings group="Computer use" only="computer_use.locked_use" />
        <SchemaSettings group="Computer use" only="computer_use.delivery_mode" />
      </SettingsSection>

      <SchemaSettings group="Security" title={text("Default Permission Mode", "默认权限模式")} />

      <SecurityPolicySection />

      <SchemaSettings group="Sandbox" title={text("Sandbox & Isolation", "沙箱与隔离")} />
    </SettingsPage>
  );
}
