"use client";

/** Who can open a link, for how long, and its password: the same rows where a link is made and where it is changed. */
import { useId } from "react";

import { Checkbox } from "@/components/ui/checkbox";
import { Field, FieldContent, FieldDescription, FieldLabel, FieldTitle } from "@/components/ui/field";
import { SecretInput } from "@/components/ui/secret-input";
import { SimpleSelect } from "@/components/ui/select";
import { useTranslation } from "@/lib/i18n";
import { LASTING, lastingText, wayText, type Reach, type Way } from "@/lib/share/shared-links";

export interface Access {
  ways: Way[];
  /** One of LASTING's values, or "keep" for the end a link has. */
  lasting: string;
  password: string;
}

export const hoursOf = (lasting: string): number | null => LASTING.find((one) => one.value === lasting)?.hours ?? null;

export function ShareAccess({ value, reach, onChange, keep, hasPassword }: {
  value: Access;
  reach: Reach | undefined;
  onChange: (value: Access) => void;
  /** The end a changed link has already, offered as a choice of its own. */
  keep?: string;
  hasPassword?: boolean;
}) {
  const { text } = useTranslation();
  const id = useId();
  const about: Record<Way, string> = {
    lan: !reach || reach.lan
      ? text("Phones and computers on the same Wi-Fi or cable.", "同一 Wi-Fi 或有线网络中的手机和电脑。")
      : text("This computer is not on a local network now.", "这台电脑当前没有连接局域网。"),
    tailnet: !reach || reach.tailnet
      ? text("Your own devices with Tailscale, wherever they are.", "你自己装有 Tailscale 的设备，在哪里都可以。")
      : reach.tailnet_outdated
        ? text("Needs a newer version of OpenProgram's built-in Tailscale.", "需要更新 OpenProgram 内置的 Tailscale。")
        : text("Connect Tailscale on this computer, or turn on Anywhere in Settings › Devices.", "请在这台电脑上连接 Tailscale，或在“设置 › 设备”中开启“任何地方”。"),
  };
  const toggle = (way: Way, on: boolean) => onChange({
    ...value, ways: (["lan", "tailnet"] as const).filter((one) => (one === way ? on : value.ways.includes(one))),
  });
  return (
    <>
      <div role="group" aria-labelledby={`${id}-who`} className="grid gap-2.5">
        <FieldTitle id={`${id}-who`}>{text("Who can open it", "谁可以打开")}</FieldTitle>
        {(["lan", "tailnet"] as const).map((way) => (
          <Field key={way} orientation="horizontal">
            <Checkbox
              id={`${id}-${way}`}
              checked={value.ways.includes(way)}
              disabled={!!reach && !reach[way] && !value.ways.includes(way)}
              onCheckedChange={(on) => toggle(way, on === true)}
            />
            <FieldContent className="gap-0.5">
              <FieldLabel htmlFor={`${id}-${way}`}>{wayText(way, text)}</FieldLabel>
              <FieldDescription>{about[way]}</FieldDescription>
            </FieldContent>
          </Field>
        ))}
      </div>
      <Field orientation="horizontal">
        <FieldTitle className="flex-1">{text("How long", "有效期")}</FieldTitle>
        <SimpleSelect
          className="w-[180px]"
          value={value.lasting}
          onValueChange={(lasting) => onChange({ ...value, lasting })}
          aria-label={text("How long", "有效期")}
          options={[
            ...(keep ? [{ value: "keep", label: keep }] : []),
            ...LASTING.map((one) => ({ value: one.value, label: lastingText(one.hours, text) })),
          ]}
        />
      </Field>
      <Field>
        <FieldLabel htmlFor={`${id}-password`}>
          {hasPassword ? text("New password", "新密码") : text("Password (optional)", "密码（可选）")}
        </FieldLabel>
        <SecretInput
          id={`${id}-password`}
          ending={false}
          autoComplete="new-password"
          value={value.password}
          onChange={(event) => onChange({ ...value, password: event.target.value })}
          placeholder={hasPassword ? text("Leave empty to keep the present one", "留空则保留当前密码") : text("At least 4 characters", "至少 4 个字符")}
        />
      </Field>
    </>
  );
}
