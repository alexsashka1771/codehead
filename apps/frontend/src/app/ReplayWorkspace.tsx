import { lazy, Suspense, useCallback, useEffect, useState } from 'react';
import { ArrowLeft, Bot, Download, Factory, History, Pause, Play, RotateCcw, Rows3, X } from 'lucide-react';
import type { Role } from '../../../../packages/contracts';
import { api, errorMessage } from './api';
import { AgentPanel, AgentStrip } from '../features/AgentPanel';
import { Inspector } from '../features/Inspector';
import { fallbackRoles, runLabels } from '../features/roles';
import { replaySpeeds, useRecording, useReplayPlayback, type Recording } from '../state/replay';
import { SceneBoundary, SceneFallback } from '../world/SceneFallback';

const FactoryScene = lazy(() => import('../world/FactoryScene'));
const recordedTime = new Intl.DateTimeFormat('ru-RU', { dateStyle: 'medium', timeStyle: 'short' });

function ReplayPlayer({ recording, night }: { recording: Recording; night: boolean }) {
  const playback = useReplayPlayback(recording);
  const { snapshot } = playback;
  const cursor = snapshot.last_event_seq;
  const [panel, setPanel] = useState<'role' | 'data' | null>(null);
  const [role, setRole] = useState<Role>('product_manager');
  const [focusRequest, setFocusRequest] = useState(0);
  const [toolRequest, setToolRequest] = useState<{ runId: string; id: string } | null>(null);
  const selectRole = useCallback((next: Role) => {
    setRole(next);
    setFocusRequest(value => value + 1);
    setPanel('role');
  }, []);
  const definition = fallbackRoles.find(item => item.role === role) ?? fallbackRoles[0];
  const usage = snapshot.usage;
  return <>
    <main className="factory-workspace replay-workspace" id="replay-factory" data-panel={panel ?? 'none'} aria-label="Запись фабрики">
      <div className="scene-area">
        <SceneBoundary><Suspense fallback={<SceneFallback loading />}>
          <FactoryScene roles={fallbackRoles} agents={snapshot.agents} selected={role} onSelect={selectRole} night={night} focusRequest={focusRequest} />
        </Suspense></SceneBoundary>
      </div>
      <div className="workspace-caption">
        <h1>{snapshot.project.name}</h1>
        <p>{snapshot.run.workflow_version} · {snapshot.run.mode === 'test' ? 'Тестовый источник' : 'Live'}</p>
        <div className="scene-status"><History size={13} aria-hidden="true" />{runLabels[snapshot.run.status]}</div>
      </div>
      <nav className="workspace-tools" aria-label="Панели записи">
        <button className={'tool-button' + (panel === 'role' ? ' active' : '')} type="button" aria-label="Карточка выбранной роли"
          aria-expanded={panel === 'role'} aria-controls="role-panel" onClick={() => setPanel(panel === 'role' ? null : 'role')}><Bot size={20} /></button>
        <button className={'tool-button' + (panel === 'data' ? ' active' : '')} type="button" aria-label="Данные запуска"
          aria-expanded={panel === 'data'} aria-controls="inspector-content" onClick={() => setPanel(panel === 'data' ? null : 'data')}><Rows3 size={20} /></button>
      </nav>
      <aside id="role-panel" className="role-inspector" aria-label="Карточка выбранной роли" hidden={panel !== 'role'}>
        <header className="panel-heading"><h2>Команда</h2><button type="button" className="icon-button" aria-label="Скрыть карточку роли"
          onClick={() => setPanel(null)}><X size={18} /></button></header>
        <div className="panel-body"><AgentPanel key={role} definition={definition} snapshot={snapshot} active={panel === 'role'}
          connected={false} pending={false} onSelectTool={id => { setToolRequest({ runId: snapshot.run.id, id }); setPanel('data'); }} /></div>
      </aside>
      <AgentStrip roles={fallbackRoles} agents={snapshot.agents} selected={role} onSelect={selectRole} hasRun />
      <Inspector snapshot={snapshot} events={recording.events.slice(0, cursor)} capabilities={null} loading={false}
        expanded={panel === 'data'} onExpandedChange={expanded => setPanel(expanded ? 'data' : null)} connected={false} pending={false}
        toolRequest={toolRequest} readOnly />
    </main>
    <footer className="replay-controls" id="replay-controls" aria-label="Воспроизведение записи" tabIndex={-1}>
      <div className="replay-actions">
        <button type="button" className="button primary" onClick={playback.toggle} disabled={playback.complete}>
          {playback.playing ? <Pause size={15} aria-hidden="true" /> : <Play size={15} aria-hidden="true" />}
          {playback.playing ? 'Пауза' : 'Воспроизвести'}
        </button>
        <button type="button" className="button secondary" onClick={playback.restart}><RotateCcw size={15} aria-hidden="true" />С начала</button>
        <label className="replay-speed"><span className="sr-only">Скорость воспроизведения</span>
          <select value={playback.speed} onChange={event => {
            const speed = replaySpeeds.find(value => value === Number(event.target.value));
            if (speed) playback.setSpeed(speed);
          }}>
            {replaySpeeds.map(speed => <option value={speed} key={speed}>{speed.toLocaleString('ru-RU')}×</option>)}
          </select>
        </label>
      </div>
      <div className="replay-position">
        <div className="replay-position-label"><span role="status">{playback.complete ? 'Запись завершена' : playback.playing ? 'Воспроизведение' : 'На паузе'}</span>
          <span className="replay-cursor">Событие {cursor} из {recording.events.length}</span></div>
        <progress value={cursor} max={recording.events.length} aria-label="Позиция в журнале" />
      </div>
      <div className="replay-usage"><span>Вызовы LLM</span><strong>{usage?.request_count ?? '—'}</strong>
        <span>Стоимость</span><strong>{usage?.cost_usd != null ? `$${usage.cost_usd.toFixed(4)}` : '—'}</strong></div>
    </footer>
  </>;
}

