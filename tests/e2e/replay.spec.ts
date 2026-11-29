import { createHash, randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { expect, test, type APIRequestContext } from '@playwright/test';
import fc from 'fast-check';
import type { ArtifactContent, DomainEvent, EventsPage, PreviewSessionView, ProjectView, RunView, Snapshot } from '../../packages/contracts';
import { normalizeSnapshot, projectHistory } from '../../apps/frontend/src/state/projection';
import { cancelOpenRuns, commandHeaders, createRun, openProjectControls, waitForSceneReady } from './helpers';

async function snapshot(request: APIRequestContext, runId: string, recording = false): Promise<Snapshot> {
  const response = await request.get(`/api/runs/${runId}/snapshot${recording ? '?recording=true' : ''}`);
  expect(response.ok()).toBe(true);
  return response.json();
}

async function historyAt(request: APIRequestContext, target: Snapshot, limits: number[]): Promise<DomainEvent[]> {
  const events: DomainEvent[] = [];
  let pageIndex = 0;
  while (events.length < target.last_event_seq) {
    const page = await request.get(`/api/runs/${target.run.id}/events?after_seq=${events.length}&limit=${limits[pageIndex++ % limits.length]}`);
    expect(page.ok()).toBe(true);
    const data: EventsPage = await page.json();
    const prefix = data.events.filter(event => event.seq <= target.last_event_seq);
    expect(prefix.length).toBeGreaterThan(0);
    events.push(...prefix);
  }
  expect(normalizeSnapshot(projectHistory(events, target.last_event_seq))).toEqual(normalizeSnapshot(target));
  return events;
}

test('rejects active history and plays a cancelled recording without a worker', async ({ page, request }) => {
  const { project, run, headers } = await createRun(request);
  const url = `/?view=replay&project=${project.id}&run=${run.id}`;
  await page.goto(url);
  await expect(page.getByText('Replay', { exact: true })).toBeVisible();
  await expect(page.getByRole('alert')).toHaveText('Запись доступна после завершения запуска.');
  const cancelled = await request.post(`/api/runs/${run.id}/commands`, {
    headers: { ...headers, 'Idempotency-Key': randomUUID() }, data: { command: 'cancel' },
  });
  expect(cancelled.status()).toBe(200);
  await page.getByRole('button', { name: 'Повторить загрузку' }).click();
  await expect(page.getByRole('progressbar', { name: 'Позиция в журнале' })).toHaveAttribute('value', '1');
  await page.getByLabel('Скорость воспроизведения').selectOption('4');
  await page.getByRole('button', { name: 'Воспроизвести' }).click();
  await expect(page.getByText('Запись завершена', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'С начала' }).click();
  await expect(page.getByRole('progressbar', { name: 'Позиция в журнале' })).toHaveAttribute('value', '1');
  const saved = await snapshot(request, run.id, true);
  await page.route(url => url.pathname === `/api/runs/${run.id}/export`
    && url.searchParams.get('expected_seq') === String(saved.last_event_seq), route => route.fulfill({
      status: 409, json: { code: 'recording_changed', message: 'Журнал изменился. Загрузите запись заново.' },
    }));
  await page.getByRole('button', { name: 'Скачать запись', exact: true }).click();
  await expect(page.getByRole('alert')).toHaveText('Журнал изменился. Загрузите запись заново.');
  await page.getByRole('link', { name: 'Выйти из Replay' }).click();
  await expect(page).toHaveURL(new RegExp(`[?]project=${project.id}&run=${run.id}$`));
});

test('plays a full Clinic recording and exports its audit without executing another operation', async ({ page, request }, testInfo) => {
  test.skip(process.env.CODEHEAD_E2E_WITH_WORKER !== '1', 'Use --with-worker for a real Clinic recording.');
  test.setTimeout(390_000);
  const headers = await commandHeaders(request);
  await cancelOpenRuns(request, headers);
  const created = await request.post('/api/projects', {
    headers: { ...headers, 'Idempotency-Key': randomUUID() },
    data: { name: 'Clinic Demo · Запись', description: 'Проверка записи с синтетическими данными.' },
  });
  expect(created.status()).toBe(201);
  const project: ProjectView = await created.json();
  const started = await request.post(`/api/projects/${project.id}/runs`, {
    headers: { ...headers, 'Idempotency-Key': randomUUID() }, data: { mode: 'test', test_scenario: 'standard' },
  });
  expect(started.status()).toBe(201);
  const run: RunView = await started.json();
  await expect.poll(async () => (await snapshot(request, run.id)).decisions?.some(decision => decision.status === 'open'), { timeout: 40_000 }).toBe(true);
  const beforeDecision = await snapshot(request, run.id);
  const approval = beforeDecision.decisions!.find(decision => decision.kind === 'architecture_approval')!;
  const approvalKey = randomUUID();
  const approve = () => request.post(`/api/decisions/${approval.id}/resolve`, {
    headers: { ...headers, 'Idempotency-Key': approvalKey },
    data: { version: approval.version, choice: 'approve', comment: 'Сохранить исходный ход работы.' },
  });
  const accepted = await approve();
  expect(accepted.status()).toBe(200);
  const afterDecision = await snapshot(request, run.id);
  await expect.poll(async () => (await snapshot(request, run.id)).run.status,
    { timeout: 270_000, intervals: [500, 1000, 2000] }).toBe('succeeded');
  const delivered = await snapshot(request, run.id, true);
  expect(delivered.delivery?.status).toBe('ready');
  expect(delivered.usage?.request_count).toBe(7);
  const endpoint = `/api/runs/${run.id}/preview/commands`;
  const startKey = randomUUID();
  const startPreview = () => request.post(endpoint, {
    headers: { ...headers, 'Idempotency-Key': startKey },
    data: { command: 'start', package_id: delivered.delivery!.id, expected_version: 0 },
  });
  expect((await startPreview()).status()).toBe(202);
  await expect.poll(async () => (await snapshot(request, run.id, true)).preview_sessions?.at(-1)?.status, { timeout: 40_000 }).toBe('ready');
  const ready = await snapshot(request, run.id, true);
  const preview = ready.preview_sessions!.at(-1)!;
  const stopKey = randomUUID();
  const stopPreview = () => request.post(endpoint, {
    headers: { ...headers, 'Idempotency-Key': stopKey },
    data: { command: 'stop', package_id: delivered.delivery!.id, preview_session_id: preview.id, expected_version: preview.version },
  });
  const stopping = await stopPreview();
  expect(stopping.status()).toBe(202);
  const receipt: PreviewSessionView = await stopping.json();
  await expect.poll(async () => (await snapshot(request, run.id, true)).preview_sessions?.at(-1)?.status, { timeout: 30_000 }).toBe('stopped');
  const final = await snapshot(request, run.id, true);
  expect(final.artifacts.length).toBeGreaterThan(20);
  expect(final.tool_runs!.map(tool => tool.operation_id)).toEqual(expect.arrayContaining(['smoke_test', 'start_preview', 'stop_preview']));

  const captures = [beforeDecision, afterDecision, delivered, ready, final];
  for (const capture of captures) await historyAt(request, capture, [11]);
  const action = fc.constantFrom('approval', 'start', 'stop', 'read');
  await fc.assert(fc.asyncProperty(
    fc.array(action, { minLength: 2, maxLength: 5 }),
    fc.array(fc.integer({ min: 2, max: 31 }), { minLength: 1, maxLength: 4 }),
    fc.integer({ min: 0, max: captures.length - 1 }),
    async (actions, limits, capture) => {
      for (const item of actions) {
        if (item === 'approval') expect(await (await approve()).json()).toEqual(await accepted.json());
        if (item === 'start') expect((await startPreview()).status()).toBe(202);
        if (item === 'stop') expect(await (await stopPreview()).json()).toEqual(receipt);
        if (item === 'read') expect(await snapshot(request, run.id, true)).toEqual(final);
      }
      await historyAt(request, captures[capture], limits);
      expect(await snapshot(request, run.id, true)).toEqual(final);
    },
  ), { seed: 20261127, numRuns: 8 });

  await page.goto(`/?project=${project.id}&run=${run.id}`);
  await openProjectControls(page);
  const apiReads: string[] = [];
  const unwanted: string[] = [];
  const isReplayUrl = (url: string) => new URL(url).searchParams.get('view') === 'replay';
  page.on('request', req => {
    const url = new URL(req.url());
    if (!url.pathname.startsWith('/api/')) return;
    // The workspace can still send requests while navigation is pending.
    if (!isReplayUrl(req.headers().referer ?? req.frame().url())) return;
    apiReads.push(url.pathname + url.search);
    const recording = url.searchParams.get('recording') === 'true';
    if (req.method() !== 'GET' || !recording && !url.pathname.startsWith('/api/artifacts/') && !url.pathname.endsWith('/export')) {
      unwanted.push(`${req.method()} ${url.pathname}`);
    }
  });
  page.on('websocket', ws => {
    const path = new URL(ws.url()).pathname;
    if (path.startsWith('/api/') && isReplayUrl(page.url())) unwanted.push(`WS ${path}`);
  });
  await page.getByRole('link', { name: 'Открыть Replay' }).click();
  await expect(page.getByText('Replay', { exact: true })).toBeVisible();
  await expect(page.getByText(run.id.slice(0, 8), { exact: true })).toBeVisible();
  await expect(page.locator('.replay-record time')).toBeVisible();
  await waitForSceneReady(page);
  const progress = page.getByRole('progressbar', { name: 'Позиция в журнале' });
  await expect(progress).toHaveAttribute('value', '1');
  await page.getByRole('button', { name: 'Воспроизвести' }).click();
  await expect.poll(async () => Number(await progress.getAttribute('value'))).toBeGreaterThan(1);
  await page.getByRole('button', { name: 'Пауза', exact: true }).click();
  await expect(page.getByText('На паузе', { exact: true })).toBeVisible();
  await page.getByLabel('Скорость воспроизведения').selectOption('4');
  await page.getByRole('button', { name: 'Воспроизвести' }).click();
  await expect(page.getByText('Запись завершена', { exact: true })).toBeVisible({ timeout: 40_000 });
  await expect(progress).toHaveAttribute('value', String(final.last_event_seq));
  await expect(page.locator('.replay-usage')).toContainText('7');
  await page.screenshot({ path: testInfo.outputPath('replay-1366.png') });

  await page.getByRole('tab', { name: 'Preview', exact: true }).click();
  const panel = page.getByRole('tabpanel');
  await expect(panel).toContainText('Остановлен');
  await expect(panel.getByRole('button', { name: 'Запустить preview' })).toHaveCount(0);
  await expect(page.locator('iframe')).toHaveCount(0);
  const packageArtifact = final.artifacts.find(artifact => artifact.id === final.delivery!.deployment_package_artifact_id)!;
  const resource = page.waitForResponse(response => response.url().endsWith(`/api/artifacts/${packageArtifact.id}/content`));
  await panel.getByRole('button', { name: 'Пакет DevOps', exact: true }).click();
  const raw: ArtifactContent = await (await resource).json();
  expect(createHash('sha256').update(raw.content).digest('hex')).toBe(packageArtifact.content_hash);
  await expect(panel.locator('.artifact-content')).toContainText(final.delivery!.package_archive_hash!);

  await page.getByRole('tab', { name: 'Попытки ролей', exact: true }).click();
  const trace = page.waitForResponse(response => new URL(response.url()).searchParams.get('recording') === 'true' && new URL(response.url()).pathname.endsWith('/trace'));
  await panel.getByRole('button', { name: 'Открыть trace', exact: true }).first().click();
  expect((await trace).status()).toBe(200);
  await expect(panel.getByRole('heading', { name: 'Ответ до разбора' })).toBeVisible();
  const archive = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname.endsWith('/export') && url.searchParams.get('expected_seq') === String(final.last_event_seq);
  });
  const downloading = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Скачать запись', exact: true }).click();
  expect((await archive).status()).toBe(200);
  const downloaded = await downloading;
  expect(downloaded.suggestedFilename()).toBe(`codehead-run-${run.id}.zip`);
  expect((await readFile((await downloaded.path())!)).subarray(0, 4)).toEqual(Buffer.from([80, 75, 3, 4]));

  await page.setViewportSize({ width: 430, height: 932 });
  await page.addInitScript(() => {
    const getContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, type: string, ...args: unknown[]) {
      return type.includes('webgl') ? null : Reflect.apply(getContext, this, [type, ...args]);
    } as typeof getContext;
  });
  await page.reload();
  await expect(page.getByRole('heading', { name: '3D-сцена недоступна' })).toBeVisible();
  await expect(progress).toHaveAttribute('value', '1');
  const play = page.getByRole('button', { name: 'Воспроизвести' });
  await play.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('button', { name: 'Пауза', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'С начала' }).click();
  await expect(progress).toHaveAttribute('value', '1');
  await expect(page.getByText('Replay', { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath('replay-430.png'), fullPage: true });
  expect(apiReads.some(path => path.includes('/events?') && path.endsWith('recording=true'))).toBe(true);
  expect(unwanted).toEqual([]);
  expect(await snapshot(request, run.id, true)).toEqual(final);
});
