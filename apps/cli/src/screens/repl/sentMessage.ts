/**
 * A sent message until the Worker answers it, and the queue that waits for a
 * restarted Worker.
 *
 * The answer to a send comes on the connection that carried it. When that
 * connection closes first, nobody here can tell whether the Worker has the
 * message. A Worker that announces `repeat_send` recognises the send by its
 * `client_request_id`, so the same command is sent again under a new
 * `request_id`; to any other Worker it is not, and the text goes back to the
 * input. The web client and the iOS app follow the same rule.
 */
import type { ChatCommand } from '../../ws/wire.generated.js';
import type { PendingAttachment } from '../../utils/attachments.js';
import type { Activity } from './types.js';
import { tr } from '../../i18n.js';

export const REPEAT_SEND = 'repeat_send';
/** How often one message is written to a connection in all. */
export const SEND_ATTEMPTS = 3;
/** How long an unanswered message waits: for the Worker's answer on an open
 *  connection or, once lost, for what the next one says about it.
 *  The web's requests wait as long (`REPLY_WAIT_MS`): a busy Worker answers
 *  late, not never. */
export const UNANSWERED_LIMIT_MS = 120_000;
/** When the spinner says that the Worker has not answered yet. */
export const UNANSWERED_NOTICE_MS = 10_000;
/** How often a held queue asks for the run state, and waits are checked. */
export const HOLD_ASK_MS = 15_000;
/** How long the queue is held without the Worker saying that it still has to be. */
export const HOLD_LIMIT_MS = 60_000;

export interface SentMessage {
  /** Repeated unchanged, with its `client_request_id`. The `request_id` of
   *  a transmission is added when it is written. */
  frame: ChatCommand;
  /** What was typed, to put back into the input. */
  text: string;
  attachments: PendingAttachment[];
  /** Its row in the transcript on screen. */
  rowId: string;
  /** How often it was written to a connection. */
  attempts: number;
  /** Its text went out before under this `client_request_id`, and nobody
   *  could tell what became of it. */
  resent?: boolean;
  /** The connection that carried it closed before an answer came. */
  lost: boolean;
  /** When its present wait began: when it was last written, or when its
   *  connection closed. */
  waitingSince: number;
}

/** Why a message went back to the input. */
export const NOT_SENT = () => tr('Not sent: there was no connection. The message is back in the input.', '未发送：没有连接。消息已放回输入框。');
export const NOT_RECEIVED = () => tr('Not sent: the connection closed before the Worker had the message. It is back in the input.', '未发送：Worker 收到消息之前连接已关闭。消息已放回输入框。');
export const MAY_HAVE_ARRIVED = () => tr('The connection closed before the Worker answered, so this message may have arrived. ', 'Worker 响应之前连接已关闭，因此此消息可能已送达。')
  + tr('It is back in the input and is not sent again by itself.', '消息已放回输入框，不会自动重新发送。');
export const FAILED_UNANSWERED = () => tr('The Worker could not finish handling this message, which it may have stored. ', 'Worker 未能处理完此消息，但可能已保存。')
  + tr('It is back in the input and is not sent again by itself.', '消息已放回输入框，不会自动重新发送。');
export const NOT_ANSWERED = () => tr('The Worker did not answer within two minutes, so this message may have arrived. ', 'Worker 在两分钟内没有响应，因此此消息可能已送达。')
  + tr('It is back in the input and is not sent again by itself.', '消息已放回输入框，不会自动重新发送。');
export const LEFT_UNANSWERED = () => tr('The Worker had not answered this message yet, so it may have arrived. ', 'Worker 尚未响应此消息，因此它可能已送达。')
  + tr('It is in the input and is not sent again by itself.', '消息在输入框中，不会自动重新发送。');
export const refused = (reason: string): string => tr(`Not sent: ${reason} The message is back in the input.`, `未发送：${reason} 消息已放回输入框。`);

const WAITING_VERB = 'Waiting for the Worker';
const NO_ANSWER_YET = 'no answer to this message yet';

const VERBS: Record<string, string> = {
  Thinking: '正在思考', Streaming: '正在输出', 'Compacting context': '正在压缩上下文',
  [WAITING_VERB]: '正在等待 Worker', [NO_ANSWER_YET]: '此消息还没有得到响应',
};
/** What the spinner says. An activity keeps its words in English, since they are compared. */
export const activityText = (words: string): string => {
  const called = /^Calling (.+)$/.exec(words)?.[1];
  return called ? tr(words, `正在调用 ${called === 'a tool' ? '工具' : called}`) : tr(words, VERBS[words] ?? words);
};

/** The spinner of a turn whose message has no answer yet. What another turn
 *  shows there stays. */
export const waitingActivity = (activity: Activity | null, message: SentMessage): Activity => (
  activity && activity.verb !== 'Thinking' ? activity : {
    startedAt: message.waitingSince, ...activity, verb: WAITING_VERB, detail: NO_ANSWER_YET,
  }
);

/** The spinner once the turn is known to run. The end of another turn may
 *  have taken it away; a frame that came before the ack may have changed
 *  only its verb. */
export const runningActivity = (activity: Activity | null): Activity => {
  if (!activity) return { verb: 'Thinking', startedAt: Date.now() };
  if (activity.detail !== NO_ANSWER_YET) return activity;
  return { ...activity, verb: activity.verb === WAITING_VERB ? 'Thinking' : activity.verb, detail: undefined };
};

/** Queued messages that wait: for the load that says what runs (`load`), or
 *  for a restarted Worker's decision on an interrupted turn (`restart`). A
 *  message sent before that decision replaces the interrupted turn. */
export interface QueueHold {
  sessionId: string;
  waitsFor: 'load' | 'restart';
  until: number;
}
