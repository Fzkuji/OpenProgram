"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { SettingsHeading } from "@/components/settings/settings-ui";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import type { QuotaLimitWire } from "@/lib/settings/provider-status.generated";
import { fmtAmount, fmtPercent, leftFraction } from "../status/model";
import styles from "../status/status.module.css";

type RemoteCard = {
  provider: string;
  label: string;
  account_label?: string;
  limits?: QuotaLimitWire[];
  error?: string;
  read_error?: string;
};
export type RemoteModelScope = "local" | "smart" | "all";

type RemoteStatus = {
  ok: boolean;
  addresses: string[];
  reached: string;
  self: boolean;
  keep_self: boolean;
  library: boolean;
  library_note: string;
  connect_agents: boolean;
  mcp: boolean;
  mcp_server: string;
  model_scope?: RemoteModelScope;
  machine_id?: string;
  quotas: RemoteCard[];
};
type Options = Partial<
  Pick<
    RemoteStatus,
    "keep_self" | "library" | "connect_agents" | "mcp" | "addresses" | "model_scope"
  >
>;

export function useRemoteProvider(providerId: string, enabled: boolean) {
  const [status, setStatus] = useState<RemoteStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const locked = useRef(false);
  const url = `/api/providers/${encodeURIComponent(providerId)}/remote`;
  const request = useCallback(
    async (path: string, init?: RequestInit) => {
      const response = await fetch(url + path, init);
      const body = (await response.json()) as RemoteStatus & {
        error?: unknown;
      };
      if (!response.ok || body.ok === false || body.error)
        throw new Error(errorDetailText(body.error, `HTTP ${response.status}`));
      return body;
    },
    [url],
  );
  useEffect(() => {
    const current = ++generation.current;
    if (enabled)
      void request("")
        .then((data) => {
          if (generation.current === current) setStatus(data);
        })
        .catch((e: Error) => {
          if (generation.current === current) setError(e.message);
        });
    return () => {
      generation.current++;
    };
  }, [enabled, request]);
  const run = useCallback(
    async (
      path: string,
      init: RequestInit,
      update: "status" | "quotas" | "reload",
    ) => {
      if (locked.current) return false;
      locked.current = true;
      setBusy(true);
      setError(null);
      const current = ++generation.current;
      try {
        const data = await request(path, init);
        const result = update === "reload" ? await request("") : data;
        if (generation.current === current) {
          if (update === "quotas")
            setStatus((s) => (s ? { ...s, quotas: result.quotas } : s));
          else setStatus(result);
        }
        return generation.current === current;
      } catch (e) {
        if (generation.current === current)
          setError(e instanceof Error ? e.message : String(e));
        return false;
      } finally {
        if (generation.current === current) {
          locked.current = false;
          setBusy(false);
        }
      }
    },
    [request],
  );
  const setOptions = useCallback(
    (options: Options) =>
      run(
        "",
        {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(options),
        },
        "status",
      ),
    [run],
  );
  const reload = useCallback(() => run("", { method: "GET" }, "status"), [run]);
  const syncLibrary = useCallback(
    () => run("/library", { method: "POST" }, "reload"),
    [run],
  );
  const refreshQuotas = useCallback(
    () => run("/quotas/refresh", { method: "POST" }, "quotas"),
    [run],
  );
  return {
    providerId,
    status,
    error,
    busy,
    reload,
    setOptions,
    syncLibrary,
    refreshQuotas,
  };
}
type Remote = ReturnType<typeof useRemoteProvider>;

export function RemoteSelfNotice({
  remote,
  onChanged,
}: {
  remote: Remote;
  onChanged: () => void;
}) {
  const { text } = useTranslation();
  const s = remote.status;
  if (!s?.self) return null;
  const setKeepSelf = async (value: boolean) => {
    if (await remote.setOptions({ keep_self: value })) onChanged();
  };
  if (s.keep_self)
    return (
      <div className="flex items-center justify-between">
        <span>{text("Connect this computer", "接入本机")}</span>
        <Switch
          checked
          disabled={remote.busy}
          aria-label={text("Connect this computer", "接入本机")}
          onCheckedChange={(value) => void setKeepSelf(value)}
        />
      </div>
    );
  return (
    <div className="flex flex-wrap items-center gap-3 rounded-lg border p-3">
      <div className="flex-1">
        <strong>
          {text(
            "This address is this computer's OpenProgram",
            "这个地址就是这台电脑的 OpenProgram",
          )}
        </strong>
        <p className="text-fs-sm text-text-muted">
          {text(
            "Its models are already here, so they are not connected.",
            "它的模型本来就在这里，所以没有接进来。",
          )}
        </p>
      </div>
      <Button
        size="sm"
        disabled={remote.busy}
        onClick={() => void setKeepSelf(true)}
      >
        {text("Connect anyway", "仍然接入")}
      </Button>
    </div>
  );
}

