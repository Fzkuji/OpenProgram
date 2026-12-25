"use client";

// Settings → Third-Party Harnesses → "Put agents back when quitting"
// (GET/PUT /api/harnesses/restore-on-quit, backed by
// openprogram/models/gateway/agents/lifecycle.restore_on_quit). Off by
// default: a connected agent keeps pointing at OpenProgram's gateway while
// OpenProgram is stopped. On, stopping OpenProgram gives every connected
// agent its own settings back, and the next start connects them again.

import { useQuery, useQueryClient } from "@tanstack/react-query";

import { SettingsRow, SettingsSection } from "../settings-ui";
import { Switch } from "@/components/ui/switch";
import { jsonFetch } from "@/lib/net/fetch-client";
import { useTranslation } from "@/lib/i18n";

const QUERY_KEY = ["harness-restore-on-quit"] as const;
const ENDPOINT = "/api/harnesses/restore-on-quit";

export function RestoreOnQuit() {
  const { text } = useTranslation();
  const client = useQueryClient();
  const { data } = useQuery({ queryKey: QUERY_KEY, queryFn: () => jsonFetch<{ on: boolean }>(ENDPOINT) });

  async function save(on: boolean) {
    client.setQueryData(QUERY_KEY, { on });
    try {
      client.setQueryData(QUERY_KEY, await jsonFetch<{ on: boolean }>(ENDPOINT, { method: "PUT", body: JSON.stringify({ on }) }));
    } catch {
      void client.invalidateQueries({ queryKey: QUERY_KEY });
    }
  }

  if (!data) return null;
  const label = text("Put agents back when quitting", "退出时还原 Agent");
  return (
    <SettingsSection>
      <SettingsRow
        label={label}
        description={text(
          "When OpenProgram stops, every agent connected here gets its own settings back, and the next start connects it again. Off: they keep pointing at OpenProgram, which can't answer them while it's stopped.",
          "OpenProgram 停止时，这里连接的每个 Agent 都还原成它自己的设置，下次启动时再重新连接。关闭时，它们仍指向 OpenProgram，停止期间无法使用。",
        )}
      >
        <Switch checked={data.on} aria-label={label} onCheckedChange={(on) => void save(on)} />
      </SettingsRow>
    </SettingsSection>
  );
}
