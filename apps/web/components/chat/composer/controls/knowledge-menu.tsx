"use client";

/** "Knowledge" in the options menu: the collections the conversation searches, each with a check, and the way to
 *  the Knowledge page. */
import { SolarIcon } from "@/components/solar-icons";
import { KnowledgeIcon } from "../icons";
import {
  DropdownMenuItem, DropdownMenuSeparator, DropdownMenuSub, DropdownMenuSubContent, DropdownMenuSubTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { MENU_ITEM_STATES, MENU_NOTE, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import { useTranslation } from "@/lib/i18n";
import { navigate } from "@/lib/nav/navigate";
import { cn } from "@/lib/utils";
import type { useKnowledgeChoice } from "./toggles/use-knowledge-choice";

/** What the row says of the choice: nothing without collections. */
export function knowledgeSummary({ ready, collections, used, choice }: Pick<ReturnType<typeof useKnowledgeChoice>, "ready" | "collections" | "used" | "choice">,
  text: (en: string, zh: string) => string): string {
  if (!ready || !collections.length) return "";
  if (!used.length) return text("None", "不使用");
  const names = used.length === 1 ? used[0]!.name : text(`${used.length} collections`, `${used.length} 个知识库`);
  return choice === null ? text(`${names} (default)`, `${names}（默认）`) : names;
}

export function KnowledgeMenu({ knowledge }: { knowledge: ReturnType<typeof useKnowledgeChoice> }) {
  const { text } = useTranslation();
  const item = cn(itemCls(false), MENU_ITEM_STATES);
  return (
    <DropdownMenuSub>
      <DropdownMenuSubTrigger className={item}>
        <MenuRow icon={<KnowledgeIcon size={16} />} label={text("Knowledge", "知识库")}
          trail={<span className="max-w-32 truncate">{knowledgeSummary(knowledge, text)}</span>} submenu />
      </DropdownMenuSubTrigger>
      <DropdownMenuSubContent className={cn(MENU_PANEL, "min-w-[200px] max-w-[320px]")}>
        {knowledge.collections.length ? (
          <>
            {knowledge.collections.map((collection) => (
              <DropdownMenuItem key={collection.id} className={item} onSelect={(event) => { event.preventDefault(); knowledge.toggle(collection.id); }}>
                <MenuRow label={collection.name} checked={knowledge.used.some((used) => used.id === collection.id)} />
              </DropdownMenuItem>
            ))}
            <DropdownMenuSeparator className={MENU_SEPARATOR} />
            <DropdownMenuItem className={item} onSelect={(event) => { event.preventDefault(); knowledge.choose(null); }}
              data-tip={text("The collections chosen for every conversation, this project and this Agent", "为所有对话、此项目和此 Agent 选择的知识库")}>
              <MenuRow label={text("As the project and Agent", "跟随项目和 Agent")} checked={knowledge.choice === null} />
            </DropdownMenuItem>
          </>
        ) : knowledge.ready ? <div className={MENU_NOTE}>{text("No collections yet.", "还没有知识库。")}</div>
          : knowledge.failed ? <div className={MENU_NOTE}>{text("The collections could not be read.", "无法读取知识库。")}</div> : null}
        <DropdownMenuItem className={item} onSelect={() => navigate("/knowledge")}>
          <MenuRow icon={<SolarIcon name="settings-minimalistic" size={16} fit="fill" />} label={text("Manage collections", "管理知识库")} />
        </DropdownMenuItem>
      </DropdownMenuSubContent>
    </DropdownMenuSub>
  );
}
