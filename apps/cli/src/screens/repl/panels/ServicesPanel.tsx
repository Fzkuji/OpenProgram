/** /mcp connect: the services the MCP page connects with one button (openprogram/extensions/mcp/connectors.py). */
import React, { useState } from 'react';
import {
  connectService, freeName, mcpState, needsClient, needsToken, readServers, readServices, serverPath, serviceServer,
  type Given, type McpServer, type McpService,
} from '../../../commands/mcpConnect.js';
import { LineInput } from '../../../components/LineInput.js';
import { Picker } from '../../../components/Picker.js';
import { openInBrowser } from '../../../utils/backend.js';
import { errorText, useLoaded, workerJson } from '../../../utils/workerApi.js';
import { PanelNote, type PanelProps } from './panel.js';
import { tr } from '../../../i18n.js';

/** A client registered with the service's maker: where to make it, and its ID and secret. */
function OwnClient({ service, shared, connect, say, back }: {
  service: McpService; shared?: { name: string; title: string }; connect: (given: Given) => void;
  say: (text: string) => void; back: () => void;
}) {
  const client = service.client!;
  const [step, setStep] = useState<'choose' | 'id' | 'secret'>('choose');
  const [id, setId] = useState('');
  if (step === 'choose') {
    return (
      <Picker
        title={tr(`${service.title} accepts only OAuth clients registered with its maker`, `${service.title} 只接受在其开发商处注册的 OAuth 客户端`)}
        items={[
          ...(shared ? [{ label: tr(`Use the client of ${shared.title}`, `使用 ${shared.title} 的客户端`), description: tr('the same maker', '同一开发商'), value: 'shared' as const }] : []),
          { label: tr('How to register one', '如何注册'), description: tr('shows the steps and opens the page', '显示步骤并打开页面'), value: 'steps' as const },
          { label: tr('Enter the client ID', '输入客户端 ID'), value: 'id' as const },
          { label: tr('Back', '返回'), value: 'back' as const },
        ]}
        labelShare={0.4}
        onSelect={({ value }) => {
          if (value === 'shared') connect({ client_of: shared!.name });
          else if (value === 'id') setStep('id');
          else if (value === 'back') back();
          else {
            openInBrowser(client.page);
            say([
              tr(`Register a client for ${service.title}, once:`, `为 ${service.title} 注册客户端（只需一次）：`), ...client.steps.map((one, i) => `${i + 1}. ${one.en}`),
              tr(`Page: ${client.page}`, `页面：${client.page}`), tr(`Redirect address: ${client.redirect_address}`, `重定向地址：${client.redirect_address}`),
            ].join('\n'));
          }
        }}
        onCancel={back}
      />
    );
  }
  const isId = step === 'id';
  return (
    <LineInput
      key={step}
      label={`${service.title}: ${isId ? tr('client ID', '客户端 ID') : tr(`client secret${client.secret === 'optional' ? tr(' (only without PKCE, else leave empty)', '（仅在不使用 PKCE 时填写，否则留空）') : ''}`, `客户端密钥${client.secret === 'optional' ? tr(' (only without PKCE, else leave empty)', '（仅在不使用 PKCE 时填写，否则留空）') : ''}`)}`}
      hint={isId ? tr(`Redirect address: ${client.redirect_address}`, `重定向地址：${client.redirect_address}`) : undefined}
      mask={!isId}
      onSubmit={(value) => {
        const typed = value.trim();
        if (isId) {
          if (!typed) return;
          if (client.secret === 'none') connect({ client_id: typed, client_secret: '' });
          else { setId(typed); setStep('secret'); }
        } else if (typed || client.secret === 'optional') connect({ client_id: id, client_secret: typed });
      }}
      onCancel={() => setStep(isId ? 'choose' : 'id')}
    />
  );
}

/** /mcp finish: a browser on another computer cannot open the page a sign-in ends on; its address carries the answer. */
export function FinishSignInPanel({ name, say, close }: PanelProps & { name: string }) {
  return (
    <LineInput
      label={tr(`Sign-in to ${name}: the address the browser ended on`, `登录 ${name}：浏览器最后停留的地址`)}
      hint={tr("The browser says that the page cannot be opened. Copy its whole address, which starts with http://127.0.0.1 or http://localhost.", '浏览器会提示无法打开页面。请复制完整地址，它以 http://127.0.0.1 或 http://localhost 开头。')}
      mask
      onSubmit={(address) => {
        if (!address.trim()) return;
        close();
        workerJson(`${serverPath(name)}/auth/callback`, { method: 'POST', body: { address: address.trim() } })
          .then(() => say(tr(`The sign-in to ${name} was handed over.`, `已提交 ${name} 的登录。`)), (error) => say(tr(`The sign-in to ${name} was not finished: ${errorText(error)}`, `${name} 的登录未完成：${errorText(error)}`)));
      }}
      onCancel={close}
    />
  );
}

