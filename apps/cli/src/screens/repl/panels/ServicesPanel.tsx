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
        title={`${service.title} accepts only OAuth clients registered with its maker`}
        items={[
          ...(shared ? [{ label: `Use the client of ${shared.title}`, description: 'the same maker', value: 'shared' as const }] : []),
          { label: 'How to register one', description: 'shows the steps and opens the page', value: 'steps' as const },
          { label: 'Enter the client ID', value: 'id' as const },
          { label: 'Back', value: 'back' as const },
        ]}
        labelShare={0.4}
        onSelect={({ value }) => {
          if (value === 'shared') connect({ client_of: shared!.name });
          else if (value === 'id') setStep('id');
          else if (value === 'back') back();
          else {
            openInBrowser(client.page);
            say([
              `Register a client for ${service.title}, once:`, ...client.steps.map((one, i) => `${i + 1}. ${one.en}`),
              `Page: ${client.page}`, `Redirect address: ${client.redirect_address}`,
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
      label={`${service.title}: ${isId ? 'client ID' : `client secret${client.secret === 'optional' ? ' (only without PKCE, else leave empty)' : ''}`}`}
      hint={isId ? `Redirect address: ${client.redirect_address}` : undefined}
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
      label={`Sign-in to ${name}: the address the browser ended on`}
      hint="The browser says that the page cannot be opened. Copy its whole address, which starts with http://127.0.0.1 or http://localhost."
      mask
      onSubmit={(address) => {
        if (!address.trim()) return;
        close();
        workerJson(`${serverPath(name)}/auth/callback`, { method: 'POST', body: { address: address.trim() } })
          .then(() => say(`The sign-in to ${name} was handed over.`), (error) => say(`The sign-in to ${name} was not finished: ${errorText(error)}`));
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
  const title = 'Connect a service';
  if (!data) {
    return error && !loading
      ? <PanelNote title={title} tone="error" lines={[`Not read: ${error}`]} onClose={close} />
      : <PanelNote title={title} lines={['Loading…']} onClose={close} />;
  }
  const back = () => (name === undefined ? setChosen(undefined) : close());
  const connect = (service: McpService, server: McpServer | undefined, given?: Given) => {
    say(`Connecting ${service.title}…`);
    void connectService(service, server, given, say, freeName(service, data.servers));
    close();
  };
  if (chosen !== undefined) {
    const service = data.services.find((one) => one.name === chosen.toLowerCase());
    if (!service) {
      return <PanelNote title={title} tone="error" lines={[`There is no service ${chosen}. /mcp connect lists them; /mcp add takes any other server.`]} onClose={back} />;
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
          label={`${service.title}: token`}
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
            `Connected as ${server.name}, ${server.tool_count} tools.`, `/mcp show ${server.name} lists them.`,
            ...(server.auth?.kind === 'oauth' ? [`/mcp signin ${server.name} signs in with another account.`] : []),
          ]}
          onClose={back}
        />
      );
    }
    return (
      <Picker
        key={service.name}
        title={`Connect ${service.title}`}
        items={[
          { label: service.token_page ? 'Connect' : 'Sign in in the browser', description: service.description.en, value: 'connect' as const },
          { label: 'Back', value: 'back' as const },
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
          say(`${service.token_help?.en ?? `${service.title} takes a token.`}\n${service.token_page}`);
        }
        setChosen(value);
      }}
      onCancel={close}
    />
  );
}