export function RemoteSharing({
  remote,
  name,
  onChanged,
}: {
  remote: Remote;
  name: string;
  onChanged?: () => void;
}) {
  const { text } = useTranslation();
  const { status: s, busy } = remote;
  if (!s)
    return remote.error ? (
      <div
        role="alert"
        className="flex items-center gap-3 text-fs-sm text-danger"
      >
        {remote.error}
        <Button
          size="sm"
          variant="elevated"
          disabled={busy}
          onClick={() => void remote.reload()}
        >
          {text("Retry", "重试")}
        </Button>
      </div>
    ) : null;
  const scope: RemoteModelScope = s.model_scope ?? "all";
  const scopeDesc =
    scope === "local"
      ? text(
          `Only local GPU / inference models running on ${name}.`,
          `仅同步 ${name} 上运行的本地模型（Ollama、vLLM、MLX 等）。`,
        )
      : scope === "smart"
        ? text(
            `All local models on ${name}, plus cloud models not already enabled here.`,
            `自动同步 ${name} 的全部本地模型，并仅补充本机尚未启用的云端模型，避免重复项。`,
          )
        : text(
            `Every model enabled on ${name}.`,
            `同步 ${name} 上已启用的全部模型。`,
          );
  const rows = [
    {
      key: "library" as const,
      label: text("Skills", "技能"),
      description: text(
        "Your own skills take precedence when names match.",
        "同名时使用你自己的技能。",
      ),
    },
    {
      key: "connect_agents" as const,
      label: text("Agents", "Agent"),
      description: text(
        `Connect agents that are connected on ${name} and installed here.`,
        `在 ${name} 上已连接、这里也安装的 Agent 会一起连接。`,
      ),
    },
    {
      key: "mcp" as const,
      label: text("MCP servers", "MCP 服务器"),
      description: s.mcp_server
        ? text(
            `Available on the MCP page as ${s.mcp_server}.`,
            `已作为 ${s.mcp_server} 加到 MCP 页面。`,
          )
        : text(
            "Make its MCP tools available here.",
            "在这里使用它的 MCP 工具。",
          ),
    },
  ];
  return (
    <section
      className="flex flex-col gap-3"
      aria-label={text(`Shared from ${name}`, `从 ${name} 共享`)}
    >
      <SettingsHeading title={text(`Shared from ${name}`, `从 ${name} 共享`)} />
      <div className="flex flex-wrap items-center justify-between gap-4 border-b py-2">
        <div className="min-w-0 flex-1">
          <div>{text("Models", "模型范围")}</div>
          <p className="text-fs-sm text-text-muted">{scopeDesc}</p>
        </div>
        <ToggleGroup
          type="single"
          variant="segmented"
          size="sm"
          value={scope}
          disabled={busy}
          aria-label={text("Models scope", "模型范围")}
          onValueChange={(value) => {
            if (!value || value === scope) return;
            void remote
              .setOptions({ model_scope: value as RemoteModelScope })
              .then((ok) => {
                if (ok) onChanged?.();
              });
          }}
        >
          <ToggleGroupItem value="local">
            {text("Local only", "仅本地模型")}
          </ToggleGroupItem>
          <ToggleGroupItem value="smart">
            {text("Smart", "智能补充")}
          </ToggleGroupItem>
          <ToggleGroupItem value="all">
            {text("All", "全部模型")}
          </ToggleGroupItem>
        </ToggleGroup>
      </div>
      {rows.map((row) => (
        <div
          key={row.key}
          className="flex items-center justify-between gap-4 border-b py-2"
        >
          <div>
            <div>{row.label}</div>
            <p className="text-fs-sm text-text-muted">{row.description}</p>
            {row.key === "library" && s.library_note ? (
              <p className="text-fs-sm text-text-muted">{s.library_note}</p>
            ) : null}
          </div>
          <Switch
            checked={s[row.key]}
            disabled={busy}
            aria-label={row.label}
            onCheckedChange={(v) => void remote.setOptions({ [row.key]: v })}
          />
        </div>
      ))}
      <div>
        <Button
          size="sm"
          variant="elevated"
          disabled={busy || !s.library}
          onClick={() => void remote.syncLibrary()}
        >
          {text("Sync Library", "同步资料库")}
        </Button>
      </div>
      {remote.error ? (
        <p role="alert" className="text-fs-sm text-danger">
          {remote.error}
        </p>
      ) : null}
    </section>
  );
}