export function ServicesPanel({ name, say, close }: PanelProps & { name?: string }) {
  const { data, error, loading } = useLoaded(async (signal) => {
    const [services, servers] = await Promise.all([readServices(signal), readServers(signal)]);
    return { services, servers };
  });
  const [chosen, setChosen] = useState<string | undefined>(name);
  const title = tr('Connect a service', '连接服务');
  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={[tr(`Not read: ${error}`, `未能读取：${error}`)]} onClose={close} />
      : <PanelNote title={title} lines={[tr('Loading…', '正在加载…')]} onClose={close} />;
  }
  const back = () => (name === undefined ? setChosen(undefined) : close());
  const connect = (service: McpService, server: McpServer | undefined, given?: Given) => {
    say(tr(`Connecting ${service.title}…`, `正在连接 ${service.title}…`));
    void connectService(service, server, given, say, freeName(service, data.servers));
    close();
  };
  if (chosen !== undefined) {
    const service = data.services.find((one) => one.name === chosen.toLowerCase());
    if (!service) {
      return <PanelNote title={title} tone="error" lines={[tr(`There is no service ${chosen}. /mcp connect lists them; /mcp add takes any other server.`, `没有名为 ${chosen} 的服务。/mcp connect 可列出服务；/mcp add 可添加任何其他服务器。`)]} onClose={back} />;
    }
    const server = serviceServer(service, data.servers);
    if (needsClient(service, server)) {
      const other = data.services.find((one) => one.name !== service.name && one.client?.maker === service.client?.maker
        && serviceServer(one, data.servers)?.auth?.client_id);
      return (
        <OwnClient
          key={service.name} service={service} say={say} back={back}
          shared={other && { name: serviceServer(other, data.servers)!.name, title: other.title }}
          connect={(given) => connect(service, server, given)}
        />
      );
    }
    if (needsToken(service, server)) {
      return (
        <LineInput
          key={service.name}
          label={tr(`${service.title}: token`, `${service.title}：令牌`)}
          hint={`${service.token_help?.en ?? ''} ${service.token_page ?? ''}`.trim()}
          mask
          onSubmit={(token) => { if (token.trim()) connect(service, server, token.trim()); }}
          onCancel={back}
        />
      );
    }
    if (server?.ready) {
      return (
        <PanelNote
          title={service.title}
          lines={[
            tr(`Connected as ${server.name}, ${server.tool_count} tools.`, `已连接为 ${server.name}，${server.tool_count} 个工具。`), tr(`/mcp show ${server.name} lists them.`, `/mcp show ${server.name} 可列出工具。`),
            ...(server.auth?.kind === 'oauth' ? [tr(`/mcp signin ${server.name} signs in with another account.`, `/mcp signin ${server.name} 可换用其他账号登录。`)] : []),
          ]}
          onClose={back}
        />
      );
    }
    return (
      <Picker
        key={service.name}
        title={tr(`Connect ${service.title}`, `连接 ${service.title}`)}
        items={[
          { label: service.token_page ? tr('Connect', '连接') : tr('Sign in in the browser', '在浏览器中登录'), description: service.description.en, value: 'connect' as const },
          { label: tr('Back', '返回'), value: 'back' as const },
        ]}
        onSelect={({ value }) => { if (value === 'connect') connect(service, server); else back(); }}
        onCancel={back}
      />
    );
  }
  return (
    <Picker
      key="list"
      title={title}
      items={data.services.map((service) => {
        const server = serviceServer(service, data.servers);
        return {
          label: service.title,
          description: [server ? mcpState(server) : '', service.description.en].filter(Boolean).join(' · '),
          value: service.name,
          mark: { glyph: server?.ready ? '●' : ' ', tone: 'success' as const },
        };
      })}
      onSelect={({ value }) => {
        const service = data.services.find((one) => one.name === value);
        if (service?.token_page && needsToken(service, serviceServer(service, data.servers))) {
          openInBrowser(service.token_page);
          say(`${service.token_help?.en ?? tr(`${service.title} takes a token.`, `${service.title} 使用令牌。`)}\n${service.token_page}`);
        }
        setChosen(value);
      }}
      onCancel={close}
    />
  );
}
