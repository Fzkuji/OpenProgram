/** The panel that has the input's place, opened by a command (commands/workCommands.ts). */
import React from 'react';
import { BackupPanel } from './BackupPanel.js';
import { ImportPanel } from './ImportPanel.js';
import type { PanelProps } from './panel.js';
import type { GivesBack, Reloads } from './RewindPanel.js';
import { PreviewPanel } from './PreviewPanel.js';
import { PullRequestsPanel } from './PullRequestsPanel.js';
import { RewindPanel } from './RewindPanel.js';
import { RunningPanel } from './RunningPanel.js';
import { FinishSignInPanel, ServicesPanel } from './ServicesPanel.js';

export type OpenPanel =
  | { kind: 'side_question' }
  | { kind: 'running' }
  | { kind: 'preview' }
  | { kind: 'backup' }
  | { kind: 'rewind' }
  | { kind: 'import' }
  | { kind: 'services'; name?: string }
  | { kind: 'finish_sign_in'; name: string }
  | { kind: 'pull_requests'; path: string; machineId?: string; number?: number };

/** Every panel but the side question, whose state the screen holds. `write` puts
 *  text into the input, `giveBack` a message with its files, and `reload` reads the
 *  conversation again and keeps the line it is given. */
export function PanelHost({ panel, write, giveBack, reload, ...props }: PanelProps & {
  panel: Exclude<OpenPanel, { kind: 'side_question' }>; write: (text: string) => void; giveBack: GivesBack; reload: Reloads;
}) {
  switch (panel.kind) {
    case 'running': return <RunningPanel {...props} />;
    case 'preview': return <PreviewPanel {...props} />;
    case 'backup': return <BackupPanel {...props} />;
    case 'rewind': return props.sessionId ? <RewindPanel {...props} sessionId={props.sessionId} giveBack={giveBack} reload={reload} /> : null;
    case 'import': return <ImportPanel {...props} />;
    case 'services': return <ServicesPanel {...props} name={panel.name} />;
    case 'finish_sign_in': return <FinishSignInPanel {...props} name={panel.name} />;
    case 'pull_requests': return <PullRequestsPanel {...props} path={panel.path} machineId={panel.machineId} number={panel.number} write={write} />;
  }
}
