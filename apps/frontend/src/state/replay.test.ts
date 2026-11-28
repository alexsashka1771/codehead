import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DomainEvent, EventsPage } from '../../../../packages/contracts';
import { api } from '../app/api';
import { makeEvent, makeSnapshot, testTask } from './fixtures';
import { mountHook } from './hookHarness';
import { projectHistory } from './projection';
import { loadRecording, useReplayPlayback } from './replay';

function history() {
  const { project, run } = makeSnapshot();
  const finished = '2026-11-14T10:00:03.123456Z';
  const events: DomainEvent[] = [
    { ...makeEvent(), event_type: 'run.created', payload: { project, run: { ...run, last_event_seq: 1 }, agents: [] } },
    { ...makeEvent(2), occurred_at: '2026-11-14T10:00:01Z' },
    { ...makeEvent(3), occurred_at: finished, event_type: 'run.cancelled', payload: {
      run: { ...run, status: 'cancelled', last_event_seq: 3, finished_at: finished },
      tasks: [{ ...testTask, status: 'cancelled' }], agents: [],
    } },
  ];
  return { events, snapshot: projectHistory(events) };
}

function setupPages() {
  const { events, snapshot } = history();
  vi.spyOn(api, 'recordedSnapshot').mockResolvedValue(snapshot);
  const page = vi.spyOn(api, 'recordedEvents').mockImplementation(async (_, after): Promise<EventsPage> => {
    if (!after) return { events: events.slice(0, 2), has_more: true, next_after_seq: 2, last_event_seq: 4 };
    return { events: [events[2], { ...makeEvent(4), run_id: 'unrelated-tail' }], has_more: false, next_after_seq: 4, last_event_seq: 4 };
  });
  return { events, snapshot, page };
}

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

describe('recorded run', () => {
  it('reads only through the saved cursor and validates equality across pages', async () => {
    const { events, snapshot, page } = setupPages();
    const signal = new AbortController().signal;
    const recording = await loadRecording(snapshot.run.id, snapshot.project.id, signal);
    expect(page.mock.calls.map(([, after]) => after)).toEqual([0, 2]);
    expect(page.mock.calls.every(([, , passed]) => passed === signal)).toBe(true);
    expect(recording.events).toEqual(events);
    expect(recording.initial.last_event_seq).toBe(1);
    expect(recording.saved.run.finished_at).toBe('2026-11-14T10:00:03.123456Z');
  });

  it('refuses an active or foreign snapshot before reading its history', async () => {
    const { snapshot, page } = setupPages();
    const signal = new AbortController().signal;
    await expect(loadRecording(snapshot.run.id, 'different-project', signal)).rejects.toThrow();
    vi.mocked(api.recordedSnapshot).mockResolvedValueOnce(makeSnapshot());
    await expect(loadRecording(snapshot.run.id, snapshot.project.id, signal)).rejects.toThrow();
    expect(page).not.toHaveBeenCalled();
  });

  it('rejects missing history and a projection that disagrees with the terminal snapshot', async () => {
    const { events, snapshot, page } = setupPages();
    const signal = new AbortController().signal;
    page.mockResolvedValueOnce({ events: [events[0], events[2]], has_more: false, next_after_seq: 3, last_event_seq: 3 });
    await expect(loadRecording(snapshot.run.id, snapshot.project.id, signal)).rejects.toThrow();
    vi.mocked(api.recordedSnapshot).mockResolvedValueOnce({ ...snapshot, tasks: [{ ...snapshot.tasks[0], record_version: 9 }] });
    await expect(loadRecording(snapshot.run.id, snapshot.project.id, signal)).rejects.toThrow();
  });

  it('pauses a partially consumed interval and resumes at the new speed', async () => {
    const { snapshot } = setupPages();
    const recording = await loadRecording(snapshot.run.id, snapshot.project.id, new AbortController().signal);
    vi.useFakeTimers();
    const hook = await mountHook(() => useReplayPlayback(recording));
    try {
      expect(hook.value.snapshot.last_event_seq).toBe(1);
      expect(hook.value.playing).toBe(false);
      await act(async () => { hook.value.toggle(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(400); });
      await act(async () => { hook.value.toggle(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(hook.value.snapshot.last_event_seq).toBe(1);
      await act(async () => { hook.value.setSpeed(2); hook.value.toggle(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(299); });
      expect(hook.value.snapshot.last_event_seq).toBe(1);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(hook.value.snapshot.last_event_seq).toBe(2);
      await act(async () => { await vi.advanceTimersByTimeAsync(2400); });
      expect(hook.value.snapshot).toEqual(snapshot);
      expect(hook.value.playing).toBe(false);
      await act(async () => { hook.value.restart(); });
      expect(hook.value.snapshot.last_event_seq).toBe(1);
      expect(hook.value.speed).toBe(2);
      expect(hook.value.playing).toBe(false);
    } finally { await hook.unmount(); }
  });

  it('counts time spent waiting for a delayed browser timer toward the next event', async () => {
    const { snapshot } = setupPages();
    const recording = await loadRecording(snapshot.run.id, snapshot.project.id, new AbortController().signal);
    vi.useFakeTimers();
    const clock = vi.spyOn(performance, 'now').mockReturnValue(0);
    const hook = await mountHook(() => useReplayPlayback(recording));
    try {
      await act(async () => { hook.value.setSpeed(4); hook.value.toggle(); });
      clock.mockReturnValue(575);
      await act(async () => { await vi.advanceTimersByTimeAsync(250); });
      expect(hook.value.snapshot.last_event_seq).toBe(2);

      clock.mockReturnValue(649);
      await act(async () => { await vi.advanceTimersByTimeAsync(74); });
      expect(hook.value.snapshot.last_event_seq).toBe(2);

      clock.mockReturnValue(650);
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(hook.value.snapshot).toEqual(snapshot);
      expect(hook.value.playing).toBe(false);
    } finally { await hook.unmount(); }
  });
});
