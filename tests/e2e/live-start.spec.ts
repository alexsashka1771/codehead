import { randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';
import type { CapabilitiesResponse, LiveStartView } from '../../packages/contracts';
import { commandHeaders, openProjectControls } from './helpers';

test('shows the configured Live budget and submits the displayed profile only on Start', async ({ page, request }) => {
  const created = await request.post('/api/projects', {
    headers: { ...await commandHeaders(request), 'Idempotency-Key': randomUUID() },
    data: { name: 'Live start contract', description: 'Manage a synthetic appointments schedule.' },
  });
  expect(created.status()).toBe(201);
  const { id } = await created.json();
  const profile: LiveStartView = {
    configuration_id: 'a'.repeat(64),
    provider: 'openai',
    model: 'fixture-model',
    price_version: 'fixture-rates-v1',
    limits: { max_tokens: 15000, max_cost_usd: 0.75, max_duration_seconds: 600 },
  };
  await page.route('**/api/capabilities', async route => {
    const upstream = await route.fetch();
    const capabilities: CapabilitiesResponse = await upstream.json();
    await route.fulfill({
      response: upstream,
      json: {
        ...capabilities,
        live_start: profile,
        capabilities: capabilities.capabilities.map(capability =>
          capability.id === 'live_generation' ? { ...capability, status: 'available', reason: null } : capability,
        ),
      },
    });
  });
  const starts: unknown[] = [];
  await page.route(`**/api/projects/${id}/runs`, async route => {
    if (route.request().method() !== 'POST') return route.continue();
    starts.push(route.request().postDataJSON());
    await route.fulfill({
      status: 503,
      json: { code: 'live_unavailable', message: 'Ожидается worker с настройками Live.', correlation_id: 'test', retriable: true },
    });
  });

  await page.goto(`/?project=${id}`);
  await openProjectControls(page);
  const button = page.getByRole('button', { name: 'Запустить', exact: true });
  await expect(button).toBeEnabled();
  await expect(button).toHaveAccessibleDescription(/OpenAI.*fixture-model.*15.000.*\$0\.75.*600 с/);
  expect(starts).toEqual([]);
  await button.click();
  await expect(page.getByRole('alert').filter({ hasText: 'Ожидается worker с настройками Live.' })).toBeVisible();
  expect(starts).toEqual([expect.objectContaining({
    mode: 'live',
    live_profile: profile.configuration_id,
    limits: profile.limits,
  })]);
});
