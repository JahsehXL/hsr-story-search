import test from 'node:test';
import assert from 'node:assert/strict';
import { buildMissionHash, buildSearchHash, buildShareUrl, hasActiveFilters, parseRoute } from '../src/route.ts';

test('parseRoute and buildSearchHash round-trip query, filters, and mode', () => {
  const empty = { query: '', filters: { world: '', version: '', type: '', character: '' }, mode: 'text' as const };
  assert.equal(hasActiveFilters(empty.filters), false);
  assert.equal(buildSearchHash(empty), '#/');

  const filterOnly = {
    query: '',
    filters: { world: '', version: '1.0', type: '', character: '' },
    mode: 'text' as const,
  };
  const filterHash = buildSearchHash(filterOnly);
  assert.equal(filterHash, '#/search?version=1.0');
  const parsedFilter = parseRoute(filterHash);
  assert.deepEqual(parsedFilter.filters, filterOnly.filters);
  assert.equal(parsedFilter.query, '');
  assert.equal(parsedFilter.mode, 'text');

  const full = {
    query: '失控',
    filters: { world: '雅利洛-Ⅵ', version: '1.0', type: '支线任务', character: '尼古莱' },
    mode: 'hybrid' as const,
  };
  const fullHash = buildSearchHash(full);
  const parsedFull = parseRoute(fullHash);
  assert.equal(parsedFull.query, '失控');
  assert.deepEqual(parsedFull.filters, full.filters);
  assert.equal(parsedFull.mode, 'hybrid');

  const missionHash = buildMissionHash(full, {
    mission_id: '2011101',
    line_id: 'abc123',
    script: 'Config/Level/Mission/2011101/Act/Act201110101.json',
    snapshot: '505ddbc5151e4fdb8a634822',
  });
  const parsedMission = parseRoute(missionHash);
  assert.equal(parsedMission.mission, '2011101');
  assert.equal(parsedMission.line, 'abc123');
  assert.equal(parsedMission.snapshot, '505ddbc5151e4fdb8a634822');
  assert.deepEqual(parsedMission.filters, full.filters);
  assert.equal(parsedMission.mode, 'hybrid');
  assert.equal(buildSearchHash({ query: parsedMission.query, filters: parsedMission.filters, mode: parsedMission.mode }), fullHash);

  assert.equal(parseRoute('#/search?mode=invalid&q=hi').mode, 'text');
  assert.equal(parseRoute('#/search?mode=fuzzy&q=hi').mode, 'text');
});

test('buildShareUrl generates server-readable mission links under root and subpaths', () => {
  const rootUrl = buildShareUrl('https://hsr.example/', {
    mission_id: '2011101',
    line_id: 'abc123',
    script: 'Act1.json',
    snapshot: '505ddbc5151e4fdb8a634822',
  }, { query: '生命因何而沉睡' });
  assert.equal(
    rootUrl,
    'https://hsr.example/m/2011101?line=abc123&script=Act1.json&snapshot=505ddbc5151e4fdb8a634822&q=%E7%94%9F%E5%91%BD%E5%9B%A0%E4%BD%95%E8%80%8C%E6%B2%89%E7%9D%A1',
  );

  const subUrl = buildShareUrl('https://site.example/tools/hsr/', {
    mission_id: '2011101',
    line_id: 'abc123',
    snapshot: '505ddbc5151e4fdb8a634822',
  }, { query: 'ignored', view: 'random' });
  assert.equal(
    subUrl,
    'https://site.example/tools/hsr/m/2011101?line=abc123&snapshot=505ddbc5151e4fdb8a634822&view=random',
  );
});

test('CG route preserves the query and verified story destination without story filters', () => {
  const criteria = { query: '饮月抬手', filters: { world: '罗浮', version: '1.3', type: '开拓任务', character: '丹恒' }, mode: 'cg' as const };
  const search = buildSearchHash(criteria);
  assert.equal(buildSearchHash({ ...criteria, query: '' }), '#/search?mode=cg');
  assert.equal(parseRoute(search).mode, 'cg');
  assert.equal(parseRoute(search).query, criteria.query);
  assert.equal(hasActiveFilters(parseRoute(search).filters), false);
  assert.equal(hasActiveFilters(parseRoute('#/search?mode=cg&world=罗浮').filters), false);
  const reader = parseRoute(buildMissionHash(criteria, {
    mission_id: '1040405', line_id: 'verified-line', script: 'Act104040518.json', snapshot: '505ddbc5151e4fdb8a634822',
  }));
  assert.equal(reader.mode, 'cg');
  assert.equal(reader.query, criteria.query);
  assert.equal(reader.mission, '1040405');
  assert.equal(reader.line, 'verified-line');
  assert.equal(reader.snapshot, '505ddbc5151e4fdb8a634822');
  assert.equal(reader.cgStoryLocation, undefined);
  const contextHash = buildMissionHash(criteria, {
    mission_id: '1040405', line_id: 'nearby-line', script: 'Act104040518.json',
    snapshot: reader.snapshot, location: 'context',
  });
  const context = parseRoute(contextHash);
  assert.equal(context.cgStoryLocation, 'context');
  assert.equal(context.line, 'nearby-line');
  assert.equal(buildSearchHash({ query: context.query, filters: context.filters, mode: context.mode }), search);
});

test('CG search and reader links retain CG filters including filter-only searches', () => {
  const criteria = {
    query: '', mode: 'cg' as const,
    filters: { world: '', version: '', type: '', character: '' },
    cgFilters: { character: '丹恒', version: '2.0', mission_id: '1001' },
  };
  const hash = buildSearchHash(criteria);
  const parsed = parseRoute(hash);
  assert.equal(parsed.mode, 'cg');
  assert.equal(parsed.query, '');
  assert.deepEqual(parsed.cgFilters, criteria.cgFilters);
  assert.equal(hasActiveFilters(parsed.filters), false);
  const reader = parseRoute(buildMissionHash(criteria, {
    mission_id: '2002', line_id: 'line', snapshot: 'snapshot', location: 'context',
  }));
  assert.equal(reader.mission, '2002');
  assert.deepEqual(reader.cgFilters, criteria.cgFilters);
  assert.equal(buildSearchHash({ query: reader.query, filters: reader.filters, mode: reader.mode, cgFilters: reader.cgFilters }), hash);
  const nonCg = parseRoute('#/search?mode=text&cg_character=丹恒&cg_version=2.0&cg_mission=1001&version=1.0');
  assert.deepEqual(nonCg.cgFilters, { character: '', version: '', mission_id: '' });
  assert.equal(nonCg.filters.version, '1.0');
});
