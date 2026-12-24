/**
 * /share: a link to a copy of this conversation, and the links there are
 * (openprogram/interfaces/server/routes/files/shares.py). Every choice shows
 * its value and changes in place; the link is made only by the last row. A page
 * is shared with `openprogram share page FILE`.
 */
import React, { useEffect, useState } from 'react';
import { LineInput } from '../../../components/LineInput.js';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { copyToClipboard } from '../../../utils/clipboard.js';
import { errorText, plainText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';
import { language, tr } from '../../../i18n.js';

type Way = 'lan' | 'tailnet';
export interface SharedLink {
  id: string; kind: 'conversation' | 'page'; title: string; ways: Way[]; links: { way: Way; url: string }[];
  expires_at: number | null; password: boolean; views: number; files: number; secrets_removed: number; left_out: number;
}
interface Reach { lan: boolean; tailnet: boolean; tailnet_outdated: boolean; problem: string; warning: string; firewall_command?: string }
interface Listing { shares: SharedLink[]; reach: Reach }
interface One { share: SharedLink; reach: Reach }

const TIMES = (): [number | null, string][] => [[1, tr('1 hour', '1 小时')], [24, tr('1 day', '1 天')], [168, tr('7 days', '7 天')], [720, tr('30 days', '30 天')], [null, tr('until I end it', '直到我手动结束')]];
const WHO = (): [Way[], string][] => [[['lan'], tr('this local network', '此局域网')], [['tailnet'], tr('my tailnet', '我的 tailnet')], [['lan', 'tailnet'], tr('this local network and my tailnet', '此局域网和我的 tailnet')]];
/** The copy of a long conversation with many files takes a while. */
const LONG_MS = 5 * 60_000;
const ONLY_WHILE_ON = () => tr('The link opens only while this computer is on and OpenProgram runs. Nothing is put on the internet.', '只有本机开机且 OpenProgram 运行时才能打开链接。不会上传到互联网。');

/** The interface's language, for the words around the messages. */
const ownLanguage = (): string => language();

const pad = (n: number) => String(n).padStart(2, '0');
export function untilText(share: Pick<SharedLink, 'expires_at'>): string {
  if (share.expires_at === null) return tr('until you end it', '直到你手动结束');
  const at = new Date(share.expires_at * 1000);
  return tr(`until ${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${pad(at.getHours())}:${pad(at.getMinutes())}`, `至 ${at.getFullYear()}-${pad(at.getMonth() + 1)}-${pad(at.getDate())} ${pad(at.getHours())}:${pad(at.getMinutes())}`);
}

/** The addresses of a link and what its owner should know, as lines of the terminal. */
export function madeText({ share, reach }: One): string {
  const lines = share.links.map(({ way, url }) => {
    const who = way === 'lan' ? tr('this local network', '此局域网') : tr('your tailnet', '你的 tailnet');
    if (url) return `${url}  (${who})`;
    return tr(`No address for ${who} now${reach.problem ? tr(': another program has the port', '：端口被其他程序占用') : ''}.`, `目前没有${who}的地址${reach.problem ? tr(': another program has the port', '：端口被其他程序占用') : ''}。`);
  });
  lines.push(tr(`It works ${untilText(share)}${share.password ? tr(', with the password', '，需要密码') : ''}. ${ONLY_WHILE_ON()}`, `有效期${untilText(share)}${share.password ? tr(', with the password', '，需要密码') : ''}。${ONLY_WHILE_ON()}`));
  if (share.secrets_removed) lines.push(tr(`${share.secrets_removed} values that look like secrets were removed from the copy.`, `已从副本中移除 ${share.secrets_removed} 个疑似机密的值。`));
  if (share.left_out) lines.push(tr(`${share.left_out} files were left out: too large, hidden or named like a secret.`, `未包含 ${share.left_out} 个文件：过大、隐藏或文件名类似机密。`));
  if (reach.warning) {
    const said = plainText(reach.warning, 1000);
    lines.push(tr(said, reach.firewall_command ? `Windows 防火墙阻止了其他设备打开链接。要允许访问，请以管理员身份在 PowerShell 中运行：${plainText(reach.firewall_command, 1000)}` : said));
  }
  return lines.join('\n');
}

const firstUrl = (share: SharedLink): string => share.links.find((link) => link.url)?.url ?? '';

function Links({ data, say, close, reload, makeNew, change }: {
  data: Listing; say: PanelProps['say']; close: () => void; reload: () => void; makeNew?: () => void; change: (share: SharedLink) => void;
}) {
  const [chosen, setChosen] = useState<string | null>(null);
  const share = data.shares.find((one) => one.id === chosen);
  const act = (method: string, path: string, done: (reply: One) => string) => {
    setChosen(null);
    workerJson<One>(`/api/shares${path}`, { method, timeoutMs: LONG_MS })
      .then((reply) => say(done(reply)), (error) => say(tr(`Not done: ${errorText(error)}`, `未完成：${errorText(error)}`))).finally(reload);
  };
  if (share) {
    const url = firstUrl(share);
    return (
      <Picker
        key={share.id}
        title={`${plainText(share.title) || tr('Untitled', '无标题')} · ${untilText(share)}`}
        items={[
          ...(url ? [{ label: tr('Copy the address', '复制地址'), description: url, value: 'copy' as const }] : []),
          { label: tr('Show it', '显示地址'), description: tr('the addresses, in the terminal', '在终端中显示地址'), value: 'show' as const },
          { label: tr('Update the copy', '更新副本'), description: tr('visitors see it as it is now', '访问者会看到会话当前的内容'), value: 'update' as const },
          { label: tr('Change access', '更改访问方式'), description: tr('who can open it, how long, the password', '谁可以打开、有效期、密码'), value: 'change' as const },
          { label: tr('End the link', '结束链接'), description: tr('its address stops working and the copy is deleted', '其地址失效，副本会被删除'), value: 'end' as const },
          { label: tr('Back', '返回'), value: 'back' as const },
        ]}
        onSelect={({ value }) => {
          if (value === 'back') setChosen(null);
          else if (value === 'copy') void copyToClipboard(url).then((ok) => say(ok ? tr('Copied the address.', '已复制地址。') : url));
          else if (value === 'change') change(share);
          else if (value === 'show') say(madeText({ share, reach: data.reach }));
          else if (value === 'update') act('POST', `/${share.id}/update`, () => tr('The copy was updated.', '副本已更新。'));
          else act('DELETE', `/${share.id}`, () => tr('The link has ended.', '链接已结束。'));
        }}
        onCancel={() => setChosen(null)}
      />
    );
  }
  const items: PickerItem<string>[] = [
    ...(makeNew ? [{ label: tr('Share this conversation', '分享此会话'), description: tr('a link to a copy of it', '生成副本的链接'), value: 'new' }] : []),
    ...data.shares.map((one) => ({
      label: plainText(one.title) || tr('Untitled', '无标题'),
      description: `${firstUrl(one) ? '' : tr('not reachable now · ', '目前无法访问 · ')}${tr(`opened ${one.views} times`, `打开 ${one.views} 次`)} · ${untilText(one)}`,
      value: one.id, section: tr('Links', '链接'),
    })),
    ...(data.shares.length > 1 ? [{ label: tr('End all links', '结束所有链接'), value: 'end-all', section: tr('Links', '链接') }] : []),
  ];
  if (!items.length) return <PanelNote title={tr("Shared links", '分享链接')} lines={[tr('There are none. Send a message first, then /share makes a link to the conversation.', '没有分享链接。请先发送一条消息，然后用 /share 生成会话链接。')]} onClose={close} />;
  return (
    <Picker
      key="links"
      title={tr("Shared links · they open only while this computer is on", '分享链接 · 只有本机开机时才能打开')}
      items={items}
      labelShare={0.45}
      onSelect={({ value }) => {
        if (value === 'new') makeNew?.();
        else if (value === 'end-all') act('DELETE', '', () => tr('All links have ended.', '所有链接已结束。'));
        else setChosen(value);
      }}
      onCancel={close}
    />
  );
}

function PasswordInput({ say, onSubmit, onCancel }: { say: PanelProps['say']; onSubmit: (value: string) => void; onCancel: () => void }) {
  return (
    <LineInput
      label={tr("Password for the link", '链接的密码')} hint={tr("At least 4 characters. Empty means none.", '至少 4 个字符。留空表示不设密码。')} mask
      onSubmit={(value) => {
        if (value && value.length < 4) say(tr('The password needs at least 4 characters.', '密码至少需要 4 个字符。'));
        else onSubmit(value);
      }}
      onCancel={onCancel}
    />
  );
}

/** Who can open a link there is, for how long from now, and its password. Its address stays. */
function ChangeAccess({ share, reach, say, close }: { share: SharedLink; reach: Reach; say: PanelProps['say']; close: () => void }) {
  // The networks it is for now stay a choice, also while this computer is not on them.
  const ways = WHO().filter(([wanted]) => wanted.every((way) => reach[way] || share.ways.includes(way)));
  const [who, setWho] = useState(Math.max(0, ways.findIndex(([wanted]) => wanted.join() === share.ways.join())));
  const [time, setTime] = useState(-1);
  const [password, setPassword] = useState<string | null>(null);
  const [asks, setAsks] = useState(false);
  const [working, setWorking] = useState(false);
  if (asks) return <PasswordInput say={say} onSubmit={(value) => { setPassword(value); setAsks(false); }} onCancel={() => setAsks(false)} />;
  const title = tr('Change access', '更改访问方式');
  if (working) return <PanelNote title={title} lines={[tr('Saving…', '正在保存…')]} onClose={close} />;
  const [chosenWays, chosenWho] = ways[who] ?? WHO()[0]!;
  const protection = password === null ? (share.password ? tr('unchanged', '不变') : tr('none', '无')) : password ? tr('a new one', '新密码') : tr('none', '无');
  const save = () => {
    setWorking(true);
    workerJson<One>(`/api/shares/${share.id}`, {
      method: 'PATCH', body: { ways: chosenWays, ...(time < 0 ? {} : { hours: TIMES()[time]![0] }), ...(password === null ? {} : { password }) },
    }).then((changed) => { say(madeText(changed)); close(); }, (failure) => { say(tr(`Not done: ${errorText(failure)}`, `未完成：${errorText(failure)}`)); setWorking(false); });
  };
  return (
    <Picker
      key="changing"
      title={tr(`${title} · the address stays the same`, `${title} · 地址保持不变`)}
      items={[
        { label: tr('Who can open it', '谁可以打开'), description: chosenWho, value: 'who' },
        { label: tr('How long', '有效期'), description: time < 0 ? untilText(share) : TIMES()[time]![1], value: 'time' },
        { label: tr('Password', '密码'), description: protection, value: 'password' },
        { label: tr('Save', '保存'), description: tr('after a new password everyone is asked again', '设置新密码后，所有人都需要重新输入'), value: 'save' },
      ]}
      labelShare={0.3}
      onSelect={({ value }) => {
        if (value === 'save') save();
        else if (value === 'who') setWho((at) => (at + 1) % ways.length);
        else if (value === 'time') setTime((at) => (at + 2) % (TIMES().length + 1) - 1);
        else setAsks(true);
      }}
      onCancel={close}
    />
  );
}

export function SharePanel({ sessionId, say, close }: PanelProps) {
  const { data, error, loading, reload } = useLoaded((signal) => workerJson<Listing>('/api/shares', { signal }));
  const [making, setMaking] = useState(false);
  const [changing, setChanging] = useState<SharedLink | null>(null);
  const [asksPassword, setAsksPassword] = useState(false);
  const [working, setWorking] = useState(false);
  const [parts, setParts] = useState({ files: false, tools: false, thinking: false });
  const [time, setTime] = useState(1);
  const [who, setWho] = useState(0);
  const [password, setPassword] = useState('');
  const only = data?.reach.lan ? null : data?.reach.tailnet ? 1 : null;
  useEffect(() => { if (only !== null) setWho(only); }, [only]);

  if (!data) {
    return error && !loading
      ? <PanelNote title={tr("Shared links", '分享链接')} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} onRetry={reload} />
      : <PanelNote title={tr("Shared links", '分享链接')} lines={[tr('Loading…', '正在加载…')]} onClose={close} />;
  }
  if (working) return <PanelNote title={tr("Share this conversation", '分享此会话')} lines={[tr('Making the copy. It goes on when you close this.', '正在生成副本。关闭此面板后仍会继续。')]} onClose={close} />;
  if (asksPassword) return <PasswordInput say={say} onSubmit={(value) => { setPassword(value); setAsksPassword(false); }} onCancel={() => setAsksPassword(false)} />;
  if (changing) {
    return <ChangeAccess share={changing} reach={data.reach} say={say} close={() => { setChanging(null); reload(); }} />;
  }
  if (!making) return <Links data={data} say={say} close={close} reload={reload} makeNew={sessionId ? () => setMaking(true) : undefined} change={setChanging} />;

  const { reach } = data;
  if (!reach.lan && !reach.tailnet) {
    return (
      <PanelNote
        title={tr("Share this conversation", '分享此会话')} tone="error" onClose={() => setMaking(false)} onRetry={reload}
        lines={[tr('This computer is on no network a link could be opened from. Connect it to one, or turn on Anywhere in the App under Settings › Devices for your own tailnet.', '本机没有可供打开链接的网络。请连接网络，或在 App 的“设置 › 设备”中为你自己的 tailnet 打开 Anywhere。')]}
      />
    );
  }
  const ways = WHO().filter(([wanted]) => wanted.every((way) => reach[way]));
  const [chosenWays, chosenWho] = ways[Math.min(who, ways.length - 1)] ?? WHO()[0]!;
  const [hours, howLong] = TIMES()[time]!;
  const yes = (on: boolean) => (on ? tr('yes', '是') : tr('no', '否'));
  const make = () => {
    setWorking(true);
    workerJson<One>('/api/shares', {
      method: 'POST', timeoutMs: LONG_MS, body: { kind: 'conversation', session_id: sessionId, ...parts, language: ownLanguage(), ways: chosenWays, hours, password },
    }).then((made) => { say(madeText(made)); close(); }, (failure) => { say(tr(`No link was made: ${errorText(failure)}`, `未生成链接：${errorText(failure)}`)); setWorking(false); });
  };
  const items: PickerItem<string>[] = [
    { label: tr('Files', '文件'), description: tr(`${yes(parts.files)} · those the messages name`, `${yes(parts.files)} · 消息中提到的文件`), value: 'files' },
    { label: tr('Tool calls', '工具调用'), description: tr(`${yes(parts.tools)} · with their output`, `${yes(parts.tools)} · 包含输出`), value: 'tools' },
    { label: tr('Thinking', '思考过程'), description: yes(parts.thinking), value: 'thinking' },
    { label: tr('Who can open it', '谁可以打开'), description: chosenWho, value: 'who' },
    { label: tr('How long', '有效期'), description: howLong, value: 'time' },
    { label: tr('Password', '密码'), description: password ? tr('set', '已设置') : tr('none', '无'), value: 'password' },
    { label: tr('Make the link', '生成链接'), description: tr('your messages and the replies as they are now', '你的消息和回复目前的内容'), value: 'make' },
  ];
  return (
    <Picker
      key="making"
      title={tr("Share this conversation · enter changes a choice", '分享此会话 · enter 更改选项')}
      items={items}
      labelShare={0.3}
      onSelect={({ value }) => {
        if (value === 'make') make();
        else if (value === 'who') setWho((at) => (Math.min(at, ways.length - 1) + 1) % ways.length);
        else if (value === 'time') setTime((at) => (at + 1) % TIMES().length);
        else if (value === 'password') setAsksPassword(true);
        else setParts((held) => ({ ...held, [value]: !held[value as keyof typeof held] }));
      }}
      onCancel={() => setMaking(false)}
    />
  );
}
