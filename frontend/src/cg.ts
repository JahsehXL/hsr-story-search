import type { CgFilters, CgFilterOptions } from './types.ts';

export function formatCgTimestamp(milliseconds: number) {
  const value = Math.max(0, Math.trunc(milliseconds));
  const seconds = Math.floor(value / 1000);
  const minute = String(Math.floor(seconds / 60)).padStart(2, '0');
  const second = String(seconds % 60).padStart(2, '0');
  const fraction = String(value % 1000).padStart(3, '0');
  return `${minute}:${second}.${fraction}`;
}

export function cgSearchPayload(query: string, filters: CgFilters, offset: number, snapshot: string, revision: string) {
  return { query, ...filters, limit: 24, offset, snapshot: snapshot || undefined, cg_revision: revision || undefined };
}

export function formatCgMaterial(filename: string, version: string, timeMs: number, description: string,
  startMs?: number | null, endMs?: number | null) {
  const range = startMs != null && endMs != null && startMs < endMs
    ? `动作范围 ${formatCgTimestamp(startMs)}–${formatCgTimestamp(endMs)}` : '';
  return [filename, formatCgTimestamp(timeMs), range, version ? `版本 ${version}` : '', description].filter(Boolean).join(' · ');
}

export function nearestCgFrame(frames: { time_ms: number }[], timeMs: number) {
  if (!frames.length) return -1;
  let left = 0, right = frames.length - 1;
  while (left < right) {
    const middle = Math.floor((left + right) / 2);
    if (frames[middle].time_ms < timeMs) left = middle + 1;
    else right = middle;
  }
  return left > 0 && timeMs - frames[left - 1].time_ms <= frames[left].time_ms - timeMs ? left - 1 : left;
}

export function cgFrameWindow(length: number, index: number, size = 9) {
  const start = Math.max(0, Math.min(length - size, index - Math.floor(size / 2)));
  return { start, end: Math.min(length, start + size) };
}

export function cgMissionLabels(missions: CgFilterOptions['missions']) {
  const counts = new Map<string, number>();
  for (const { mission_name } of missions) counts.set(mission_name, (counts.get(mission_name) ?? 0) + 1);
  return new Map(missions.map(({ mission_id, mission_name }) => [
    mission_id, counts.get(mission_name) === 1 ? mission_name : `${mission_name} · ${mission_id}`,
  ]));
}
