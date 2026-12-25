"use client";

/**
 * What the list of my devices has to say, above it: that this computer was
 * removed, or one question at a time, then the news, then the computers on which
 * the person has yet to say yes too, then those that have yet to confirm a
 * removal. Nothing here is a dialog and nothing is ticked or
 * chosen for the person but what the Worker says is plain. A paired browser
 * reads it and decides nothing.
 */
import { useState, type ReactNode } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { useTranslation } from "@/lib/i18n";
import {
  deviceName, nameList, newsText, useMyDevices, type MyDevicesEdit, type MyDevicesQuestion,
} from "@/lib/my-devices/store";
import { cn } from "@/lib/utils";
import { formatRelativeTime } from "@/lib/format-utils/format";

/** True when it was done. */
type Edit = (edit: MyDevicesEdit) => Promise<boolean>;

const TONES = {
  plain: "border-border",
  question: "border-accent-blue/30 bg-accent-blue/10",
  warning: "border-accent-yellow/30 bg-accent-yellow/10",
};

/** The notice of the Permissions page: the sentence, then its answers. */
function Notice({ tone, children, actions }: { tone: keyof typeof TONES; children: ReactNode; actions?: ReactNode }) {
  return (
    <div
      role="status"
      className={cn("flex flex-wrap items-center justify-between gap-3 rounded-lg border px-4 py-3 text-fs-sm", TONES[tone])}
    >
      <div className="flex min-w-60 flex-1 flex-col gap-2 text-text-primary">{children}</div>
      {actions ? <div className="flex flex-wrap items-center gap-2">{actions}</div> : null}
    </div>
  );
}

function Answer({ label, onClick, disabled }: { label: string; onClick: () => void; disabled?: boolean }) {
  return <Button size="sm" variant="elevated" className="h-auto min-h-(--ui-button-h-sm) whitespace-normal" disabled={disabled} onClick={onClick}>{label}</Button>;
}

interface Asked {
  question: MyDevicesQuestion;
  edit: Edit;
  can: boolean;
}

/** "Are these yours?", for the devices paired before there was a list, or paired just now without a word. */
function Mine({ question, edit, can }: Asked) {
  const { text, locale } = useTranslation();
  const asked = question.devices ?? [];
  const [ticked, setTicked] = useState(() => asked.filter((device) => device.ticked).map((device) => device.key));
  const answer = (keys: string[]) => void edit({ do: "yes", of: question.of, keys });
  if (asked.length === 1) {
    const [device] = asked;
    return (
      <Notice
        tone="question"
        actions={can ? (
          <>
            <Answer label={text("No, only this computer", "不是，只连接这台电脑")} onClick={() => answer([])} />
            <Answer label={text("Yes, it is mine", "是我的")} onClick={() => answer([device.key])} />
          </>
        ) : null}
      >
        <span>{text(
          `Is ${device.name} yours? Then it can open all your devices, and they can open it.`,
          `${device.name} 是你的吗？是的话，它可以打开你的所有设备，它们也可以打开它。`,
        )}</span>
      </Notice>
    );
  }
  return (
    <Notice tone="question" actions={can ? <Answer label={text("Done", "完成")} onClick={() => answer(ticked)} /> : null}>
      <span>{text(
        "Are these yours? The ones you tick can open each other from now on.",
        "这些是你的吗？勾选的设备之后可以互相打开。",
      )}</span>
      {asked.map((device) => (
        <label key={device.key} className="flex min-w-0 items-center gap-2">
          <Checkbox
            checked={ticked.includes(device.key)}
            disabled={!can}
            onCheckedChange={(on) => setTicked(on === true ? [...ticked, device.key] : ticked.filter((key) => key !== device.key))}
          />
          <span className="truncate">{device.name}</span>
          <span className="truncate text-text-muted">
            {device.kind === "phone" ? text("Phone", "手机") : text("Computer", "电脑")}
            {device.last_used_at ? text(
              ` · used ${formatRelativeTime(device.last_used_at, "en")}`,
              ` · ${formatRelativeTime(device.last_used_at, locale === "zh" ? "zh" : "en")}使用过`,
            ) : null}
          </span>
        </label>
      ))}
    </Notice>
  );
}

