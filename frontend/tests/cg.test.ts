import test from 'node:test';
import assert from 'node:assert/strict';
import { cgFrameWindow, cgMissionLabels, cgSearchPayload, formatCgMaterial, formatCgTimestamp, nearestCgFrame } from '../src/cg.ts';

test('CG screenshots display their source position to the millisecond', () => {
  assert.equal(formatCgTimestamp(0), '00:00.000');
  assert.equal(formatCgTimestamp(5266), '00:05.266');
  assert.equal(formatCgTimestamp(60001), '01:00.001');
  assert.equal(formatCgTimestamp(3661999), '61:01.999');
});

test('material copy includes the source, timestamp, version, and description', () => {
  assert.equal(formatCgMaterial('scene.mkv', '3.1', 61002, '女子举起长剑'), 'scene.mkv · 01:01.002 · 版本 3.1 · 女子举起长剑');
  assert.equal(formatCgMaterial('scene.mkv', '', 0, ''), 'scene.mkv · 00:00.000');
  assert.equal(formatCgMaterial('scene.mkv', '3.1', 6000, '挥剑', 5000, 7500), 'scene.mkv · 00:06.000 · 动作范围 00:05.000–00:07.500 · 版本 3.1 · 挥剑');
  assert.equal(formatCgMaterial('scene.mkv', '', 6000, '', 5000, 5000), 'scene.mkv · 00:06.000');
});

test('timeline selects nearest frame and handles empty, exact, and boundary positions', () => {
  const frames = [{ time_ms: 100 }, { time_ms: 600 }, { time_ms: 1500 }];
  assert.equal(nearestCgFrame([], 5), -1);
  assert.equal(nearestCgFrame(frames, 0), 0);
  assert.equal(nearestCgFrame(frames, 600), 1);
  assert.equal(nearestCgFrame(frames, 350), 0);
  assert.equal(nearestCgFrame(frames, 1400), 2);
  assert.equal(nearestCgFrame(frames, 3000), 2);
});

test('timeline keeps a bounded window of nearby thumbnails', () => {
  assert.deepEqual(cgFrameWindow(100, 0), { start: 0, end: 9 });
  assert.deepEqual(cgFrameWindow(100, 50), { start: 46, end: 55 });
  assert.deepEqual(cgFrameWindow(100, 99), { start: 91, end: 100 });
  assert.deepEqual(cgFrameWindow(3, 1), { start: 0, end: 3 });
});

test('CG pagination retains selected filters and pinned versions even for an empty query', () => {
  const payload = cgSearchPayload('', { character: '丹恒', version: '2.0', mission_id: '1001' }, 24, 'snapshot', 'revision');
  assert.deepEqual(payload, { query: '', character: '丹恒', version: '2.0', mission_id: '1001', offset: 24, limit: 24,
    snapshot: 'snapshot', cg_revision: 'revision' });
});

test('CG mission labels distinguish repeated titles without changing filter IDs', () => {
  const labels = cgMissionLabels([
    { mission_id: '1', mission_name: '游园惊梦' },
    { mission_id: '2', mission_name: '游园惊梦' },
    { mission_id: '3', mission_name: '美丽与毁灭' },
  ]);
  assert.deepEqual([...labels], [['1', '游园惊梦 · 1'], ['2', '游园惊梦 · 2'], ['3', '美丽与毁灭']]);
});
