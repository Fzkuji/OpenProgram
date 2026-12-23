"use client";

/** The shell a terminal runs, and the menu behind its name: a further tab
 *  with another installed shell, and the shell new terminals start with. */
import { useState } from "react";
import { ChevronDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuRow } from "@/components/ui/menu/menu-parts";
import { GROUP_LABEL, MENU_NOTE, MENU_PANEL, MENU_SEPARATOR, itemCls } from "@/components/ui/menu/menu-styles";
import type { DesktopTerminalApi, DesktopTerminalShell } from "@/lib/desktop/desktop-bridge-types";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";

const item = itemCls(false);

export function TerminalShellMenu({ api, current }: {
  api: DesktopTerminalApi;
  /** The name of the shell this terminal runs; empty until it has started. */
  current: string;
}) {
  const { text } = useTranslation();
  const [shells, setShells] = useState<DesktopTerminalShell[] | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);

  // Read on every opening: a shell can be installed while the App runs.
  const load = () => {
    void api.shells?.().then((result) => {
      setShells(result.shells);
      setChosen(result.default_shell);
    }).catch(() => setShells((known) => known ?? []));
  };
  const choose = (shell: DesktopTerminalShell) => {
    void api.setDefaultShell?.(shell.id).then((result) => {
      if (!result.ok) throw new Error("default_shell_not_saved");
      setChosen(shell.id);
      showToast(text(`New terminals start with ${shell.label}`, `新终端将使用 ${shell.label}`));
    }).catch(() => showToast(text("The default shell was not saved", "默认 shell 没有保存")));
  };

  return (
    <DropdownMenu onOpenChange={(open) => { if (open) load(); }}>
      <DropdownMenuTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="min-w-0 shrink-0 gap-1 px-1.5"
          aria-label={text("Shell of this terminal", "此终端的 shell")}>
          <strong>{current || text("Terminal", "终端")}</strong>
          <ChevronDown className="size-3.5" aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className={`${MENU_PANEL} min-w-[200px]`}>
        {shells?.length ? (
          <>
            <div className={GROUP_LABEL}>{text("Open a new tab with", "用以下 shell 打开新标签页")}</div>
            {shells.map((shell) => (
              <DropdownMenuItem key={shell.id} className={item}
                onSelect={() => useCenterTabs.getState().openShellTab(shell)}>
                <MenuRow glyph="code-square" label={shell.label} />
              </DropdownMenuItem>
            ))}
            {api.setDefaultShell && (
              <>
                <DropdownMenuSeparator className={MENU_SEPARATOR} />
                <DropdownMenuSub>
                  <DropdownMenuSubTrigger className={item}>
                    <MenuRow glyph="settings" label={text("Default shell", "默认 shell")}
                      trail={shells.find((shell) => shell.id === chosen)?.label} submenu />
                  </DropdownMenuSubTrigger>
                  <DropdownMenuSubContent className={`${MENU_PANEL} min-w-[180px]`}>
                    {shells.map((shell) => (
                      <DropdownMenuItem key={shell.id} className={item} onSelect={() => choose(shell)}>
                        <MenuRow label={shell.label} checked={shell.id === chosen} />
                      </DropdownMenuItem>
                    ))}
                  </DropdownMenuSubContent>
                </DropdownMenuSub>
              </>
            )}
          </>
        ) : (
          <div className={MENU_NOTE}>{shells
            ? text("No shell was found.", "没有找到 shell。")
            : text("Looking for installed shells…", "正在查找已安装的 shell…")}</div>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
