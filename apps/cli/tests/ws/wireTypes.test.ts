import { basename, resolve } from 'path';
import ts from 'typescript';
import { expect, it } from 'vitest';

// The typecheck is what ties this client to the Worker's definition
// (command_schema.py, wire_schema.py), so a field renamed there must break
// it. One field per record: a record typed by hand again, or read through a
// cast, reports nothing for its field. An error in an outer record hides the
// ones in the records it holds, so only the inner one is named.
const USED = [
  'ForkPayload.proof_hash', 'RetryPayload.checkpoint_id',
  'WaitAnswerPayload.answer', 'WaitDeclinePayload.reason',
  'ForkCommand.payload', 'RetryCommand.payload', 'CancelCommand.expected_version',
  'CancelRequestCommand.client_request_id',
  'Attachment.media_type', 'ChatCommand.permission_mode', 'ServerIdentity.capabilities',
  'ChatAck.status_version', 'ChatRefusal.code', 'TurnError.machine_id', 'TurnResult.branch_id',
  'CommandState.latest_snapshot', 'EventCursor.next_sequence', 'CommandUpdate.event_cursor',
  'QuestionAsked.wait_generation', 'QuestionReplied.id', 'QuestionRejected.id',
  'ExecutionCommandUpdatedFrame.command', 'WaitingMessage.branch_id', 'WaitingMessages.revision', 'WaitingMessageCommand.do',
];

const config = ts.getParsedCommandLineOfConfigFile('tsconfig.json', {}, {
  ...ts.sys, onUnRecoverableConfigFileDiagnostic: (found) => { throw new Error(String(found.messageText)); },
})!;
const WIRE = resolve('src/ws/wire.generated.ts');

/** The errors of the typecheck with the text of the generated file changed. */
function errors(change: (text: string) => string): string[] {
  const host = ts.createCompilerHost(config.options);
  const read = host.getSourceFile;
  host.getSourceFile = (path, options) => (resolve(path) === WIRE
    ? ts.createSourceFile(path, change(ts.sys.readFile(path)!), options)
    : read(path, options));
  const program = ts.createProgram(config.fileNames, config.options, host);
  return program.getSourceFiles().filter((file) => !file.fileName.includes('node_modules'))
    .flatMap((file) => program.getSemanticDiagnostics(file))
    .map((found) => `${basename(found.file!.fileName)}: ${ts.flattenDiagnosticMessageText(found.messageText, ' ')}`);
}

it('a renamed field of the wire definition breaks the typecheck', () => {
  const found = errors((text) => USED.reduce((changed, used) => {
    const [record, field] = used.split('.');
    const renamed = changed.replace(new RegExp(`(interface ${record} \\{[^}]*?\\n  )${field}(\\??:)`), `$1${field}_renamed$2`);
    expect(renamed, used).not.toBe(changed);
    return renamed;
  }, text));
  const missed = USED.filter((used) => {
    const [record, field] = used.split('.');
    return !found.some((line) => line.includes(`'${field}'`) && line.includes(record!));
  });
  expect(missed, found.join('\n')).toEqual([]);
}, 90_000);
