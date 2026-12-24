import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { renderWithUpdates } from '../renderToFrame.js';
import { ResearchStatus, type ResearchSnapshot } from '../../src/components/ResearchStatus.js';
import { Box, Text } from '../../src/runtime/index';
import type { BackendClient, ConnectionState, WsEnvelope } from '../../src/ws/client.js';

const mounted: Array<() => void> = [];
afterEach(() => { mounted.splice(0).forEach((close) => close()); vi.restoreAllMocks(); });

const research = (given: Partial<ResearchSnapshot> = {}): ResearchSnapshot => ({
  id: 'r1', title: 'Trams in the city', status: 'planned', revision: 1, plan: { questions: ['How many trams?', 'Since when?'] },
  limits: { minutes: 30, cost_usd: 5, sources: 60 }, spent: { seconds: 130, cost_usd: 0.4, cost_known: true },
  active_since: null, search_count: 2, source_count: 3, activity: null, ...given,
});

function mount(first: ResearchSnapshot | null) {
  const frames = new Set<(frame: WsEnvelope) => void>();
  const client = {
    getState: () => 'connected',
    on: (fn: (frame: WsEnvelope) => void) => { frames.add(fn); return () => frames.delete(fn); },
    onState: (_: (state: ConnectionState) => void) => () => {},
  } as unknown as BackendClient;
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ items: first ? [first] : [] })));
  const view = renderWithUpdates(
    <Box flexDirection="column"><ResearchStatus client={client} sessionId="s1" /><Text>Prompt remains available</Text></Box>);
  mounted.push(view.unmount);
  return {
    update: (next: ResearchSnapshot, sessionId = 's1') => frames.forEach((fn) => fn(
      { type: 'research_update', data: { session_id: sessionId, research: next } } as unknown as WsEnvelope)),
    text: () => {
      view.repaint();
      return (view.lastFrame() ?? '').replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '');
    },
  };
}

describe('TUI research status', () => {
  it('shows the plan that waits, with the commands that start and change it', async () => {
    const view = mount(research());
    await vi.waitFor(() => expect(view.text()).toContain('2. Since when?'));
    expect(view.text()).toContain('the plan waits for you');
    expect(view.text()).toContain('/research start');
  });

  it('follows the work against its limits and ignores older states and other conversations', async () => {
    const view = mount(null);
    await new Promise((done) => setTimeout(done, 20));
    expect(view.text().trim()).toBe('Prompt remains available');
    view.update(research({
      status: 'researching', revision: 5, active_since: Date.now() / 1000, activity: { kind: 'search', text: 'trams 2025' }, missing: 'read',
    }));
    await vi.waitFor(() => expect(view.text()).toContain('Searching: trams 2025'));
    expect(view.text()).toContain('2 searches · 3/60 sources · 2/30 min · $0.40/5');
    expect(view.text()).toContain('/research finish');
    expect(view.text()).toContain('No web fetch');
    view.update(research({ revision: 4, title: 'older' }));
    view.update(research({ revision: 9, title: 'elsewhere' }), 's2');
    await new Promise((done) => setTimeout(done, 20));
    expect(view.text()).toContain('Trams in the city');
  });

  it('keeps the present research when an earlier one is changed or deleted', async () => {
    const view = mount(research({ created_at: 20 }));
    await vi.waitFor(() => expect(view.text()).toContain('Trams in the city'));
    view.update(research({ id: 'r0', created_at: 10, title: 'Earlier', revision: 9 }));
    view.update(research({ id: 'r0', created_at: 10, revision: 10, deleted: true }));
    await new Promise((done) => setTimeout(done, 20));
    expect(view.text()).toContain('Trams in the city');
    view.update(research({ id: 'r2', created_at: 30, title: 'Buses', revision: 1 }));
    await vi.waitFor(() => expect(view.text()).toContain('Buses'));
  });

  it('names the reason of a stop, and the report only when it was written while the conversation was open', async () => {
    const view = mount(research({ status: 'done', revision: 3 }));
    await new Promise((done) => setTimeout(done, 20));
    expect(view.text()).not.toContain('Trams');
    view.update(research({ status: 'writing', revision: 4 }));
    view.update(research({ status: 'stopped', reason: 'restart', revision: 5 }));
    await vi.waitFor(() => expect(view.text()).toContain('OpenProgram ended meanwhile'));
    view.update(research({ status: 'done', revision: 6 }));
    await vi.waitFor(() => expect(view.text()).toContain('/research report FILE.docx'));
  });
});
