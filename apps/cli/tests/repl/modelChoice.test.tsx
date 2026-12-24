/** /model: Auto, every enabled model, and the models of another agent. */
import { describe, expect, it } from 'vitest';
import { KEYS } from '../keyHarness.js';
import { namedModel } from '../../src/screens/repl/panels/ModelPanel.js';
import { workerRoutes } from '../workerRoutes.js';
import { interactive, output, screen, temporaryState } from './interactiveClient.js';

temporaryState();

const rows = [
  { provider: 'anthropic', id: 'claude-x', name: 'Claude X', provider_label: 'Anthropic' },
  { provider: 'openai', id: 'gpt-y', name: 'GPT Y', provider_label: 'OpenAI' },
  { provider: 'relay', id: 'gpt-y', name: 'GPT Y', provider_label: 'Relay' },
];

describe('/model', () => {
  it('offers Auto and the models of all providers, and sends the provider with the model', async () => {
    workerRoutes({
      'GET /api/models/enabled': { models: rows },
      'GET /api/agent_settings': { chat: { provider: 'openai', model: 'gpt-y', harness: null } },
    });
    const { view, messages, sendText, emit } = interactive();
    try {
      emit({ type: 'provider_changed', data: {} });
      await view.settle();
      await sendText('/model');
      await view.settle();
      expect(screen(view)).toMatch(/Auto.*Anthropic.*Claude X.*OpenAI.*● GPT Y.*current/);
      await view.type(KEYS.enter);
      expect(messages('switch_model')).toEqual([{ action: 'switch_model', provider: 'auto', model: 'auto', session_id: 'selected' }]);
      emit({ type: 'model_switched', data: { provider: 'auto', model: 'auto' } });
      await view.settle();
      expect(output(view)).toContain('Switched to Auto');
      await sendText('/model claude-x');
      await view.settle();
      expect(messages('switch_model')[1]).toMatchObject({ provider: 'anthropic', model: 'claude-x' });
      await sendText('/model no-such');
      await view.settle();
      expect(output(view)).toContain('no-such is not among the enabled models');
    } finally { view.unmount(); }
  });

  it('says what to do when no model is enabled, and why a read failed', async () => {
    const worker = workerRoutes({ 'GET /api/models/enabled': { models: [] } });
    const { view, sendText } = interactive();
    try {
      await sendText('/model');
      await view.settle();
      expect(screen(view)).toMatch(/No model is enabled\..*\/login <provider>/);
      await view.type(KEYS.enter);
      worker.answers['GET /api/models/enabled'] = { status: 500, error: 'catalog unreadable' };
      await sendText('/model');
      await view.settle();
      expect(screen(view)).toContain('Not read: catalog unreadable');
    } finally { view.unmount(); }
  });

  it('shows Auto in the bar, and not the model that answered last', async () => {
    workerRoutes({});
    const { view, emit } = interactive('selected', { loaded: false });
    try {
      emit({ type: 'session_loaded', data: {
        id: 'selected', active_branch_id: null, messages: [], run_active: false, run_seq: 0,
        provider_info: { model: 'gpt-y' }, agent_settings: { chat: { provider: 'auto', model: 'auto' } },
      } });
      await view.settle();
      expect(screen(view)).toMatch(/Auto/);
      expect(screen(view)).not.toContain('gpt-y');
    } finally { view.unmount(); }
  });
});

it.each([
  ['auto', {}, { provider: 'auto', model: 'auto' }],
  ['relay/gpt-y', {}, { provider: 'relay', model: 'gpt-y' }],
  ['relay:gpt-y', {}, { provider: 'relay', model: 'gpt-y' }],
  ['gpt y', { provider: 'openai' }, { provider: 'openai', model: 'gpt-y' }],
  ['gpt-y', {}, { error: expect.stringContaining('openai/gpt-y, relay/gpt-y') }],
  ['auto', { harness: 'codex' }, { error: expect.stringContaining('not offered') }],
])('%s with %o', (text, now, expected) => {
  expect(namedModel(text, rows, now)).toEqual(expected);
});