export function RemoteAddresses({ remote }: { remote: Remote }) {
  const { text } = useTranslation();
  const [address, setAddress] = useState("");
  const [expanded, setExpanded] = useState(false);
  const panelId = `backup-addresses-${remote.providerId}`;
  const s = remote.status;
  if (!s) return null;
  const backups = (s.addresses ?? []).slice(1);
  const add = async () => {
    if (
      !remote.busy &&
      backups.length < 8 &&
      address.trim() &&
      (await remote.setOptions({ addresses: [...backups, address.trim()] }))
    )
      setAddress("");
  };
  return (
    <div>
      <div className="flex items-center justify-between gap-3">
        <span className="text-fs-sm">
          {text("Backup addresses", "备用地址")} ({backups.length}/8)
        </span>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          aria-expanded={expanded}
          aria-controls={panelId}
          onClick={() => setExpanded((open) => !open)}
        >
          <MorphLabel text={expanded ? text("Hide", "收起") : text("Manage", "管理")} />
        </Button>
      </div>
      <MotionDrawer id={panelId} open={expanded}>
        <div className="mt-2 flex flex-col gap-2">
            <div>
              <p className="text-fs-sm text-text-muted">
                {text(
                  "If an address cannot be reached, try the next one. Up to 8 backup addresses.",
                  "地址无法连接时依次尝试下一个，最多 8 个备用地址。",
                )}
              </p>
            </div>
            {backups.map((a) => (
              <div key={a} className="flex items-center gap-2">
                <span className="min-w-0 flex-1 break-all font-mono text-fs-sm">
                  {a}
                </span>
                {s.reached === a ? (
                  <span className="text-fs-sm text-text-muted">
                    {text("Last connected", "上次连上")}
                  </span>
                ) : null}
                <Button
                  size="sm"
                  variant="ghost"
                  disabled={remote.busy}
                  aria-label={text(
                    `Remove backup address ${a}`,
                    `移除备用地址 ${a}`,
                  )}
                  onClick={() =>
                    void remote.setOptions({
                      addresses: backups.filter((item) => item !== a),
                    })
                  }
                >
                  {text("Remove", "移除")}
                </Button>
              </div>
            ))}
            <div className="flex gap-2">
              <Input
                aria-label={text("Backup address", "备用地址")}
                disabled={remote.busy}
                placeholder={text("Add a backup address", "添加备用地址")}
                value={address}
                onChange={(e) => setAddress(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void add();
                }}
              />
              <Button
                size="sm"
                disabled={remote.busy || backups.length >= 8 || !address.trim()}
                onClick={() => void add()}
              >
                {text("Add address", "添加地址")}
              </Button>
            </div>
        </div>
      </MotionDrawer>
    </div>
  );
}

export function RemoteQuotas({ remote }: { remote: Remote }) {
  const { text } = useTranslation();
  const s = remote.status;
  if (!s) return null;
  return (
    <div className="flex flex-col gap-3">
      <div className={styles.panelHead}>
        <span>{text("Remote quotas", "远端额度")}</span>
        <span className="flex-1" />
        <Button
          size="sm"
          variant="elevated"
          disabled={remote.busy}
          onClick={() => void remote.refreshQuotas()}
        >
          {text("Refresh remote quotas", "刷新远端额度")}
        </Button>
      </div>
      {(s.quotas ?? []).length ? (
        s.quotas.map((card, index) => (
          <div
            key={`${card.provider}:${index}`}
            className="rounded-lg border p-3"
          >
            <strong>{card.label || card.provider}</strong>
            {card.account_label ? <p className="text-fs-sm text-text-muted">{card.account_label}</p> : null}
            {card.error ? (
              <p className="text-fs-sm text-text-muted">
                {card.error}
              </p>
            ) : null}
            {card.read_error && card.read_error !== card.error ? (
              <p className="text-fs-sm text-text-muted">{card.read_error}</p>
            ) : null}
            {(card.limits ?? []).map((limit, i) => (
              <div
                key={`${limit.limit_key}:${i}`}
                className="flex justify-between gap-3 text-fs-sm"
              >
                <span>{limit.label}</span>
                <span>
                  {limit.unit === "percent"
                    ? fmtPercent(leftFraction(limit))
                    : fmtAmount(limit.remaining, limit.unit, text)}{" "}
                  {text("left", "剩余")}
                </span>
              </div>
            ))}
          </div>
        ))
      ) : (
        <p className="text-fs-sm text-text-muted">
          {text("No remote quota data", "没有远端额度数据")}
        </p>
      )}
    </div>
  );
}
