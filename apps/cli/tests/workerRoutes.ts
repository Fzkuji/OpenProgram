/** The Worker's HTTP answers for a test: `METHOD /path` (without the query) and its body. */
import { EventEmitter } from 'node:events';
import http from 'node:http';
import { onTestFinished, vi } from 'vitest';

type Answer = object | ((body: any, url: URL) => object);
export interface Asked { route: string; query: Record<string, string>; body: any }

/** Inside a test or `beforeEach`: a request that may take longer than `fetch` waits is answered by the stubbed `fetch` too. */
export function longThroughFetch(): void {
  const request = vi.spyOn(http, 'request').mockImplementation(((address: string, init: RequestInit, answered: (answer: object) => void) => {
    const sent = new EventEmitter() as EventEmitter & { end: (body?: string) => void };
    sent.end = (body) => void fetch(address, { ...init, body }).then(async (answer) => {
      const incoming = Object.assign(new EventEmitter(), { statusCode: answer.status ?? (answer.ok ? 200 : 500) });
      const read = Buffer.from(JSON.stringify(await answer.json()));
      answered(incoming);
      incoming.emit('data', read);
      incoming.emit('end');
    }).catch((error) => sent.emit('error', error));
    return sent;
  }) as unknown as typeof http.request);
  onTestFinished(() => request.mockRestore());
}

/** A number as `status` in an answer is its HTTP status. An address that is not named answers 404. For use inside a test. */
export function workerRoutes(answers: Record<string, Answer>) {
  const asked: Asked[] = [];
  vi.stubGlobal('fetch', vi.fn(async (address: string | URL, init: RequestInit = {}) => {
    const url = new URL(String(address));
    const route = `${init.method ?? 'GET'} ${url.pathname}`;
    const body = init.body ? JSON.parse(String(init.body)) : undefined;
    asked.push({ route, query: Object.fromEntries(url.searchParams), body });
    const answer = answers[route];
    if (!answer) return new Response('{}', { status: 404 });
    const said = typeof answer === 'function' ? answer(body, url) : answer;
    if (said instanceof Response) return said;
    const { status, ...reply } = said as { status?: number | string };
    return typeof status === 'number' ? new Response(JSON.stringify(reply), { status }) : new Response(JSON.stringify({ status, ...reply }));
  }));
  longThroughFetch();
  return { answers, asked, of: (route: string) => asked.filter((one) => one.route === route) };
}
