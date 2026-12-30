/** The panel that has the input's place, opened by a command (commands/workCommands.ts). */
import React from 'react';
import { BackupPanel } from './BackupPanel.js';
import { BoardPanel } from './BoardPanel.js';
import { ComparePanel, type CompareChoice, type CompareView } from './ComparePanel.js';
import { CommandsPanel } from './CommandsPanel.js';
import { ComputersPanel } from './ComputersPanel.js';
import { ImportPanel } from './ImportPanel.js';
import type { PanelProps } from './panel.js';
import type { GivesBack, Reloads } from './RewindPanel.js';
import { PreviewPanel } from './PreviewPanel.js';
import { PullRequestsPanel } from './PullRequestsPanel.js';
import { RewindPanel } from './RewindPanel.js';
import { RunningPanel } from './RunningPanel.js';
import { SharePanel } from './SharePanel.js';
import { StoragePanel } from './StoragePanel.js';
import type { SendsRecording } from './RecordingsList.js';
import { FinishSignInPanel, ServicesPanel } from './ServicesPanel.js';
import { TreePanel } from './TreePanel.js';
import { TrustPanel } from './TrustPanel.js';

export type OpenPanel =
  | { kind: 'side_question' }
  | { kind: 'compare'; view: CompareView; messageId?: string }
  | { kind: 'running' }
  | { kind: 'preview' }
  | { kind: 'commands' }
  | { kind: 'trust' }
  | { kind: 'backup' }
  | { kind: 'computers'; moving?: boolean }
  | { kind: 'board'; projectId: string }
  | { kind: 'storage' }
  | { kind: 'share' }
  | { kind: 'rewind' }
  | { kind: 'tree' }
  | { kind: 'import' }
  | { kind: 'services'; name?: string }
  | { kind: 'finish_sign_in'; name: string }
  | { kind: 'pull_requests'; path: string; machineId?: string; number?: number };

/** Every panel but the side question, whose state the screen holds. `write` puts
 *  text into the input, `giveBack` a message with its files, and `reload` reads the
 *  conversation again and keeps the line it is given; `open` shows another one.
 *  `sendRecording` puts a recorded task into the next message. */
export function PanelHost({ panel, write, giveBack, reload, open, compare, sendRecording, checkoutBranch, ...props }: PanelProps & {
  panel: Exclude<OpenPanel, { kind: 'side_question' }>; write: (text: string) => void; giveBack: GivesBack; reload: Reloads;
  open: (sessionId: string) => void; compare: CompareChoice; sendRecording: SendsRecording;
  checkoutBranch: (headMsgId: string) => void;
}) {
  switch (panel.kind) {
    case 'compare': return <ComparePanel {...props} {...compare} view={panel.view} messageId={panel.messageId} />;
    case 'running': return <RunningPanel {...props} />;
    case 'preview': return <PreviewPanel {...props} />;
    case 'commands': return <CommandsPanel {...props} write={write} />;
    case 'trust': return <TrustPanel {...props} />;
    case 'backup': return <BackupPanel {...props} />;
    case 'computers': return <ComputersPanel {...props} moving={panel.moving} />;
    case 'board': return <BoardPanel {...props} projectId={panel.projectId} write={write} open={open} />;
    case 'share': return <SharePanel {...props} />;
    case 'storage': return <StoragePanel {...props} sendRecording={sendRecording} />;
    case 'rewind': return props.sessionId ? <RewindPanel {...props} sessionId={props.sessionId} giveBack={giveBack} reload={reload} /> : null;
    case 'tree': return props.sessionId ? <TreePanel {...props} sessionId={props.sessionId} checkoutBranch={checkoutBranch} /> : null;
    case 'import': return <ImportPanel {...props} />;
    case 'services': return <ServicesPanel {...props} name={panel.name} />;
    case 'finish_sign_in': return <FinishSignInPanel {...props} name={panel.name} />;
    case 'pull_requests': return <PullRequestsPanel {...props} path={panel.path} machineId={panel.machineId} number={panel.number} write={write} />;
  }
}
