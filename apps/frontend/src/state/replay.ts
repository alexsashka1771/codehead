import { useEffect, useState } from 'react';
import type { DomainEvent, Snapshot } from '../../../../packages/contracts';
import { api, errorMessage } from '../app/api';
import { terminalStatuses } from '../features/roles';
import { applyEvent, hydrateSnapshot, normalizeSnapshot, projectHistory } from './projection';

export const replaySpeeds = [0.5, 1, 2, 4] as const;
type Speed = (typeof replaySpeeds)[number];

export interface Recording {
  events: DomainEvent[];
  initial: Snapshot;
  saved: Snapshot;
  intervals: number[];
  recordedAt: string;
}

class RecordingError extends Error {}

function canonicalSnapshot(snapshot: Snapshot) {
  return JSON.stringify(normalizeSnapshot(snapshot), (_, value: unknown) => {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      return Object.fromEntries(Object.entries(value).sort(([left], [right]) => left.localeCompare(right)));
    }
    return value;
  });
}

export async function loadRecording(runId: string, projectId: string | null, signal: AbortSignal): Promise<Recording> {
  const saved = await api.recordedSnapshot(runId, signal);
  if (saved.run.id !== runId || (projectId && saved.project.id !== projectId)
    || !terminalStatuses.includes(saved.run.status)) {
    throw new RecordingError('Replay доступен для завершённого запуска выбранного проекта.');
  }
  try { hydrateSnapshot(saved); }
  catch { throw new RecordingError('Снимок записи содержит несогласованные данные.'); }
  const events: DomainEvent[] = [];
  const last = saved.last_event_seq;
  let after = 0;
  while (after < last) {
    signal.throwIfAborted();
    const page = await api.recordedEvents(runId, after, signal);
    const next = page.events.at(-1)?.seq;
    if (next == null || !Number.isSafeInteger(next) || next <= after || next !== page.next_after_seq
      || page.last_event_seq < last || (next < last && !page.has_more)) {
      throw new RecordingError('В записи не хватает событий для сохранённого снимка.');
    }
    for (const event of page.events) if (event.seq <= last) events.push(event);
    after = next;
  }
  signal.throwIfAborted();
  try {
    const projected = projectHistory(events, last);
    if (canonicalSnapshot(projected) !== canonicalSnapshot(saved)) throw new Error();
    const times = events.map(event => Date.parse(event.occurred_at));
    if (times.some(time => !Number.isFinite(time))) throw new Error();
    const intervals = times.slice(1).map((time, index) => Math.min(1600, Math.max(120, time - times[index])));
    return { events, initial: projectHistory(events.slice(0, 1)), saved, intervals, recordedAt: events.at(-1)!.occurred_at };
  } catch {
    throw new RecordingError('Журнал не совпадает с сохранённым снимком. Воспроизведение недоступно.');
  }
}

export function useRecording(runId: string | null, projectId: string | null) {
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<{ key: string; recording?: Recording; error?: string }>();
  const key = JSON.stringify([runId, projectId, attempt]);
  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    loadRecording(runId, projectId, controller.signal).then(
      recording => { if (!controller.signal.aborted) setResult({ key, recording }); },
      cause => {
        if (!controller.signal.aborted) setResult({ key, error: cause instanceof RecordingError ? cause.message : errorMessage(cause) });
      },
    );
    return () => controller.abort();
  }, [runId, projectId, key]);
  const current = result?.key === key ? result : undefined;
  return { key, recording: current?.recording, error: runId ? current?.error : 'Выберите сохранённый запуск.', retry: () => setAttempt(value => value + 1) };
}

interface Frame {
  snapshot: Snapshot;
  speed: Speed;
  remaining: number;
  playingSince: number | null;
}

function advanceFrame(frame: Frame, recording: Recording, at: number): Frame {
  if (frame.playingSince === null) return frame;
  let { snapshot, remaining } = frame;
  let elapsed = (at - frame.playingSince) * frame.speed;
  while (snapshot.last_event_seq < recording.events.length && elapsed >= remaining) {
    elapsed -= remaining;
    const index = snapshot.last_event_seq;
    snapshot = applyEvent(snapshot, recording.events[index]);
    remaining = recording.intervals[index] ?? 0;
  }
  if (snapshot.last_event_seq === recording.events.length) {
    return { ...frame, snapshot, remaining: 0, playingSince: null };
  }
  return { ...frame, snapshot, remaining: remaining - elapsed, playingSince: at };
}

export function useReplayPlayback(recording: Recording) {
  function firstFrame(speed: Speed): Frame {
    return { snapshot: recording.initial, speed, remaining: recording.intervals[0] ?? 0, playingSince: null };
  }
  const [frame, setFrame] = useState(() => firstFrame(1));
  const cursor = frame.snapshot.last_event_seq;
  const complete = cursor === recording.events.length;
  useEffect(() => {
    if (frame.playingSince === null || complete) return;
    const elapsed = performance.now() - frame.playingSince;
    const delay = Math.max(0, Math.ceil(frame.remaining / frame.speed - elapsed));
    const timer = setTimeout(() => {
      const at = performance.now();
      setFrame(current => current === frame ? advanceFrame(current, recording, at) : current);
    }, delay);
    return () => clearTimeout(timer);
  }, [recording, frame, complete]);

  function toggle() {
    const at = performance.now();
    setFrame(current => {
      const advanced = advanceFrame(current, recording, at);
      if (advanced.snapshot.last_event_seq === recording.events.length) return advanced;
      return { ...advanced, playingSince: advanced.playingSince === null ? at : null };
    });
  }
  function setSpeed(speed: Speed) {
    const at = performance.now();
    setFrame(current => current.speed === speed ? current : { ...advanceFrame(current, recording, at), speed });
  }
  return { snapshot: frame.snapshot, speed: frame.speed, playing: frame.playingSince !== null, complete,
    toggle, setSpeed, restart: () => setFrame(current => firstFrame(current.speed)) };
}
