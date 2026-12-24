/** The Worker's HTTP answers for a test: `METHOD /path` (without the query) and its body. */
import { vi } from 'vitest';

type Answer = object | ((body: any, url: URL) => object);
export interface Asked { route: string; query: Record<string, string>; body: any }

/** `status` in an answer is its HTTP status. An address that is not named answers 404. */
export function workerRoutes(answers: Record<string, Answer>) {
  const asked: Asked[] = [];
  vi.stubGlobal('fetch', vi.fn(async (address: string | URL, init: RequestInit = {}) => {
    const url = new URL(String(address));
    const route = `${init.method ?? 'GET'} ${url.pathname}`;
    const body = init.body ? JSON.parse(String(init.body)) : undefined;
    asked.push({ route, query: Object.fromEntries(url.searchParams), body });
    const answer = answers[route];
    if (!answer) return new Response('{}', { status: 404 });
    const { status = 200, ...reply } = (typeof answer === 'function' ? answer(body, url) : answer) as { status?: number };
    return new Response(JSON.stringify(reply), { status });
  }));
  return { answers, asked, of: (route: string) => asked.filter((one) => one.route === route) };
}
