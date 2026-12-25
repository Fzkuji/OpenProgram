"use client";

/** The two settings of what the windows show, on Settings → General: the
 *  simple or the full view, and hiding personal information on screen. */
import { useSyncExternalStore } from "react";

import { Switch } from "@/components/ui/switch";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { useTranslation } from "@/lib/i18n";
import { coversText } from "@/lib/interface-view/personal-cover";
import { setHidePersonal, setSimpleView } from "@/lib/interface-view/save";
import { useHidePersonal, useSimpleView } from "@/lib/interface-view/store";
import { SettingsRow } from "../settings/settings-ui";

const never = () => () => {};

export function InterfaceSettings() {
  const { text } = useTranslation();
  const simple = useSimpleView();
  const hidePersonal = useHidePersonal();
  // Known once mounted: the exported page is drawn without a browser.
  const covers = useSyncExternalStore(never, coversText, () => true);

  return (
    <>
      <SettingsRow
        label={text("View", "视图")}
        description={simple
          ? text(
            "Simple: steps are told in ordinary words. Branches, diffs, tool details, worktrees, terminals and technical controls are left out; they come back with the full view.",
            "简洁：用平常的话说明每一步。不显示分支、差异、工具细节、worktree、终端和技术性控件；切换到完整视图后重新显示。",
          )
          : text(
            "Full: everything is shown. The simple view is for work without code; it changes what the windows show, not what the Agent does.",
            "完整：全部显示。简洁视图适合与代码无关的工作；它只改变界面显示的内容，不改变 Agent 的工作方式。",
          )}
      >
        <ToggleGroup
          type="single"
          variant="segmented"
          value={simple ? "simple" : "full"}
          onValueChange={(value: string) => { if (value) void setSimpleView(value === "simple"); }}
          aria-label={text("View", "视图")}
        >
          <ToggleGroupItem value="simple">{text("Simple", "简洁")}</ToggleGroupItem>
          <ToggleGroupItem value="full">{text("Full", "完整")}</ToggleGroupItem>
        </ToggleGroup>
      </SettingsRow>
      <SettingsRow
        label={text("Hide personal information on screen", "在屏幕上隐藏个人信息")}
        htmlFor="hide-personal"
        description={(
          <>
            {text(
              "For sharing your screen: covers your name and picture, e-mail addresses, account labels and computer names in every open window. Text you copy stays complete. Web pages in browser tabs, pictures and other programs' windows are not covered.",
              "用于共享屏幕：在所有打开的窗口里遮住你的姓名和头像、邮箱地址、账号标签和电脑名称。复制的文字仍然完整。浏览器标签页里的网页、图片和其他程序的窗口不会被遮住。",
            )}
            {covers ? null : (
              <span className="mt-1 block text-accent-red">
                {text(
                  "This browser can cover only your name and picture, not text inside messages. Update it, or use the desktop App.",
                  "这个浏览器只能遮住你的姓名和头像，不能遮住消息里的文字。请更新浏览器，或使用桌面 App。",
                )}
              </span>
            )}
          </>
        )}
      >
        <Switch id="hide-personal" checked={hidePersonal} onCheckedChange={(on) => void setHidePersonal(on)} />
      </SettingsRow>
    </>
  );
}
