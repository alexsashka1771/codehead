import { act, type ComponentProps } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { CapabilitiesResponse, LiveStartView, StartRun } from '../../../../packages/contracts';
import { RunPanel } from '../features/RunPanel';
import { makeSnapshot } from './fixtures';
import { mountHook } from './hookHarness';
import { useWorkspace } from './useWorkspace';

const offer: LiveStartView = {
  configuration_id: 'a'.repeat(64),
  provider: 'openai', model: 'gpt-fixture', price_version: 'fixture-v1',
  limits: { max_tokens: 32_000, max_cost_usd: 1.25, max_duration_seconds: 901, max_llm_calls: 24 },
};
const { project, run } = makeSnapshot();

function renderPanel(props: Partial<ComponentProps<typeof RunPanel>> = {}) {
  return renderToStaticMarkup(<RunPanel run={null} runs={[]} snapshot={null} loading={false} pending={null}
    hasProject connected={false} usage={null} testAvailable
    onSelectRun={() => {}} onStart={() => {}} onStartTest={() => {}} onCommand={() => {}} {...props} />);
}

function liveButton(markup: string) {
  return markup.match(/<button\b[^>]*class="button primary"[^>]*>/)?.[0];
}

function interceptStart(capabilities: CapabilitiesResponse, failedRequests = 0) {
  const requests: { key: string | null; body: StartRun }[] = [];
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    if (path === '/api/projects') return Response.json([project]);
    if (path === '/api/capabilities') return Response.json(capabilities);
    if (path === '/api/session') return Response.json({ command_token: 'test-token' });
    if (path !== `/api/projects/${project.id}/runs`) throw new Error(`Unexpected request ${path}`);
    if (options.method !== 'POST') return Response.json([]);
    const body: StartRun = JSON.parse(String(options.body));
    requests.push({ key: new Headers(options.headers).get('Idempotency-Key'), body });
    if (requests.length <= failedRequests) throw new TypeError('Network error');
    return Response.json({ ...run, ...body });
  });
  return requests;
}

function liveCapabilities(live_start: LiveStartView | null): CapabilitiesResponse {
  return { roles: [], capabilities: [{ id: 'live_generation', status: 'available', reason: null }], live_start };
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('window', { location: { href: `http://localhost/?project=${project.id}` },
    history: { replaceState() {} }, addEventListener() {}, removeEventListener() {} });
  vi.stubGlobal('localStorage', { getItem: () => null, setItem() {} });
});
afterEach(() => { vi.unstubAllGlobals(); });

describe('Live start', () => {
  it('shows the proposed model and budget before an explicit Live start', () => {
    const markup = renderPanel({ liveStart: offer });
    expect(liveButton(markup)).toBeDefined();
    expect(liveButton(markup)).not.toContain('disabled');
    expect(markup).toContain(offer.model);
    expect(markup).toContain(offer.limits.max_tokens!.toLocaleString('ru-RU'));
    expect(markup).toContain('$1.25');
    expect(markup).toContain('901 с');
  });

  it('keeps the start guards even when a Live offer is available', () => {
    for (const props of [{ hasProject: false }, { loading: true }, { pending: 'start-test' }, { run, runs: [run] }]) {
      expect(liveButton(renderPanel({ liveStart: offer, ...props }))).toContain('disabled');
    }
  });

  it('shows the server reason when Live is unavailable', () => {
    const markup = renderPanel({ liveReason: 'Ожидается worker с настройками Live.' });
    expect(liveButton(markup)).toContain('disabled');
    expect(markup).toContain('Ожидается worker с настройками Live.');
  });

  it('does not treat an old Live run as using the proposed profile', () => {
    const markup = renderPanel({ liveStart: offer, run, runs: [run] });
    expect(markup).toContain('LIVE · без профиля');
  });

  it('uses the offered limits and keys retries to the specific Live profile', async () => {
    const capabilities = liveCapabilities(offer);
    const requests = interceptStart(capabilities, 2);
    const hook = await mountHook(useWorkspace);
    try {
      expect(requests).toEqual([]);
      await act(() => hook.value.start('live'));
      expect(hook.value.actionError).toBeTruthy();
      const next = { ...offer, configuration_id: 'b'.repeat(64) };
      capabilities.live_start = next;
      await act(() => { hook.value.refresh(); });
      await act(() => hook.value.start('live'));
      await act(() => hook.value.start('live'));
      expect(requests).toHaveLength(3);
      expect(requests[0].body).toEqual({ mode: 'live', workflow_version: 'clinic-v4', test_scenario: 'standard',
        live_profile: offer.configuration_id, limits: offer.limits });
      expect(requests[1].body).toEqual({ ...requests[0].body, live_profile: next.configuration_id });
      expect(requests[0].key).toBeTruthy();
      expect(requests[1].key).not.toBe(requests[0].key);
      expect(requests[2]).toEqual(requests[1]);
      expect(hook.value.run?.live_profile).toBe(next.configuration_id);
    } finally { await hook.unmount(); }
  });

  it('does not submit a Live run with a missing or disabled offer', async () => {
    const capabilities = liveCapabilities(null);
    const requests = interceptStart(capabilities);
    const hook = await mountHook(useWorkspace);
    try {
      await act(() => hook.value.start('live'));
      capabilities.live_start = offer;
      capabilities.capabilities[0].status = 'disabled';
      await act(() => { hook.value.refresh(); });
      await act(() => hook.value.start('live'));
      expect(requests).toEqual([]);
    } finally { await hook.unmount(); }
  });

  it('keeps a test retry on the selected scenario with test limits', async () => {
    const requests = interceptStart(liveCapabilities(offer), 1);
    const hook = await mountHook(useWorkspace);
    try {
      await act(() => hook.value.start('test', 'repair_success'));
      await act(() => hook.value.start('test', 'repair_success'));
      expect(requests).toHaveLength(2);
      expect(requests[0].body).toMatchObject({ mode: 'test', test_scenario: 'repair_success',
        limits: { max_tokens: null, max_cost_usd: null, max_duration_seconds: 1800 } });
      expect(requests[0].body).not.toHaveProperty('live_profile');
      expect(requests[0].key).toBeTruthy();
      expect(requests[1]).toEqual(requests[0]);
    } finally { await hook.unmount(); }
  });
});