export default function ReplayWorkspace() {
  const search = new URLSearchParams(window.location.search);
  const runId = search.get('run');
  const session = useRecording(runId, search.get('project'));
  const { recording, error } = session;
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState<string>();
  const [night] = useState(() => {
    try { return localStorage.getItem('codehead.theme.v1') !== 'day'; }
    catch { return true; }
  });
  useEffect(() => { document.documentElement.style.colorScheme = night ? 'dark' : 'light'; }, [night]);
  const source = recording?.saved;
  const sourceUrl = source ? `?${new URLSearchParams({ project: source.project.id, run: source.run.id })}` : window.location.pathname;

  async function downloadRecording() {
    if (!source || exporting) return;
    setExporting(true);
    setExportError(undefined);
    try {
      const archive = await api.runExport(source.run.id, source.last_event_seq);
      const url = URL.createObjectURL(archive);
      const link = document.createElement('a');
      link.href = url;
      link.download = `codehead-run-${source.run.id}.zip`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 0);
    } catch (cause) {
      setExportError(errorMessage(cause));
    } finally {
      setExporting(false);
    }
  }

  return <div className="app replay-app" data-theme={night ? 'night' : 'day'}>
    {recording ? <a className="skip-link" href="#replay-controls">К управлению воспроизведением</a> : null}
    <header className="topbar replay-topbar">
      <a className="brand" href={sourceUrl} aria-label="CodeHead — исходный запуск">
        <span className="brand-symbol"><Factory size={24} strokeWidth={1.7} /></span><span>CodeHead</span>
      </a>
      <span className="run-mode replay-badge" aria-label="Режим просмотра">Replay</span>
      <div className="replay-record">
        {recording ? <><span>Запуск <code title={source?.run.id}>{source?.run.id.slice(0, 8)}</code></span>
          <time dateTime={recording.recordedAt}>{recordedTime.format(new Date(recording.recordedAt))}</time></>
          : runId ? <span>Запуск <code>{runId.slice(0, 8)}</code></span> : null}
      </div>
      {source ? <button type="button" className="button secondary replay-link" onClick={downloadRecording} disabled={exporting}>
        <Download size={15} aria-hidden="true" />{exporting ? 'Скачивание…' : 'Скачать запись'}
      </button> : null}
      <a className="button text replay-link" href={sourceUrl}><ArrowLeft size={15} aria-hidden="true" />Выйти из Replay</a>
    </header>
    {exportError ? <div className="error-banner">
      <span role="alert">{exportError}</span>
      <button className="button text" type="button" onClick={() => { setExportError(undefined); session.retry(); }}>Загрузить заново</button>
    </div> : null}
    {recording ? <ReplayPlayer key={session.key} recording={recording} night={night} /> : <main className="replay-loading">
      <h1>Запись запуска</h1>
      {error ? <><p role="alert">{error}</p>{runId ? <button className="button secondary" onClick={session.retry}>Повторить загрузку</button> : null}</>
        : <p role="status">Загружаем снимок и журнал…</p>}
    </main>}
  </div>;
}
