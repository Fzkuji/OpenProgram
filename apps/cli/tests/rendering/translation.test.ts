import { readFileSync, readdirSync } from 'fs';
import { join, relative } from 'path';
import { describe, expect, it } from 'vitest';
import { untranslated } from '../../../web/scripts/lint/texts.mjs';

/** The files with texts of the interface: not the renderer, generated code, or tables of names. */
function interfaceFiles(root: string): Array<{ file: string; source: string }> {
  const skipped = /(?:^|\/)runtime\/|generated|\.d\.ts$|theme\/|utils\/syntax\.ts$|Demo\.tsx$/;
  return readdirSync(root, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile() && /\.tsx?$/.test(entry.name))
    .map((entry) => relative(root, join(entry.parentPath, entry.name)).replaceAll('\\', '/'))
    .filter((file) => !skipped.test(file))
    .sort()
    .map((file) => ({ file, source: readFileSync(join(root, file), 'utf8') }));
}

const FILES = interfaceFiles(join(__dirname, '..', '..', 'src'));

/** Texts that stay as they are, each with the reason. */
const KEPT: Record<string, string[]> = {
  // What the agent is asked to do; it answers in the conversation's language.
  'commands/handler.ts': ['Review the current', 'Write the AGENTS.md', 'First read the project', 'Then write AGENTS.md',
    'Leave out generic advice', 'If AGENTS.md already exists'],
  // The kind of a panel, no text.
  'commands/workCommands.ts': ['compare replies'],
  // A sample of code and the product's name.
  'components/ThemePicker.tsx': ['parse.ts', '- const x =', '+ const x ='],
  'components/Welcome.tsx': ['◆ OpenProgram', 'enter'],
  // What a tool wrote, recognised by its words.
  'components/tools/toolView.ts': ['[More results follow'],
  // Read by the program that started this one.
  'index.tsx': ['OpenProgram Ink TUI ready'],
  'startupHandshake.ts': ['OpenProgram Ink TUI first frame ready'],
  // A property looked for, a reason sent to the Worker, and values as they are typed.
  'screens/repl/panels/PreviewPanel.tsx': ['start'],
  'screens/repl/panels/BoardPanel.tsx': ['… · /board limit'],
  'screens/repl/pickerRouter.tsx': ['cancel.user', 'off … persistent', 'bypass … plan', '(HEAD)'],
  // Kept in English where they are compared; `activityText` shows them in Chinese.
  'screens/repl/sentMessage.ts': ['Waiting for the Worker', 'no answer to this message yet', 'Compacting context'],
  'screens/repl/wsHandlers/handleChatResponse.ts': ['Compacting context'],
  // Errors of a wrong use in this program's own code.
  'ui/ModalProvider.tsx': ['useModal must be called'],
  'ui/ToastProvider.tsx': ['useToast must be called'],
  // Commands of the system's own clipboard tools.
  'utils/attachments.ts': ['set png_data', 'set fp to open', 'write png_data', 'close access fp', 'Add-Type', 'wl-paste', 'xclip'],
};

const listed = (found: ReturnType<typeof untranslated>) => found.map((row) => `${row.file}:${row.line} ${row.text}`);

describe('the texts of the terminal interface', () => {
  it('have a Chinese translation', () => {
    const found = FILES.flatMap(({ file, source }) => untranslated(source, file))
      .filter((row) => !(KEPT[row.file] ?? []).some((text) => row.text.startsWith(text)));
    expect(listed(found)).toEqual([]);
  });
  it('are found when one is added in English only', () => {
    const rows = untranslated(`
      ctx.pushSystem('Stopped.');
      const row = { label: busy ? 'Working' : tr('Idle', '空闲'), value: 'working' };
      const view = <Text title="Files">Loading {name}</Text>;
      const reason = \`the answer of \${name} could not be read\`;
      if (state === 'not read yet') return tr('Not read yet', '尚未读取');
      const half = tr('Not read yet', 'Not read yet');
    `, 'sample.tsx');
    expect(rows.map((row) => row.text)).toEqual(['Stopped.', 'Working', 'Files', 'Loading', 'the answer of … could not be read', 'Not read yet']);
  });
});