function Question(asked: Asked) {
  const { question, edit, can } = asked;
  const { text } = useTranslation();
  const devices = useMyDevices((s) => s.devices);
  const { of } = question;
  if (question.t === "mine") return <Mine key={question.devices?.map((device) => `${device.key} ${device.ticked}`).join()} {...asked} />;
  let sentence: string;
  let answers: [string, MyDevicesEdit][];
  if (question.t === "connect") {
    const other = deviceName(devices, question.id, text);
    sentence = text(
      `This computer and ${other} each have other devices. Should all of them belong together?`,
      `这台电脑和 ${other} 各自还有别的设备。要全部连在一起吗？`,
    );
    const all = nameList(question.names ?? [], text);
    answers = [
      [text("Only these two", "只连接这两台"), { do: "only", of }],
      [text(`Connect all: ${all}`, `全部连接：${all}`), { do: "connect_all", of }],
    ];
  } else if (question.t === "moved") {
    sentence = text(
      `Is this still ${question.name}, after a repair or a move? Or a second computer? Either way, pair it once more.`,
      `这还是 ${question.name} 吗（维修或迁移之后）？还是另一台电脑？无论哪种，都需要重新配对一次。`,
    );
    answers = [
      [text("A second computer", "另一台电脑"), { do: "no", of }],
      [text(`Still ${question.name}`, `还是 ${question.name}`), { do: "yes", of }],
    ];
  } else if (question.t === "again") {
    sentence = text(`${question.name} was here before. Replace the old entry?`, `${question.name} 之前就在这里。替换旧的条目吗？`);
    answers = [
      [text("Keep both", "都保留"), { do: "no", of }],
      [text("Replace", "替换"), { do: "yes", of }],
    ];
  } else {
    const [name, on, by] = [question.id, question.on, question.by].map((key) => deviceName(devices, key, text));
    const removed = devices.some((device) => device.key === question.by && !device.in) ? by : on;
    const where = removed === on ? "" : on;
    sentence = question.t === "add"
      ? text(
        `${removed}, which you removed, had added ${name}${where ? ` on ${where}` : ""}. Is ${name} yours?`,
        `你移除的 ${removed} 之前${where ? `在 ${where} 上` : ""}添加了 ${name}。${name} 是你的吗？`,
      )
      : text(
        `${removed}, which you removed, had removed ${name}${where ? ` on ${where}` : ""}. Is ${name} yours?`,
        `你移除的 ${removed} 之前${where ? `在 ${where} 上` : ""}移除了 ${name}。${name} 是你的吗？`,
      );
    answers = [
      [text("Not mine", "不是我的"), { do: "no", of }],
      [text("Yes, it is mine", "是我的"), { do: "yes", of }],
    ];
  }
  return (
    <Notice tone="question" actions={can ? answers.map(([label, reply]) => <Answer key={label} label={label} onClick={() => void edit(reply)} />) : null}>
      <span>{sentence}</span>
      {question.t === "again" ? (
        <span className="text-text-muted">{text(
          "Its projects go on with the new connection. If these are two user accounts on one computer, keep both.",
          "它的项目会继续使用新的连接。如果是同一台电脑上的两个用户账户，请两个都保留。",
        )}</span>
      ) : null}
    </Notice>
  );
}

export function MyDevicesNotices({ edit, can }: { edit: Edit; can: boolean }) {
  const { text } = useTranslation();
  const { devices, questions, news, removed_by: removedBy } = useMyDevices();
  const [question] = questions;
  const waiting = devices.filter((device) => !device.in && device.unaware?.length);
  const unsaid = devices.filter((device) => device.waits);
  if (!removedBy && !question && !news.length && !unsaid.length && !waiting.length) return null;
  return (
    <div className="flex flex-col gap-3">
      {removedBy ? (
        <Notice
          tone="warning"
          actions={can ? (
            <>
              <Answer
                label={text("That was not me: start again from this computer", "不是我做的：从这台电脑重新开始")}
                onClick={() => void edit({ do: "start_again" })}
              />
              <Answer label={text("OK", "好")} onClick={() => void edit({ do: "leave" })} />
            </>
          ) : null}
        >
          <span>{text(
            `${deviceName(devices, removedBy, text)} removed this computer from your devices. The chats and files here stay.`,
            `${deviceName(devices, removedBy, text)} 把这台电脑从你的设备中移除了。这里的对话和文件都还在。`,
          )}</span>
        </Notice>
      ) : question ? <Question question={question} edit={edit} can={can} /> : null}
      {news.map((item) => (
        <Notice
          key={item.of}
          tone="plain"
          actions={can ? item.t === "joined" ? (
            <>
              <Answer label={text("Not right? Undo", "不对？撤销")} onClick={() => void edit({ do: "leave" })} />
              <Answer label={text("OK", "好")} onClick={() => void edit({ do: "yes", of: item.of })} />
            </>
          ) : item.t === "kept_out" ? (
            <>
              <Answer label={text("It is mine", "是我的")} onClick={() => void edit({ do: "yes", of: item.of })} />
              <Answer label={text("OK", "好")} onClick={() => void edit({ do: "no", of: item.of })} />
            </>
          ) : (
            <>
              <Answer label={text("Not yours? Remove", "不是你的？移除")} onClick={() => void edit({ do: "no", of: item.of })} />
              <Answer label={text("OK", "好")} onClick={() => void edit({ do: "yes", of: item.of })} />
            </>
          ) : null}
        >
          <span>{newsText(item, devices, text)}</span>
        </Notice>
      ))}
      {unsaid.map((device) => (
        <Notice key={device.key} tone="plain">
          <span>{text(
            `Now say yes on ${device.name} too, then they belong together.`,
            `再到 ${device.name} 上确认一次，它们就会连在一起。`,
          )}</span>
        </Notice>
      ))}
      {waiting.map((device) => {
        const names = nameList(device.unaware ?? [], text);
        const several = (device.unaware?.length ?? 0) > 1;
        return (
          <Notice
            key={device.key}
            tone="plain"
            actions={can ? <Answer label={text("OK", "好")} onClick={() => void edit({ do: "yes", of: device.key })} /> : null}
          >
            <span>{text(
              `${device.name} is removed. ${names} ${several ? "have" : "has"} not confirmed it yet.`,
              `${device.name} 已移除。${names} 还没有确认。`,
            )}</span>
          </Notice>
        );
      })}
      {can ? null : (
        <p className="text-fs-sm text-text-muted">
          {text("To answer, use OpenProgram at a computer or the iPhone app.", "要处理这些，请在电脑上或 iPhone 应用里操作。")}
        </p>
      )}
    </div>
  );
}

