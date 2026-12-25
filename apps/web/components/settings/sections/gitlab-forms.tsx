"use client";

/**
 * Signing in to a GitLab server and naming one. The same forms in Settings
 * (./git-hosting-section.tsx) and in the card with which the merge request
 * window says what is missing (components/chat/top-bar/pull-requests/problem-card.tsx).
 */
import { useId, useRef, useState } from "react";

import { Button } from "@/components/ui/button";
import { FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { SecretInput } from "@/components/ui/secret-input";
import { Textarea } from "@/components/ui/textarea";
import { openInBrowser } from "@/lib/desktop/open-in-browser";
import { describeProblem, type GitHubProblem, type Refusal } from "@/lib/git/github-problems";
import { tokenPage, type GitHost } from "@/lib/git/hosts";
import { useTranslation } from "@/lib/i18n";
import { changeGitHosting, type GitHosting } from "@/lib/settings/git-hosting";

type Done = (view: GitHosting) => void;
const MAX_CERTIFICATE = 256 * 1024;

/** The certificate of a file as text (PEM). Windows and browsers also export the binary form (DER). */
export function certificateText(data: Uint8Array): string {
  if (data[0] !== 0x30) return new TextDecoder().decode(data);
  let binary = "";
  for (const byte of data) binary += String.fromCharCode(byte);
  return `-----BEGIN CERTIFICATE-----\n${btoa(binary).replace(/.{64}(?=.)/g, "$&\n")}\n-----END CERTIFICATE-----\n`;
}

/** Why a form was not accepted: the title and, where there is one, what to do. */
function Refused({ refusal }: { refusal: Refusal }) {
  const { text } = useTranslation();
  const own: Record<string, string> = {
    address: text("Enter the web address of the server, such as https://gitlab.example.com. It must begin with https://, because the token is sent to it.",
      "请输入服务器的网页地址，例如 https://gitlab.example.com。令牌会发送到该地址，因此必须以 https:// 开头。"),
    certificate: text("This is not a certificate alone in PEM form. It begins with -----BEGIN CERTIFICATE-----.",
      "这不是单独的 PEM 格式证书。证书以 -----BEGIN CERTIFICATE----- 开头。"),
    token: text("Enter the token as the server shows it, without spaces.", "请按服务器显示的内容输入令牌，不含空格。"),
  };
  const problem = describeProblem(refusal, text);
  return <FieldError>{own[refusal.code ?? ""] ?? [problem.title, problem.hint].filter(Boolean).join(text(". ", "。"))}</FieldError>;
}

export function TokenForm({ address, onDone, onCancel }: {
  address: string;
  onDone: Done;
  /** Closes the form; absent where it is part of a card that stays. */
  onCancel?: () => void;
}) {
  const { text } = useTranslation();
  const id = useId();
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  async function submit() {
    if (busy || !token.trim()) return;
    setBusy(true);
    const { view, refusal: no } = await changeGitHosting("sign-in", { address, token });
    setBusy(false);
    setRefusal(no);
    if (!view) return;
    setToken("");
    onDone(view);
  }
  return (
    <form className="grid gap-[6px]" autoComplete="off" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
      <FieldLabel htmlFor={id}>{text(`Access token for ${address}`, `${address} 的访问令牌`)}</FieldLabel>
      <div className="flex flex-wrap items-center gap-[8px]">
        <div className="min-w-[200px] flex-1">
          <SecretInput id={id} value={token} disabled={busy} onChange={(event) => { setToken(event.target.value); setRefusal(null); }} placeholder="glpat-…" />
        </div>
        <Button type="submit" disabled={busy || !token.trim()}>{busy ? text("Signing in…", "正在登录…") : text("Sign in", "登录")}</Button>
        <Button type="button" variant="ghost" onClick={() => openInBrowser(tokenPage(address))}>{text("Create a token", "创建令牌")}</Button>
        {onCancel ? <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>{text("Cancel", "取消")}</Button> : null}
      </div>
      {refusal ? <Refused refusal={refusal} /> : null}
      <p className="text-fs-xs text-text-muted">
        {text("It needs the scope api. It is kept encrypted on this computer and sent to this server only.", "需要 api 范围。令牌加密保存在这台电脑上，只会发送给此服务器。")}
      </p>
    </form>
  );
}

/** A server of one's own, or the certificate of one that is known. */
export function ServerForm({ address: given = "", remoteHost, askCertificate = false, onDone, onCancel }: {
  address?: string;
  /** The host in the folder's remote, which can be another name of the server. */
  remoteHost?: string;
  askCertificate?: boolean;
  onDone: Done;
  onCancel?: () => void;
}) {
  const { text } = useTranslation();
  const id = useId();
  const file = useRef<HTMLInputElement>(null);
  const [address, setAddress] = useState(given);
  const [certificate, setCertificate] = useState("");
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const wantsCertificate = askCertificate || refusal?.code === "gl_untrusted" || refusal?.code === "certificate" || Boolean(certificate);
  async function submit(unchecked = false) {
    if (busy || !address.trim() || (askCertificate && !certificate.trim())) return;
    setBusy(true);
    const at = address.trim().replace(/^https?:\/\//i, "").split("/")[0].toLowerCase();
    // The remote names the server another way: with another host, or with a port the address has not.
    const other = remoteHost && remoteHost !== at ? remoteHost.split(":")[0] === at.split(":")[0] ? remoteHost : remoteHost.split(":")[0] : null;
    const { view, refusal: no } = await changeGitHosting("add", {
      address, ...(certificate.trim() ? { certificate } : {}), ...(unchecked ? { unchecked } : {}),
      ...(other ? { ssh_hosts: [other] } : {}),
    });
    setBusy(false);
    setRefusal(no);
    if (view) onDone(view);
  }
  async function pick(files: FileList | null) {
    const chosen = files?.[0];
    if (!chosen) return;
    if (chosen.size > MAX_CERTIFICATE) { setRefusal({ error: "", code: "certificate" }); return; }
    setRefusal(null);
    setCertificate(certificateText(new Uint8Array(await chosen.arrayBuffer())));
  }
  return (
    <form className="grid gap-[6px]" onSubmit={(event) => { event.preventDefault(); void submit(); }}>
      {askCertificate && given ? null : (
        <>
          <FieldLabel htmlFor={`${id}-address`}>{text("Web address of the GitLab server", "GitLab 服务器的网页地址")}</FieldLabel>
          <Input id={`${id}-address`} type="text" inputMode="url" value={address} disabled={busy} spellCheck={false} autoCapitalize="off"
            placeholder="https://gitlab.example.com" onChange={(event) => { setAddress(event.target.value); setRefusal(null); }} />
        </>
      )}
      {wantsCertificate ? (
        <>
          <FieldLabel htmlFor={`${id}-certificate`}>{text("Certificate it is signed with (PEM)", "签发它的证书（PEM）")}</FieldLabel>
          <Textarea id={`${id}-certificate`} className="max-h-40 font-mono" value={certificate} disabled={busy} spellCheck={false}
            placeholder="-----BEGIN CERTIFICATE-----" onChange={(event) => setCertificate(event.target.value)} />
          <input ref={file} type="file" hidden accept=".pem,.crt,.cer,.der"
            onChange={(event) => { void pick(event.target.files); event.target.value = ""; }} />
          <Button type="button" size="sm" variant="ghost" className="justify-self-start" disabled={busy} onClick={() => file.current?.click()}>
            {text("Choose a file…", "选择文件…")}
          </Button>
        </>
      ) : null}
      {refusal ? <Refused refusal={refusal} /> : null}
      <div className="flex flex-wrap gap-[8px]">
        <Button type="submit" disabled={busy || !address.trim() || (askCertificate && !certificate.trim())}>
          {busy ? text("Asking the server…", "正在询问服务器…") : askCertificate ? text("Trust this certificate", "信任此证书") : text("Add GitLab server", "添加 GitLab 服务器")}
        </Button>
        {refusal?.code === "gl_offline" ? (
          <Button type="button" variant="ghost" disabled={busy} onClick={() => void submit(true)}>{text("Add it anyway", "仍然添加")}</Button>
        ) : null}
        {onCancel ? <Button type="button" variant="ghost" disabled={busy} onClick={onCancel}>{text("Cancel", "取消")}</Button> : null}
      </div>
    </form>
  );
}

/** The form that removes what a refusal names. */
export function GitLabFix({ fix, host, onDone }: { fix: NonNullable<GitHubProblem["fix"]>; host: GitHost; onDone: () => void }) {
  const address = host.address ?? (host.host ? `https://${host.host}` : "");
  if (fix === "sign-in") return <TokenForm address={address} onDone={onDone} />;
  return <ServerForm address={address} remoteHost={host.host} askCertificate={fix === "certificate"} onDone={onDone} />;
}
