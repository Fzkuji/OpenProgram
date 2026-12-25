"use client";

import { useState } from "react";

import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { useAgents } from "@/lib/agents/agents-query";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { changeCollection, refusalText, setMember, type Collection } from "@/lib/knowledge/collections";
import { useProjectNames } from "@/lib/knowledge/use-project-names";

/** Which conversations use the collection from the start: all of them, or those of some projects and Agents. */
export function UsesSection({ collection, onChanged }: { collection: Collection; onChanged: (next: Collection) => void }) {
  const { text } = useTranslation();
  const agents = useAgents().data ?? [];
  const projects = useProjectNames();
  const [busy, setBusy] = useState("");

  async function apply(key: string, change: () => Promise<Collection>) {
    setBusy(key);
    try { onChanged(await change()); } catch (error) {
      showToast(refusalText(error, text), { tone: "error" });
    } finally { setBusy(""); }
  }
  // One that is gone stays listed while the collection names it, so that it can be taken out.
  const listed = (known: { id: string; name: string }[], used: string[]) => [
    ...known, ...used.filter((id) => !known.some((item) => item.id === id)).map((id) => ({ id, name: text("(deleted)", "（已删除）") })),
  ];
  const choices = (kind: "projects" | "agents", items: { id: string; name: string }[]) => (
    <div className="grid grid-cols-[repeat(auto-fill,minmax(min(14rem,100%),1fr))] gap-x-4 gap-y-3">
      {items.map((item) => {
        const id = `knowledge-${kind}-${item.id}`;
        return (
          <div key={item.id} className="flex min-w-0 items-center gap-2">
            <Checkbox id={id} checked={collection.everywhere || collection[kind].includes(item.id)}
              disabled={collection.everywhere || busy === id}
              onCheckedChange={(on) => void apply(id, () => setMember(collection.id, kind, item.id, on === true))} />
            <Label htmlFor={id} className="min-w-0 truncate font-normal">{item.name}</Label>
          </div>
        );
      })}
    </div>
  );

  return (
    <SettingsSection title={text("Used by", "使用者")} description={text(
      "New messages of these conversations can search the collection. Each conversation can choose others in its options menu.",
      "这些对话的新消息可以搜索此知识库。每个对话都可以在选项菜单中另行选择。",
    )}>
      <SettingsRow label={text("Every conversation", "所有对话")} htmlFor="knowledge-everywhere">
        <Switch id="knowledge-everywhere" checked={collection.everywhere} disabled={busy === "everywhere"}
          onCheckedChange={(on) => void apply("everywhere", () => changeCollection(collection.id, { everywhere: on }))} />
      </SettingsRow>
      <SettingsRow stacked label={text("Projects", "项目")}>{choices("projects", listed(projects, collection.projects))}</SettingsRow>
      <SettingsRow stacked label={text("Agents", "Agent")}>
        {choices("agents", listed(agents.map((agent) => ({ id: agent.id, name: agent.name || agent.id })), collection.agents))}
      </SettingsRow>
    </SettingsSection>
  );
}
