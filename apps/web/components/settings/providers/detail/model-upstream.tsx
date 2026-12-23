"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { SimpleSelect } from "@/components/ui/select";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";

type Reply = { upstream: string; endpoints: { slug: string; name: string }[] };

export default function ModelUpstream({ model, onClose }: { model: string; onClose: () => void }) {
  const { text } = useTranslation();
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const query = useQuery({ queryKey: ["model-upstream", model], staleTime: 0, queryFn: ({ signal }) =>
    jsonFetch<Reply>(`/api/gateway/model-upstreams/endpoints?model=${encodeURIComponent(model)}`, { signal }) });
  const client = useQueryClient();
  const slash = model.indexOf("/");
  const provider = model.slice(0, slash);
  const modelId = model.slice(slash + 1);
  const savedQuery = useQuery({ queryKey: ["saved-model-upstreams", provider], staleTime: 0, queryFn: ({ signal }) =>
    jsonFetch<{ upstreams: Record<string, Record<string, string>> }>(
      `/api/gateway/model-upstreams?provider=${encodeURIComponent(provider)}`, { signal }) });
  const options = [{ value: "", label: text("OpenRouter default", "由 OpenRouter 选择") },
    ...(query.data?.endpoints ?? []).map((e) => ({ value: e.slug, label: e.name === e.slug ? e.name : `${e.name} · ${e.slug}` }))];
  const saved = savedQuery.data?.upstreams[provider]?.[modelId] ?? "";
  if (saved && !options.some((o) => o.value === saved)) options.push({ value: saved, label: saved });
  async function save() {
    setBusy(true);
    setError("");
    try {
      const result = await jsonFetch<{ upstreams: Record<string, string> }>("/api/gateway/model-upstreams", { method: "PUT", body: JSON.stringify({ model, upstream: draft }) });
      client.setQueryData(["saved-model-upstreams", provider], { upstreams: { [provider]: result.upstreams } });
      onClose();
    } catch (e) { setError(String(e)); } finally { setBusy(false); }
  }
  return <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose(); }}>
    <DialogContent className="max-h-[86vh] overflow-y-auto">
      <DialogHeader>
        <DialogTitle>{text("Upstream provider", "上游服务商")}</DialogTitle>
        <DialogDescription className="font-mono text-fs-sm text-text-muted">{model}</DialogDescription>
      </DialogHeader>
      {query.isError && <Button variant="link" onClick={() => void query.refetch()}>{text("Could not load upstreams. Retry", "无法加载上游，重试")}</Button>}
      {savedQuery.isError ? <Button variant="link" onClick={() => void savedQuery.refetch()}>{text("Could not read saved setting. Retry", "无法读取已保存的设置，重试")}</Button>
        : savedQuery.data ? <SimpleSelect aria-label={text("Upstream provider", "上游服务商")} value={draft ?? saved}
            disabled={busy} options={options} onValueChange={setDraft} />
        : <p role="status" className="text-fs-sm text-text-muted">{text("Loading…", "加载中…")}</p>}
      {error && <p role="alert" className="text-fs-sm text-destructive">{error}</p>}
      <DialogFooter>
        <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
        <Button disabled={busy || !savedQuery.data || savedQuery.isError || draft === null || draft === saved} onClick={() => void save()}>{text("Save", "保存")}</Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>;
}
