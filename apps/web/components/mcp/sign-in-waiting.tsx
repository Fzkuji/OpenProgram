/**
 * While a server waits for the user's sign-in: the link to the sign-in page,
 * and a way to finish from a browser on another computer or a phone. The
 * page returns to an address of the computer OpenProgram runs on, which
 * another device cannot open; that address, pasted here, carries the answer.
 */
"use client";

import { useId, useState } from "react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";
import { isLoopbackHost } from "@/lib/net/loopback-host";
import { reasonText } from "./mcp-words";

const LINK = "text-accent-blue hover:underline";

/** Whether this page is open on another device than the one OpenProgram runs on. */
const isElsewhere = () => typeof window !== "undefined" && !isLoopbackHost(window.location.hostname);

export function SignInWaiting({ name, url }: { name: string; url: string }) {
  const { text } = useTranslation();
  const [asking, setAsking] = useState(false);
  const [address, setAddress] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const field = useId();

  async function finish() {
    setSending(true);
    setProblem(null);
    try {
      await jsonFetch(`/api/mcp/servers/${encodeURIComponent(name)}/auth/callback`, {
        method: "POST", body: JSON.stringify({ address: address.trim() }),
      });
      setAsking(false);
      setAddress("");
    } catch (e) {
      setProblem(reasonText(text, e instanceof Error ? e.message : String(e)));
    } finally {
      setSending(false);
    }
  }

  return (
    <span className="flex min-w-0 flex-col items-start gap-1">
      <a href={url} target="_blank" rel="noreferrer" className={LINK}
        onClick={() => { if (isElsewhere()) setAsking(true); }}>
        {text("Open the sign-in page", "打开登录页面")}
      </a>
      <Button type="button" variant="link" size="xs" className="h-auto whitespace-normal p-0 text-left" onClick={() => setAsking(true)}>
        {text("Signing in on another device?", "在其他设备上登录？")}
      </Button>
      <Dialog open={asking} onOpenChange={(open) => { setAsking(open); setProblem(null); }}>
        <DialogContent className="sm:max-w-[460px]">
          <form className="flex min-w-0 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); if (address.trim()) void finish(); }}>
            <DialogHeader>
              <DialogTitle>{text("Sign in on another device", "在其他设备上登录")}</DialogTitle>
              <DialogDescription>
                {text(
                  "The sign-in ends at an address of the computer OpenProgram runs on. On another device the browser says that this page cannot be opened.",
                  "登录结束时，浏览器会转到运行 OpenProgram 的电脑上的地址。在其他设备上，浏览器会提示无法打开这个页面。",
                )}
              </DialogDescription>
            </DialogHeader>
            <ol className="flex list-decimal flex-col gap-1.5 pl-5 text-fs-sm">
              <li><a href={url} target="_blank" rel="noreferrer" className={LINK}>{text("Open the sign-in page", "打开登录页面")}</a>{text(" and sign in.", "并完成登录。")}</li>
              <li>{text("Copy the whole address of the page that cannot be opened. It starts with ", "复制那个无法打开的页面的完整地址，开头是 ")}<code>{returnAddress(url)}</code>{text(".", "。")}</li>
              <li>{text("Paste it here.", "粘贴到这里。")}</li>
            </ol>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={field}>{text("Address", "地址")}</Label>
              <Input id={field} value={address} onChange={(event) => setAddress(event.target.value)}
                className="font-mono" autoComplete="off" autoCapitalize="none" spellCheck={false} inputMode="url" />
              {problem && <div role="alert" className="text-fs-xs text-accent-red [overflow-wrap:anywhere]">{problem}</div>}
            </div>
            <DialogFooter>
              <Button type="button" variant="elevated" onClick={() => setAsking(false)}>{text("Close", "关闭")}</Button>
              <Button type="submit" disabled={sending || !address.trim()}>{text("Finish sign-in", "完成登录")}</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </span>
  );
}

/** The redirect address the sign-in page was given. */
export function returnAddress(url: string): string {
  try {
    return new URL(url).searchParams.get("redirect_uri") || "http://127.0.0.1";
  } catch {
    return "http://127.0.0.1";
  }
}
