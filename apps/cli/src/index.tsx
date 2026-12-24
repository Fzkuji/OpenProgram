import React from 'react';
import { render } from './runtime/index';
import { REPL } from './screens/REPL.js';
import { Demo } from './screens/Demo.js';
import { BackendClient } from './ws/client.js';
import { ThemeProvider } from './theme/ThemeProvider.js';
import { parseTuiOptions } from './options.js';
import { createTuiReadyHandshake } from './startupHandshake.js';
import { exitNotice, runExitTasks } from './utils/exitTasks.js';
import { tr } from './i18n.js';

const {
  ws,
  demo,
  probe,
  altScreen,
  screenReader,
  initialAgent,
  initialConversation,
  startsPrivate,
} = parseTuiOptions(process.argv.slice(2));

// Raw-mode Ctrl-C is handled by the REPL. Signals delivered by a supervisor,
// ssh disconnect, or `kill` still need conventional exit codes; process.exit
// runs the runtime's synchronous signal-exit terminal cleanup first.
// A private chat is deleted first, for which the Worker has a moment; a second
// signal exits at once.
let isEnding = false;
const endWith = (code: number) => () => {
  if (isEnding) process.exit(code);
  isEnding = true;
  void runExitTasks(1800).finally(() => process.exit(code));
};
process.on('SIGINT', endWith(130));
process.on('SIGTERM', endWith(143));
// The terminal window was closed, or the connection to it was lost.
process.on('SIGHUP', endWith(129));

async function main(): Promise<void> {
  if (probe) {
    process.stdout.write('OpenProgram Ink TUI ready\n');
    return;
  }

  if (!process.stdin.isTTY || !process.stdout.isTTY) {
    process.stderr.write(
      tr('OpenProgram TUI requires terminal stdin and stdout; use `openprogram --print` for pipelines.\n', 'OpenProgram TUI 需要终端的标准输入和输出；在管道中请使用 `openprogram --print`。\n'),
    );
    process.exitCode = 2;
    return;
  }

  const client = new BackendClient(ws);
  try {
    if (!demo) client.connect();

    // ThemeProvider performs terminal queries through Ink's shared input
    // parser. A separate pre-render OSC listener races raw-mode setup and can
    // consume the user's first keystrokes on fast Linux terminals.
    const root = demo
      ? <ThemeProvider><Demo /></ThemeProvider>
      : (
        <ThemeProvider>
          <REPL
            client={client}
            altScreen={altScreen}
            screenReader={screenReader}
            initialAgent={initialAgent}
            initialConversation={initialConversation}
            startsPrivate={startsPrivate}
          />
        </ThemeProvider>
      );
    const startup = createTuiReadyHandshake();
    const instance = await render(root, {
      exitOnCtrlC: false,
      onFrame: startup.onFrame,
    });
    startup.mounted();
    await instance.waitUntilExit();
    if (exitNotice()) process.stderr.write(`${exitNotice()}\n`);
  } finally {
    // A synchronous Ink mount/raw-mode failure must not leave the WebSocket
    // (or one of its reconnect timers) keeping the CLI process alive.
    if (!demo) client.close();
    // What still waits for an answer (the sign-in of /mcp connect, a backup)
    // goes on in the Worker; it does not hold the shell. Nothing waits here
    // when the program ends by itself before that.
    setTimeout(() => process.exit(), 1500).unref();
  }
}

main().catch((err: unknown) => {
  // eslint-disable-next-line no-console
  console.error(err);
  process.exit(1);
});
