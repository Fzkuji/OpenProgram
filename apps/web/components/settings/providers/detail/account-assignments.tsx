"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { SimpleSelect } from "@/components/ui/select";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { credentialName } from "./credential-model";
import type { CredentialRow } from "../types";

type Picks = { agents: Record<string, string> };
type Harness = { id: string; label: string; gateway: boolean };

export default function AccountEditor({ provider, rows }: { provider: string; rows: CredentialRow[] }) {
  const { text } = useTranslation();
  const client = useQueryClient();
  const key = ["agent-accounts", provider];
  const picks = useQuery({ queryKey: key, staleTime: 0, queryFn: ({ signal }) =>
    jsonFetch<Picks>(`/api/gateway/agent-accounts?provider=${encodeURIComponent(provider)}`, { signal }) });
  const harnesses = useQuery({ queryKey: ["account-assignment-harnesses"], staleTime: 0, queryFn: ({ signal }) =>
    jsonFetch<{ harnesses: Harness[] }>("/api/harnesses/models", { signal }) });
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  if (picks.isError || harnesses.isError) return <Button variant="link" onClick={() => { void picks.refetch(); void harnesses.refetch(); }}>
    {text("Could not load assignments. Retry", "无法加载分配设置，重试")}</Button>;
  if (!picks.data || !harnesses.data) return <p role="status">{text("Loading…", "加载中…")}</p>;
  const agents = new Map(harnesses.data.harnesses.filter((a) => a.gateway).map((a) => [a.id, a.label]));
  agents.set("openprogram", "OpenProgram");
  for (const id of Object.keys(picks.data.agents)) if (!agents.has(id)) agents.set(id, id);
  const options = [{ value: "", label: text("All accounts", "所有账号") },
    ...rows.map((row) => ({ value: row.id, label: credentialName(row, text) }))];
  async function save() {
    setSaving(true);
    setError("");
    try {
      for (const [agent, account] of Object.entries(draft)) {
        const result = await jsonFetch<Picks>("/api/gateway/agent-accounts", {
          method: "PUT", body: JSON.stringify({ provider, agent, account }),
        });
        client.setQueryData(key, result);
        setDraft((previous) => { const next = { ...previous }; delete next[agent]; return next; });
      }
    } catch (e) { setError(String(e)); } finally { setSaving(false); }
  }
  return <div className="grid gap-2">
    {Array.from(agents, ([id, label]) => {
      const saved = picks.data.agents[id] ?? "";
      const value = draft[id] ?? saved;
      const choices = value && !options.some((o) => o.value === value) ? [...options, { value, label: value }] : options;
      return <div key={id} className="flex items-center justify-between gap-2"><span>{label}</span>
        <SimpleSelect size="sm" aria-label={label} disabled={saving} options={choices} value={value}
          onValueChange={(v) => setDraft((previous) => {
            const next = { ...previous, [id]: v };
            if (v === saved) delete next[id];
            return next;
          })} /></div>;
    })}
    {error && <p role="alert">{error}</p>}
    <Button size="sm" className="justify-self-end" disabled={saving || !Object.keys(draft).length}
      onClick={() => void save()}>{text("Save", "保存")}</Button>
  </div>;
}
