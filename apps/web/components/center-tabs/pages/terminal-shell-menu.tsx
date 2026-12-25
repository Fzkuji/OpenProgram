"use client";

/** The shell a terminal runs, and the menu behind its name: a further tab
 *  with another installed shell, and the shell new terminals start with. In
 *  the Claude Code tab: the shell the command `claude` is started in. */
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

export function TerminalShellMenu({ api, current, preset = "shell" }: {
  api: DesktopTerminalApi;
  preset?: "shell" | "claude";
  /** The name of the shell this terminal runs; empty until it has started. */
  current: string;
}) {
  const { text } = useTranslation();
  const [shells, setShells] = useState<DesktopTerminalShell[] | null>(null);
  const [chosen, setChosen] = useState<string | null>(null);
  const [forClaude, setForClaude] = useState<string | null>(null);

  // Read on every opening: a shell can be installed while the App runs.
  const load = () => {
    void api.shells?.().then((result) => {
      setShells(result.shells);
      setChosen(result.default_shell);
      setForClaude(result.claude_shell ?? null);
    }).catch(() => setShells((known) => known ?? []));
  };
  const choose = (shell: DesktopTerminalShell) => {
    void api.setDefaultShell?.(shell.id).then((result) => {
      if (!result.ok) throw new Error("default_shell_not_saved");
      setChosen(shell.id);
      showToast(text(`New terminals start with ${shell.label}`, `新终端将使用 ${shell.label}`));
    }).catch(() => showToast(text("The default shell was not saved", "默认 shell 没有保存")));
  };
  const chooseForClaude = (shell: DesktopTerminalShell | null) => {
    void api.setClaudeShell?.(shell?.id ?? null).then((result) => {
      if (!result.ok) throw new Error("claude_shell_not_saved");
      setForClaude(shell?.id ?? null);
      const name = shell?.label ?? text("the system's shell", "系统的 shell");
      // A running session is the user's to end.
      showToast(text(`Restart process starts Claude Code in ${name}`, `点“重启进程”后，Claude Code 将在 ${name} 中启动`));
    }).catch(() => showToast(text("The shell for Claude Code was not saved", "Claude Code 使用的 shell 没有保存")));
  };

  return (
    <DropdownMenu onOpenChange={(open) => { if (open) load(); }}>
      <DropdownMenuTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="min-w-0 shrink-0 gap-1 px-1.5"
          aria-label={text("Shell of this terminal", "此终端的 shell")}>
          {/* one language: a product's name */}
          <strong>{preset === "claude" ? "Claude Code" : current || text("Terminal", "终端")}</strong>
          <ChevronDown className="size-3.5" aria-hidden="true" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className={`${MENU_PANEL} min-w-[200px]`}>
        {shells?.length && preset === "claude" ? (
          <>
            <div className={GROUP_LABEL}>{text("Start Claude Code in", "启动 Claude Code 使用的 shell")}</div>
            <DropdownMenuItem className={item} onSelect={() => chooseForClaude(null)}>
              <MenuRow label={text("Automatic", "自动")} checked={forClaude === null} />
            </DropdownMenuItem>
            {shells.map((shell) => (
              <DropdownMenuItem key={shell.id} className={item} onSelect={() => chooseForClaude(shell)}>
                <MenuRow label={shell.label} checked={shell.id === forClaude} />
              </DropdownMenuItem>
            ))}
          </>
        ) : shells?.length ? (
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
