import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';
import { contextBreakdownText, handleSlash, INIT_PROMPT, SlashContext } from '../../src/commands/handler.js';
import { longThroughFetch } from '../workerRoutes.js';

const originalCwd = process.cwd();

const makeCtx = (overrides: Partial<SlashContext> = {}): SlashContext => ({
  client: { send: vi.fn() } as never,
  pushSystem: vi.fn(),
  clearCommitted: vi.fn(),
  newSession: vi.fn(),
  exit: vi.fn(),
  openPicker: vi.fn(),
  openClaudeAccounts: vi.fn(),
  switchModel: vi.fn(),
  toggleBell: vi.fn(() => true),
  showWelcome: vi.fn(),
  showAgentInfo: vi.fn(),
  exportTranscript: vi.fn(async () => '/tmp/out.md'),
  ...overrides,
});

describe('handleSlash', () => {
  beforeEach(longThroughFetch);
  afterEach(() => {
    process.chdir(originalCwd);
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it('returns false for non-slash input', () => {
    expect(handleSlash('plain text', makeCtx())).toBe(false);
  });

  it('/help prints help text', () => {
    const ctx = makeCtx();
    expect(handleSlash('/help', ctx)).toBe(true);
    expect(ctx.pushSystem).toHaveBeenCalled();
  });

  it('/keybindings opens the shortcut reference', () => {
    const ctx = makeCtx();
    expect(handleSlash('/keybindings', ctx)).toBe(true);
    expect(ctx.openPicker).toHaveBeenCalledWith('shortcuts');
  });

  it('/review submits a read-only review turn', () => {
    const submitChat = vi.fn();
    const ctx = makeCtx({ submitChat });
    expect(handleSlash('/review main', ctx)).toBe(true);
    expect(submitChat).toHaveBeenCalledWith(expect.stringContaining('against main'));
    expect(submitChat).toHaveBeenCalledWith(expect.stringContaining('do not modify files'));
  });

  it('/review handles working tree, staged, and unstaged targets', () => {
    const submitChat = vi.fn();
    const ctx = makeCtx({ submitChat });
    expect(handleSlash('/review', ctx)).toBe(true);
    expect(submitChat).toHaveBeenLastCalledWith(expect.stringContaining('working-tree code changes'));
    expect(handleSlash('/review staged', ctx)).toBe(true);
    expect(submitChat).toHaveBeenLastCalledWith(expect.stringContaining('staged code changes'));
    expect(submitChat).toHaveBeenLastCalledWith(expect.stringContaining('git diff --cached'));
    expect(handleSlash('/review --cached', ctx)).toBe(true);
    expect(submitChat).toHaveBeenLastCalledWith(expect.stringContaining('staged code changes'));
    expect(handleSlash('/review unstaged', ctx)).toBe(true);
    expect(submitChat).toHaveBeenLastCalledWith(expect.stringContaining('unstaged working-tree code changes'));
  });

  it('/memory lists topics through the owner API', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => [{ path: 'people/alice.md', title: 'Alice' }],
    }));
    const ctx = makeCtx();

    expect(handleSlash('/memory list', ctx)).toBe(true);
    await vi.waitFor(() => {
      expect(ctx.pushSystem).toHaveBeenCalledWith('Memory topics:\n• people/alice.md — Alice');
    });
  });

  it('/memory edit saves quoted content through the owner API', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ ok: true }) });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash('/memory edit people/alice.md "# Alice Smith"', ctx);
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        'http://backend.test/api/memory/topics/people%2Falice.md',
        expect.objectContaining({
          method: 'PUT',
          body: JSON.stringify({ content: '# Alice Smith' }),
        }),
      );
    });
  });

  it('/jobs requests canonical job DTOs for the active session', () => {
    const send = vi.fn();
    const ctx = makeCtx({
      client: { send } as never,
      currentConversation: 'session-1',
    });
    expect(handleSlash('/jobs', ctx)).toBe(true);
    expect(send).toHaveBeenCalledWith({
      action: 'list_jobs',
      session_id: 'session-1',
    });
  });

  it('/jobs <id> requests one canonical job DTO', () => {
    const send = vi.fn();
    const ctx = makeCtx({ client: { send } as never });
    expect(handleSlash('/jobs t1', ctx)).toBe(true);
    expect(send).toHaveBeenCalledWith({ action: 'get_job', job_id: 't1' });
  });

  it('/steer sends its text for the running turn', () => {
    const steer = vi.fn();
    expect(handleSlash('/steer prefer the approved source', makeCtx({ steer }))).toBe(true);
    expect(steer).toHaveBeenCalledWith('prefer the approved source');
  });

  it('submits fork and retry through the execution command callback', () => {
    const submitExecutionCommand = vi.fn(() => true);
    const ctx = makeCtx({ submitExecutionCommand });

    expect(handleSlash('/retry checkpoint-1', ctx)).toBe(true);
    expect(handleSlash(
      '/fork checkpoint-1 manifest-1 proof-hash-1',
      ctx,
    )).toBe(true);

    expect(submitExecutionCommand).toHaveBeenNthCalledWith(
      1, 'retry', { checkpoint_id: 'checkpoint-1' },
    );
    expect(submitExecutionCommand).toHaveBeenNthCalledWith(2, 'fork', {
      checkpoint_id: 'checkpoint-1', manifest_id: 'manifest-1',
      proof_hash: 'proof-hash-1',
    });
  });

  it('/clear empties committed', () => {
    const ctx = makeCtx();
    handleSlash('/clear', ctx);
    expect(ctx.clearCommitted).toHaveBeenCalled();
  });

  it('/quit exits', () => {
    const ctx = makeCtx();
    handleSlash('/quit', ctx);
    expect(ctx.exit).toHaveBeenCalled();
  });

  it('/model with no arg opens model picker', () => {
    const ctx = makeCtx();
    handleSlash('/model', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('model');
  });

  it('/model with a name hands the whole name over', () => {
    const ctx = makeCtx();
    handleSlash('/model GPT 5.5 mini', ctx);
    expect(ctx.switchModel).toHaveBeenCalledWith('GPT 5.5 mini');
  });

  it('/mcp add with an address adds a remote server that signs in, or takes a token', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ enabled: true, ready: true, error: null, tool_count: 1 }) });
    vi.stubGlobal('fetch', fetchMock);
    handleSlash('/mcp add docs https://mcp.example/mcp', makeCtx());
    handleSlash('/mcp add docs https://mcp.example/mcp --bearer abc', makeCtx());
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    const sent = fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body));
    expect(sent[0]).toMatchObject({ type: 'http', url: 'https://mcp.example/mcp', auth: { kind: 'oauth' } });
    expect(sent[1]).toMatchObject({ type: 'http', auth: { kind: 'bearer', token: 'abc' } });
  });

  it('/mcp add leaves --bearer to a command, and refuses it where it would be lost', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ enabled: true, ready: true, error: null, tool_count: 1 }) });
    vi.stubGlobal('fetch', fetchMock);
    handleSlash('/mcp add x npx some-server --bearer abc --timeout 9', makeCtx());
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body))
      .toMatchObject({ type: 'local', command: ['npx', 'some-server', '--bearer', 'abc'], timeout_seconds: 9 });
    const ctx = makeCtx();
    handleSlash('/mcp add x https://mcp.example/mcp extra --bearer abc', ctx);
    handleSlash('/mcp add x --bearer abc npx some-server', ctx);
    expect(vi.mocked(ctx.pushSystem).mock.calls.map(([line]) => line)).toEqual([
      expect.stringContaining('here extra does'), expect.stringContaining('--bearer is for an address')]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('/agent with no arg opens agent picker', () => {
    const ctx = makeCtx();
    handleSlash('/agent', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('agent');
  });

  it('/agent <id> sends set_default_agent', () => {
    const send = vi.fn();
    const ctx = makeCtx({ client: { send } as never });
    handleSlash('/agent worker', ctx);
    expect(send).toHaveBeenCalledWith({ action: 'set_default_agent', id: 'worker' });
  });

  it('/login (no arg) opens the Claude accounts panel', () => {
    const ctx = makeCtx();
    handleSlash('/login', ctx);
    expect(ctx.openClaudeAccounts).toHaveBeenCalled();
  });

  it('/login claude opens the Claude accounts panel', () => {
    const ctx = makeCtx();
    handleSlash('/login claude', ctx);
    expect(ctx.openClaudeAccounts).toHaveBeenCalled();
  });

  it('/login wechat opens the channel picker (not a raw command)', () => {
    const ctx = makeCtx();
    handleSlash('/login wechat', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('channel');
    expect(ctx.openClaudeAccounts).not.toHaveBeenCalled();
  });

  it('/logout opens the Claude accounts panel', () => {
    const ctx = makeCtx();
    handleSlash('/logout', ctx);
    expect(ctx.openClaudeAccounts).toHaveBeenCalled();
  });

  it('/resume opens resume picker', () => {
    const ctx = makeCtx();
    handleSlash('/resume', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('resume');
  });

  it('/effort sets thinking effort', () => {
    const setThinkingEffort = vi.fn();
    const ctx = makeCtx({ setThinkingEffort });
    handleSlash('/effort minimal', ctx);
    expect(setThinkingEffort).toHaveBeenCalledWith('minimal');
  });

  it('/effort accepts max, ultra, persistent and validates against active model thinking_levels', () => {
    const setThinkingEffort = vi.fn();
    const fullCtx = makeCtx({
      setThinkingEffort,
      availableThinkingEfforts: ['off', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent'],
    });
    expect(handleSlash('/effort max', fullCtx)).toBe(true);
    expect(handleSlash('/effort ultra', fullCtx)).toBe(true);
    expect(handleSlash('/effort persistent', fullCtx)).toBe(true);
    expect(handleSlash('/effort persist', fullCtx)).toBe(true);
    expect(setThinkingEffort.mock.calls.map(([v]) => v)).toEqual(['max', 'ultra', 'persistent', 'persistent']);

    const limitedSet = vi.fn();
    const limitedCtx = makeCtx({
      setThinkingEffort: limitedSet,
      availableThinkingEfforts: ['off', 'low', 'medium', 'high'],
    });
    expect(handleSlash('/effort ultra', limitedCtx)).toBe(true);
    expect(limitedSet).not.toHaveBeenCalled();
    expect(limitedCtx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('not supported by the active model'));
  });

  it('/effort with no arg opens effort picker', () => {
    const ctx = makeCtx({ currentThinkingEffort: 'high', setThinkingEffort: vi.fn() });
    handleSlash('/effort', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('effort');
  });

  it('/fast toggles priority tier and honors fast_capability gating', () => {
    const setFastMode = vi.fn();
    const supportedCtx = makeCtx({
      fastMode: false,
      fastSupported: true,
      fastCapability: { status: 'supported', source: 'xai-api' },
      setFastMode,
    });
    expect(handleSlash('/fast', supportedCtx)).toBe(true);
    expect(setFastMode).toHaveBeenCalledWith(true);
    expect(handleSlash('/fast off', supportedCtx)).toBe(true);
    expect(setFastMode).toHaveBeenCalledWith(false);
    expect(handleSlash('/fast status', supportedCtx)).toBe(true);
    expect(supportedCtx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('supported (xai-api)'));

    const unsupportedSet = vi.fn();
    const unsupportedCtx = makeCtx({
      fastMode: false,
      fastSupported: false,
      fastCapability: { status: 'unsupported', source: 'configuration' },
      setFastMode: unsupportedSet,
    });
    expect(handleSlash('/fast on', unsupportedCtx)).toBe(true);
    expect(unsupportedSet).not.toHaveBeenCalled();
    expect(unsupportedCtx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('disabled for this model/route (configuration)'));
    // Turning off is always permitted even if unsupported.
    expect(handleSlash('/fast off', unsupportedCtx)).toBe(true);
    expect(unsupportedSet).toHaveBeenCalledWith(false);
  });

  it('/fork with 0 args or a name forks the conversation via /api/chat/branch_session', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ ok: true, new_session_id: 'local_forked_1', title: 'alt-approach' }),
    });
    vi.stubGlobal('fetch', fetchMock);
    const openConversation = vi.fn();
    const ctx = makeCtx({
      currentConversation: 'local_src_1',
      currentBranchId: 'branch-a',
      openConversation,
    });

    expect(handleSlash('/fork alt-approach', ctx)).toBe(true);
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        'http://backend.test/api/chat/branch_session',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({
            session_id: 'local_src_1',
            title: 'alt-approach',
            branch_id: 'branch-a',
          }),
        }),
      );
      expect(openConversation).toHaveBeenCalledWith(
        'local_forked_1',
        expect.stringContaining('local_forked_1 (alt-approach)'),
      );
    });

    fetchMock.mockClear();
    expect(handleSlash('/fork', ctx)).toBe(true);
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        'http://backend.test/api/chat/branch_session',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({
            session_id: 'local_src_1',
            branch_id: 'branch-a',
          }),
        }),
      );
    });
  });

  it('/fork execution delegates to execution fork command', () => {
    const submitExecutionCommand = vi.fn(() => true);
    const ctx = makeCtx({ submitExecutionCommand, currentConversation: 'local_src_1' });
    expect(handleSlash('/fork execution ckpt-1 man-1 proof-1', ctx)).toBe(true);
    expect(submitExecutionCommand).toHaveBeenCalledWith('fork', {
      checkpoint_id: 'ckpt-1',
      manifest_id: 'man-1',
      proof_hash: 'proof-1',
    });
  });

  it('/diff splits multi-argument git flags and resolves active worktree cwd', async () => {
    const { mkdtempSync, writeFileSync, rmSync } = await import('node:fs');
    const { tmpdir } = await import('node:os');
    const { join } = await import('node:path');
    const { execFileSync } = await import('node:child_process');

    const repoDir = mkdtempSync(join(tmpdir(), 'op-cli-diff-wt-'));
    try {
      execFileSync('git', ['init'], { cwd: repoDir });
      execFileSync('git', ['config', 'user.email', 'test@example.com'], { cwd: repoDir });
      execFileSync('git', ['config', 'user.name', 'Test'], { cwd: repoDir });
      writeFileSync(join(repoDir, 'hello.txt'), 'line1\n', 'utf8');
      execFileSync('git', ['add', 'hello.txt'], { cwd: repoDir });
      execFileSync('git', ['commit', '-m', 'init'], { cwd: repoDir });
      writeFileSync(join(repoDir, 'hello.txt'), 'line1\nline2\n', 'utf8');

      vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
        ok: true,
        json: async () => ({ folder: repoDir, worktree: true }),
      }));
      const ctx = makeCtx({ currentConversation: 'local_wt_sess' });

      // Multi-arg flags (`--stat` + `HEAD`) would fail if joined into a single arg.
      expect(handleSlash('/diff --stat HEAD', ctx)).toBe(true);
      await vi.waitFor(() => {
        expect(ctx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('hello.txt'));
        expect(ctx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('1 file changed'));
      });
    } finally {
      rmSync(repoDir, { recursive: true, force: true });
    }
  });

  it('/attach without args prints usage', () => {
    const ctx = makeCtx();
    handleSlash('/attach', ctx);
    expect(ctx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('Usage'));
  });

  it('/attach without conversation sends lazy attach_session', () => {
    const send = vi.fn();
    const ctx = makeCtx({
      client: { send } as never,
      currentConversation: undefined,
    });
    handleSlash('/attach wechat default wxid_alice', ctx);
    expect(send).toHaveBeenCalledWith({
      action: 'attach_session',
      channel: 'wechat',
      account_id: 'default',
      peer: 'wxid_alice',
      session_id: '',
      peer_kind: 'direct',
      peer_id: 'wxid_alice',
    });
    expect(ctx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('materialize'));
  });

  it('/attach with conv sends attach_session', () => {
    const send = vi.fn();
    const ctx = makeCtx({
      client: { send } as never,
      currentConversation: 'local_abc',
    });
    handleSlash('/attach wechat default wxid_alice', ctx);
    expect(send).toHaveBeenCalledWith({
      action: 'attach_session',
      channel: 'wechat',
      account_id: 'default',
      peer: 'wxid_alice',
      session_id: 'local_abc',
      peer_kind: 'direct',
      peer_id: 'wxid_alice',
    });
  });

  it('unknown slash returns false (falls through to chat)', () => {
    expect(handleSlash('/totally-unknown', makeCtx())).toBe(false);
  });

  it('aliases /q → /quit', () => {
    const ctx = makeCtx();
    handleSlash('/q', ctx);
    expect(ctx.exit).toHaveBeenCalled();
  });

  it('aliases /h → /help', () => {
    const ctx = makeCtx();
    handleSlash('/h', ctx);
    expect(ctx.pushSystem).toHaveBeenCalled();
  });

  it('aliases /m → /model picker', () => {
    const ctx = makeCtx();
    handleSlash('/m', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('model');
  });

  it('/bell toggles', () => {
    const ctx = makeCtx();
    handleSlash('/bell', ctx);
    expect(ctx.toggleBell).toHaveBeenCalled();
  });

  it('/welcome calls showWelcome', () => {
    const ctx = makeCtx();
    handleSlash('/welcome', ctx);
    expect(ctx.showWelcome).toHaveBeenCalled();
  });

  it('/agent inspect calls showAgentInfo', () => {
    const ctx = makeCtx();
    handleSlash('/agent inspect', ctx);
    expect(ctx.showAgentInfo).toHaveBeenCalled();
  });

  it('/theme with no arg opens theme picker', () => {
    const ctx = makeCtx();
    handleSlash('/theme', ctx);
    expect(ctx.openPicker).toHaveBeenCalledWith('theme');
  });

  it('/theme <name> calls setTheme and reports result', () => {
    const setTheme = vi.fn(() => true);
    const ctx = makeCtx({ setTheme });
    handleSlash('/theme light', ctx);
    expect(setTheme).toHaveBeenCalledWith('light');
    expect(ctx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('Theme set to light'));
  });

  it('/theme auto is accepted (system-detect)', () => {
    const setTheme = vi.fn(() => true);
    const ctx = makeCtx({ setTheme });
    handleSlash('/theme auto', ctx);
    expect(setTheme).toHaveBeenCalledWith('auto');
  });

  it('/theme <bogus> reports unknown', () => {
    const setTheme = vi.fn(() => false);
    const ctx = makeCtx({ setTheme });
    handleSlash('/theme bogus', ctx);
    expect(ctx.pushSystem).toHaveBeenCalledWith(expect.stringContaining('Unknown theme'));
  });

  it('/compact requires an active conversation', () => {
    const send = vi.fn();
    const ctx = makeCtx({ client: { send } as never });

    expect(handleSlash('/compact', ctx)).toBe(true);
    expect(send).not.toHaveBeenCalled();
    expect(ctx.pushSystem).toHaveBeenCalledWith('No active session to compact.');
  });

  it('/compact sends the existing compact action for the active conversation', () => {
    const send = vi.fn();
    const ctx = makeCtx({
      client: { send } as never,
      currentConversation: 'session-123',
    });

    expect(handleSlash('/compact', ctx)).toBe(true);
    expect(send).toHaveBeenCalledWith({ action: 'compact', session_id: 'session-123' });
  });

  it('/init asks the agent to read the project and write its AGENTS.md', () => {
    const submitChat = vi.fn();
    const ctx = makeCtx({ submitChat });

    expect(handleSlash('/init', ctx)).toBe(true);

    expect(submitChat).toHaveBeenCalledWith(INIT_PROMPT);
    expect(INIT_PROMPT).toContain('AGENTS.md');
    expect(INIT_PROMPT).not.toMatch(/SOUL\.md|USER\.md/);
  });

  it('/doctor renders the backend health report', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        results: [
          { ok: true, label: 'Python', detail: '3.12' },
          { ok: false, label: 'MCP', detail: 'unavailable' },
        ],
        all_ok: false,
      }),
    });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    expect(handleSlash('/doctor', ctx)).toBe(true);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith('http://backend.test/api/doctor', expect.anything());
      expect(ctx.pushSystem).toHaveBeenCalledWith(
        'Doctor report\n\n✓ Python - 3.12\n✗ MCP - unavailable\n\nSome checks failed.',
      );
    });
  });

  it('/doctor reports HTTP and network failures', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 503 }));
    const httpCtx = makeCtx();

    handleSlash('/doctor', httpCtx);
    await vi.waitFor(() => {
      expect(httpCtx.pushSystem).toHaveBeenCalledWith('Doctor check failed: HTTP 503');
    });

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('connection refused')));
    const networkCtx = makeCtx();
    handleSlash('/doctor', networkCtx);
    await vi.waitFor(() => {
      expect(networkCtx.pushSystem).toHaveBeenCalledWith('Doctor check failed: connection refused');
    });
  });

  it('/mcp lists server status without arguments', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        servers: [{ name: 'filesystem', enabled: true, ready: true, error: null, tool_count: 2 }],
      }),
    });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    expect(handleSlash('/mcp', ctx)).toBe(true);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith('http://backend.test/api/mcp/servers', expect.anything());
      expect(ctx.pushSystem).toHaveBeenCalledWith('MCP servers:\n✓ filesystem — ready (2 tools)');
    });
  });

  it('/mcp reports list HTTP errors and show network errors', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 503 }));
    const listCtx = makeCtx();

    handleSlash('/mcp', listCtx);
    await vi.waitFor(() => {
      expect(listCtx.pushSystem).toHaveBeenCalledWith('MCP list failed: HTTP 503');
    });

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('connection refused')));
    const showCtx = makeCtx();
    handleSlash('/mcp show filesystem', showCtx);
    await vi.waitFor(() => {
      expect(showCtx.pushSystem).toHaveBeenCalledWith(
        'MCP show failed: connection refused',
      );
    });
  });

  it.each(['show', 'restart', 'enable', 'disable'])('/mcp %s requires a server name', (verb) => {
    const ctx = makeCtx();

    handleSlash(`/mcp ${verb}`, ctx);

    expect(ctx.pushSystem).toHaveBeenCalledWith(`Usage: /mcp ${verb} <name>`);
  });

  it('/mcp says why a server is not connected', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ servers: [{
      name: 'remote', enabled: true, ready: false, error: 'mcp_server_unavailable', tool_count: 0,
      error_detail: 'HTTP 503 Service Unavailable (https://mcp.example)',
    }] }) }));
    const ctx = makeCtx();
    handleSlash('/mcp', ctx);
    await vi.waitFor(() => expect(ctx.pushSystem).toHaveBeenCalledWith(
      expect.stringContaining('HTTP 503 Service Unavailable (https://mcp.example)')));
  });

  it('/mcp reports an empty server list', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ servers: [] }),
    }));
    const ctx = makeCtx();

    handleSlash('/mcp', ctx);

    await vi.waitFor(() => {
      expect(ctx.pushSystem).toHaveBeenCalledWith('MCP servers: none configured. /mcp connect lists services to connect.');
    });
  });

  it('/mcp show renders one server and its tools', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        name: 'filesystem', enabled: true, ready: true, error: null, tool_count: 2,
        tools: ['read_file', 'write_file'],
      }),
    }));
    const ctx = makeCtx();

    handleSlash('/mcp show filesystem', ctx);

    await vi.waitFor(() => {
      expect(ctx.pushSystem).toHaveBeenCalledWith(
        'MCP server: filesystem\nstate: ready\ntools: read_file, write_file',
      );
    });
  });

  it('/mcp show URL-encodes the server name', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        name: 'repo/fs', enabled: true, ready: true, error: null, tool_count: 0,
      }),
    });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash('/mcp show repo/fs', ctx);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith('http://backend.test/api/mcp/servers/repo%2Ffs', expect.anything());
    });
  });

  it.each([
    ['restart', 'restarted: ready, 3 tools'],
    ['enable', 'enabled: ready, 3 tools'],
    ['disable', 'disabled'],
  ])('/mcp %s invokes the server action', async (action, result) => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ enabled: true, ready: true, error: null, tool_count: 3 }) });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash(`/mcp ${action} filesystem`, ctx);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        `http://backend.test/api/mcp/servers/filesystem/${action}`,
        expect.objectContaining({ method: 'POST' }),
      );
      expect(ctx.pushSystem).toHaveBeenCalledWith(`MCP server filesystem ${result}.`);
    });
  });

  it('/mcp add posts a local server configuration', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash('/mcp add demo "C:\\Program Files\\node.exe" server.js --env TOKEN=abc --timeout 45', ctx);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        'http://backend.test/api/mcp/servers',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({
            name: 'demo',
            type: 'local',
            command: ['C:\\Program Files\\node.exe', 'server.js'],
            env: { TOKEN: 'abc' },
            enabled: true,
            timeout_seconds: 45,
          }),
        }),
      );
    });
  });

  it('/mcp edit changes one field, and the kind of a remote server stays', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();
    handleSlash('/mcp edit demo tool-timeout 900', ctx);
    handleSlash('/mcp edit demo url https://mcp.example/mcp', ctx);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body))).toEqual([
      { tool_timeout_seconds: 900 }, { url: 'https://mcp.example/mcp' }]);
    handleSlash('/mcp edit demo idle-minutes 5', ctx);
    handleSlash('/mcp edit demo keep-running on', ctx);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
    expect(fetchMock.mock.calls.slice(2).map(([, init]) => JSON.parse(init.body))).toEqual([
      { idle_minutes: 5 }, { keep_running: true }]);
    handleSlash('/mcp edit demo idle-minutes default', ctx);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    expect(JSON.parse(fetchMock.mock.calls[4]![1].body)).toEqual({ idle_minutes: null });
    fetchMock.mockClear();
    handleSlash('/mcp edit demo idle-minutes 0', ctx);
    expect(ctx.pushSystem).toHaveBeenLastCalledWith('Invalid MCP edit field/value: idle-minutes 0');
    handleSlash('/mcp edit demo tool-timeout soon', ctx);
    expect(ctx.pushSystem).toHaveBeenLastCalledWith('Invalid MCP edit field/value: tool-timeout soon');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('/mcp edit limits a server to a project found by its name or folder, and sets its own folder', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchMock);
    const listeners = new Set<(frame: object) => void>();
    const client = {
      getState: () => 'connected', onState: () => () => {}, on: (listener: (frame: object) => void) => { listeners.add(listener); return () => listeners.delete(listener); },
      sendNow: (command: { request_id: string }) => {
        const projects = [{ id: 'p1', name: 'My Site', path: originalCwd }, { id: 'p2', name: 'Other', path: null }];
        queueMicrotask(() => { for (const one of listeners) one({ type: 'projects_list', data: { request_id: command.request_id, projects } }); });
        return true;
      },
    };
    const ctx = makeCtx({ client: client as never });
    const bodies = () => fetchMock.mock.calls.filter(([, init]) => init?.method === 'PATCH').map(([, init]) => JSON.parse(init.body));
    handleSlash('/mcp edit demo project My Site', ctx);
    await vi.waitFor(() => expect(bodies()).toEqual([{ projects: ['p1'] }]));
    handleSlash('/mcp edit demo project .', ctx);
    handleSlash('/mcp edit demo project all', ctx);
    await vi.waitFor(() => expect(bodies()).toHaveLength(3));
    expect(bodies()).toContainEqual({ projects: [] });
    expect(bodies().filter((body) => body.projects[0] === 'p1')).toHaveLength(2);
    handleSlash('/mcp edit demo project nowhere', ctx);
    await vi.waitFor(() => expect(ctx.pushSystem).toHaveBeenCalledWith("MCP edit failed for demo: 'nowhere' is no project here. /project lists them."));
    handleSlash('/mcp edit demo cwd .', ctx);
    handleSlash('/mcp edit demo cwd default', ctx);
    await vi.waitFor(() => expect(bodies().slice(3)).toEqual([{ cwd: originalCwd }, { cwd: '' }]));
  });

  it('/mcp remove deletes the named server', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash('/mcp rm demo', ctx);
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        'http://backend.test/api/mcp/servers/demo',
        expect.objectContaining({ method: 'DELETE' }),
      );
    });
  });

  const styleRow = {
    settings: [
      {
        key: 'agent.output_style',
        value: 'default',
        choices: ['default', 'concise', 'direct'],
      },
    ],
  };

  it('/style lists styles and marks the active one', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => styleRow });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    expect(handleSlash('/style', ctx)).toBe(true);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith('http://backend.test/api/settings', expect.anything());
      expect(ctx.pushSystem).toHaveBeenCalledWith(
        'Output style (how replies are written):\n● default\n○ concise\n○ direct\n\nSwitch with /style <name>.',
      );
    });
  });

  it('/style <name> posts the new style', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => styleRow });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash('/style concise', ctx);

    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledWith(
        'http://backend.test/api/settings',
        expect.objectContaining({
          method: 'POST',
          body: JSON.stringify({ key: 'agent.output_style', value: 'concise' }),
        }),
      );
      expect(ctx.pushSystem).toHaveBeenCalledWith(
        'Output style set to concise. Applies from the next turn.',
      );
    });
  });

  it('/style rejects an unknown name without posting', async () => {
    vi.stubEnv('OPENPROGRAM_BACKEND_URL', 'http://backend.test');
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => styleRow });
    vi.stubGlobal('fetch', fetchMock);
    const ctx = makeCtx();

    handleSlash('/style nope', ctx);

    await vi.waitFor(() => {
      expect(ctx.pushSystem).toHaveBeenCalledWith(
        "Unknown style 'nope'. Available: default, concise, direct",
      );
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('/context', () => {
  it('lists the Web panel categories against the window', () => {
    const text = contextBreakdownText({
      total_used: 12_000, window: 200_000, model: 'm',
      system_prompt: 3_000, skills: 1_000, tools_schema: 4_000, mcp_tools: 1_000,
      memory: 0, messages: 3_000, unclassified: 0,
    });
    expect(text.split('\n')[0]).toBe('Context: 12,000 of 200,000 tokens 6.0% · m');
    expect(text.split('\n')[1]).toMatch(/^\s+\[[█▓▒▪·░]{32}\]$/);
    expect(text).toMatch(/System prompt\s+4,000 2\.0%\s+[█░]{10}/);
    expect(text).toMatch(/Tools\s+5,000 2\.5%/);
    expect(text).toMatch(/Conversation\s+3,000 1\.5%/);
    expect(text).not.toMatch(/Memory|Unclassified/);
  });

  it('reads the breakdown over HTTP instead of a WebSocket action nobody answers', () => {
    const ctx = makeCtx({ currentConversation: undefined } as never);
    handleSlash('/context', ctx);
    expect(ctx.pushSystem).toHaveBeenCalledWith('No conversation yet: the context is empty.');
    expect((ctx.client as any).send).not.toHaveBeenCalled();
  });
});
