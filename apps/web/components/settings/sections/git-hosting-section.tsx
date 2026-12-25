"use client";

/**
 * Settings → General → Git hosting: where pull and merge requests come from.
 * GitHub is asked through its own CLI; for GitLab the servers are listed with
 * the sign-in at each (/api/git-hosting, openprogram/operations/git_hosting.py).
 */
import { useEffect, useRef, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { confirmAction } from "@/components/ui/confirm-dialog";
import { showToast } from "@/lib/format-utils/toast";
import { describeProblem } from "@/lib/git/github-problems";
import { useTranslation } from "@/lib/i18n";
import { setCachedSettings, useSettingsData, useSettingsFailure } from "@/lib/prefs/settings-cache";
import { changeGitHosting, checkGitLab, GIT_HOSTING_URL, type GitHosting, type GitLabServerRow } from "@/lib/settings/git-hosting";
import { ReadFailed } from "../read-failed";
import { SettingsRow, SettingsSection } from "../settings-ui";
import { ServerForm, TokenForm } from "./gitlab-forms";

export function GitHostingSection() {
  const { text } = useTranslation();
  const view = useSettingsData<GitHosting>(GIT_HOSTING_URL);
  const failure = useSettingsFailure(GIT_HOSTING_URL);
  /** The server whose form is open, or "new" for the form of a server. */
  const [open, setOpen] = useState<string | null>(null);
  /** The open form asks for the server's certificate and not for a token. */
  const [wantsCertificate, setWantsCertificate] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [openedAt] = useState(Date.now);
  const place = useRef<HTMLSpanElement>(null);
  const loaded = Boolean(view);
  useEffect(() => {
    if (loaded && window.location.hash === "#git-hosting") place.current?.scrollIntoView({ block: "start" });
  }, [loaded]);
  if (!view) {
    return failure ? (
      <SettingsSection title={text("Git hosting", "Git 托管服务")}>
        <ReadFailed url={GIT_HOSTING_URL} reason={failure}>{text("The GitLab servers could not be read.", "无法读取 GitLab 服务器。")}</ReadFailed>
      </SettingsSection>
    ) : null;
  }

  const openForm = (address: string | null, certificate = false) => { setWantsCertificate(certificate); setOpen(address); };
  const show = (next: GitHosting) => { setCachedSettings<GitHosting>(GIT_HOSTING_URL, next); setOpen(null); };

  async function change(what: "remove" | "sign-out", row: GitLabServerRow) {
    if (what === "remove" && !await confirmAction({
      title: text(`Remove ${row.host}?`, `移除 ${row.host}？`),
      description: text("Its address, token and certificate are removed from this computer. Nothing changes on the server; you can add it again.",
        "会从这台电脑移除它的地址、令牌和证书。服务器上没有任何变化，之后可以重新添加。"),
      confirmLabel: text("Remove", "移除"),
    })) return;
    setBusy(row.address);
    const { view: next, refusal } = await changeGitHosting(what, { address: row.address });
    setBusy(null);
    if (next) show(next);
    else showToast(describeProblem(refusal, text).title, { tone: "error" });
  }

  async function check(row: GitLabServerRow) {
    setBusy(row.address);
    const { found, refusal } = await checkGitLab(row.address);
    setBusy(null);
    if (refusal) {
      const problem = describeProblem(refusal, text);
      showToast([problem.title, problem.hint].filter(Boolean).join(text(". ", "。")), { tone: "error" });
      if (problem.fix === "sign-in" || problem.fix === "certificate") openForm(row.address, problem.fix === "certificate");
    } else {
      showToast(found.user ? text(`${row.host} works: signed in as ${found.user}`, `${row.host} 可用：已登录为 ${found.user}`)
        : text(`${row.host} answers. Without a sign-in only public projects can be read.`, `${row.host} 有响应。不登录只能读取公开项目。`));
    }
  }

  const about = (row: GitLabServerRow): string => [
    row.account ? text(`Signed in as ${row.account.user} with a token`, `已用令牌登录为 ${row.account.user}`)
      : row.glab ? text("Signed in with the GitLab CLI", "已通过 GitLab CLI 登录") : text("Not signed in: public projects only", "未登录：仅限公开项目"),
    row.account?.expires_at ? text(`expires ${row.account.expires_at}`, `${row.account.expires_at} 到期`) : "",
    row.certificate ? text(`own certificate${row.certificate.subject ? `: ${row.certificate.subject}` : ""}`, `自有证书${row.certificate.subject ? `：${row.certificate.subject}` : ""}`) : "",
    row.certificate?.expires && row.certificate.expires * 1000 < openedAt ? text("certificate expired", "证书已过期") : "",
    row.ssh_hosts.length ? text(`also ${row.ssh_hosts.join(", ")}`, `也用作 ${row.ssh_hosts.join("、")}`) : "",
  ].filter(Boolean).join(" · ");

  return (
    <SettingsSection
      className="scroll-mt-6"
      title={<span id="git-hosting" ref={place}>{text("Git hosting", "Git 托管服务")}</span>}
      description={text(
        "Pull requests of GitHub and merge requests of GitLab appear in the Git menu of a folder. GitHub is asked through the GitHub CLI (gh), signed in on this computer.",
        "GitHub 的拉取请求和 GitLab 的合并请求显示在文件夹的 Git 菜单中。GitHub 通过这台电脑上已登录的 GitHub CLI（gh）访问。",
      )}
      action={(
        <Button type="button" variant="elevated" aria-expanded={open === "new"} onClick={() => openForm(open === "new" ? null : "new")}>
          {text("Add GitLab server…", "添加 GitLab 服务器…")}
        </Button>
      )}
    >
      {open === "new" ? (
        <SettingsRow stacked label={text("A GitLab server of your own", "你自己的 GitLab 服务器")}
          description={text("OpenProgram asks it whether it is GitLab before it is added.", "添加之前，OpenProgram 会确认它是 GitLab。")}>
          <ServerForm onDone={show} onCancel={() => openForm(null)} />
        </SettingsRow>
      ) : null}
      {view.servers.map((row) => (
        <SettingsRow
          key={row.address}
          stacked={open === row.address}
          label={<span className="flex min-w-0 flex-wrap items-center gap-2 [overflow-wrap:anywhere]">
            {row.address.replace("https://", "")}
            {row.account?.can_write === false ? <Badge variant="warning">{text("read only", "只读")}</Badge> : null}
          </span>}
          description={about(row)}
        >
          {open === row.address ? wantsCertificate
            ? <ServerForm address={row.address} askCertificate onDone={show} onCancel={() => openForm(null)} />
            : <TokenForm address={row.address} onDone={show} onCancel={() => openForm(null)} /> : (
            <span className="flex flex-wrap justify-end gap-1.5">
              <Button type="button" size="sm" variant="ghost" disabled={busy !== null} onClick={() => void check(row)}
                aria-label={text(`Check ${row.host}`, `检查 ${row.host}`)}>
                {busy === row.address ? text("Checking…", "正在检查…") : text("Check", "检查")}
              </Button>
              {row.account ? (
                <Button type="button" size="sm" variant="ghost" disabled={busy !== null} onClick={() => void change("sign-out", row)}
                  aria-label={text(`Sign out of ${row.host}`, `退出 ${row.host}`)}
                  data-tip={text("Removes the token from this computer. Revoke it on the server when nothing else uses it.", "从这台电脑移除令牌。如果没有其他程序使用它，请在服务器上将其撤销。")}>
                  {text("Sign out", "退出登录")}
                </Button>
              ) : null}
              <Button type="button" size="sm" variant="elevated" onClick={() => openForm(row.address)}
                aria-label={row.account ? text(`Replace the token of ${row.host}`, `更换 ${row.host} 的令牌`) : text(`Sign in to ${row.host}`, `登录 ${row.host}`)}>
                {row.account ? text("Replace token…", "更换令牌…") : text("Sign in…", "登录…")}
              </Button>
              {row.own ? (
                <Button type="button" size="sm" variant="ghost" disabled={busy !== null} onClick={() => void change("remove", row)}
                  aria-label={text(`Remove ${row.host}`, `移除 ${row.host}`)}>{text("Remove", "移除")}</Button>
              ) : null}
            </span>
          )}
        </SettingsRow>
      ))}
    </SettingsSection>
  );
}
