"use client";

/** What the simple view adds to a tool approval: what allowing it means, the
 *  Agent's own description of it, how long each answer holds, and the
 *  arguments as labelled values. Nothing of the request is left out. */
import { useTranslation } from "@/lib/i18n";
import { plainParameters, plainRequest } from "@/lib/interface-view/plain-request";

import approvalStyles from "../../approval/approval-mode.module.css";

export function PlainApproval({ tool, args, outsideSandbox, allowedScopes }: {
  tool?: string;
  args?: Record<string, unknown>;
  outsideSandbox: boolean;
  allowedScopes?: string[];
}) {
  const { text } = useTranslation();
  const meaning = plainRequest(tool, text);
  if (!meaning) return null;
  const said = typeof args?.description === "string" ? args.description.trim() : "";
  const scopes = allowedScopes ?? [];
  const holds = [
    text("“Allow once” is for this one request.", "“同意”只对这一次请求有效。"),
    scopes.includes("session")
      ? text("After “Allow this conversation” the same request is not asked about again here.", "选择“允许此对话”后，本对话里同样的请求不再询问。") : "",
    scopes.includes("always")
      ? text("“Always allow” is kept for this same request in this project; you can remove it in Settings > Permissions.", "“始终允许”会为本项目保留这条规则，同样的请求不再询问；可以在“设置 > 权限”里删除。") : "",
    scopes.includes("always_path")
      ? text("“Always allow this path” is kept for this path in this project; you can remove it in Settings > Permissions.", "“始终允许此路径”会为本项目保留这个路径的规则；可以在“设置 > 权限”里删除。") : "",
  ].filter(Boolean).join(text(" ", ""));
  return (
    <div className="flex flex-col gap-2 text-fs-sm text-text-secondary" data-plain-approval="">
      <p className="m-0">{meaning}</p>
      {outsideSandbox ? (
        <p className="m-0">{text(
          "Until now commands here could only write in the project folder. Allowing this lifts that limit for this command.",
          "到目前为止，这里的命令只能写入项目文件夹。允许后，这条命令不再受此限制。",
        )}</p>
      ) : null}
      {said ? <p className="m-0">{text(`The Agent describes it as: ${said}`, `Agent 对它的说明：${said}`)}</p> : null}
      <p className="m-0">{holds}</p>
    </div>
  );
}

/** The arguments as a list of labelled values, each shown whole. */
export function PlainParameters({ args }: { args: Record<string, unknown> }) {
  const { text } = useTranslation();
  return (
    <dl className="m-0 flex flex-col gap-2">
      {plainParameters(args, text).map(({ key, label, value }) => (
        <div key={key}>
          <dt className="mb-1 text-fs-sm text-text-muted">{label}</dt>
          <dd className="m-0"><pre className={approvalStyles.summary}>{value}</pre></dd>
        </div>
      ))}
    </dl>
  );
}
