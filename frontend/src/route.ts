import type { CgFilters, CgStoryTarget, Filters, SearchMode } from './types.ts';

export interface ParsedRoute {
  path: string;
  query: string;
  filters: Filters;
  mode: SearchMode;
  mission: string;
  line: string;
  script: string;
  snapshot: string;
  cgStoryLocation?: CgStoryTarget['location'];
  cgFilters: CgFilters;
}

export interface SearchCriteria {
  query: string;
  filters: Filters;
  mode: SearchMode;
  cgFilters?: CgFilters;
}

const VALID_MODES = new Set<SearchMode>(['text', 'hybrid', 'cg']);

export function hasActiveFilters(filters: Filters): boolean {
  return Boolean(filters.world || filters.version || filters.type || filters.character);
}

export function parseRoute(hash: string): ParsedRoute {
  const [path, search = ''] = hash.replace(/^#/, '').split('?');
  const params = new URLSearchParams(search);
  const rawMode = params.get('mode') || '';
  const mode: SearchMode = VALID_MODES.has(rawMode as SearchMode) ? (rawMode as SearchMode) : 'text';
  return {
    path,
    query: path === '/random' ? '' : params.get('q') || '',
    filters: {
      world: mode === 'cg' ? '' : params.get('world') || '',
      version: mode === 'cg' ? '' : params.get('version') || '',
      type: mode === 'cg' ? '' : params.get('type') || '',
      character: mode === 'cg' ? '' : params.get('character') || '',
    },
    mode,
    cgFilters: {
      character: mode === 'cg' ? params.get('cg_character') || '' : '',
      version: mode === 'cg' ? params.get('cg_version') || '' : '',
      mission_id: mode === 'cg' ? params.get('cg_mission') || '' : '',
    },
    mission: params.get('mission') || '',
    line: params.get('line') || '',
    script: params.get('script') || '',
    snapshot: params.get('snapshot') || '',
    cgStoryLocation: path !== '/random' && params.get('cg_location') === 'context' ? 'context' : undefined,
  };
}

function criteriaParams(criteria: SearchCriteria): URLSearchParams {
  const params = new URLSearchParams();
  const q = criteria.query.trim();
  if (q) params.set('q', q);
  if (criteria.mode !== 'cg') {
    if (criteria.filters.world) params.set('world', criteria.filters.world);
    if (criteria.filters.version) params.set('version', criteria.filters.version);
    if (criteria.filters.type) params.set('type', criteria.filters.type);
    if (criteria.filters.character) params.set('character', criteria.filters.character);
  }
  if (criteria.mode === 'cg' && criteria.cgFilters) {
    if (criteria.cgFilters.character) params.set('cg_character', criteria.cgFilters.character);
    if (criteria.cgFilters.version) params.set('cg_version', criteria.cgFilters.version);
    if (criteria.cgFilters.mission_id) params.set('cg_mission', criteria.cgFilters.mission_id);
  }
  if (criteria.mode && criteria.mode !== 'text') params.set('mode', criteria.mode);
  return params;
}

export function buildSearchHash(criteria: SearchCriteria): string {
  if (criteria.mode !== 'cg' && !criteria.query.trim() && !hasActiveFilters(criteria.filters)) {
    return '#/';
  }
  const query = criteriaParams(criteria).toString();
  return query ? `#/search?${query}` : '#/search';
}

export function buildMissionHash(
  criteria: SearchCriteria,
  selection: { mission_id: string; line_id?: string; script?: string; snapshot?: string; location?: CgStoryTarget['location'] },
  view: 'search' | 'random' = 'search',
): string {
  const params = criteriaParams(view === 'random' ? { ...criteria, query: '' } : criteria);
  if (selection.mission_id) params.set('mission', selection.mission_id);
  if (selection.line_id) params.set('line', selection.line_id);
  if (selection.script) params.set('script', selection.script);
  if (selection.snapshot) params.set('snapshot', selection.snapshot);
  if (view === 'search' && selection.location === 'context') params.set('cg_location', selection.location);
  return `#/${view}?${params.toString()}`;
}

export function buildShareUrl(
  baseUri: string,
  selection: { mission_id: string; line_id?: string; script?: string; snapshot?: string },
  options: { query?: string; view?: 'search' | 'random' } = {},
): string {
  const view = options.view === 'random' ? 'random' : 'search';
  const url = new URL(`m/${encodeURIComponent(selection.mission_id)}`, baseUri);
  if (selection.line_id) url.searchParams.set('line', selection.line_id);
  if (selection.script) url.searchParams.set('script', selection.script);
  if (selection.snapshot) url.searchParams.set('snapshot', selection.snapshot);
  if (view === 'random') {
    url.searchParams.set('view', 'random');
  } else if (options.query?.trim()) {
    url.searchParams.set('q', options.query.trim());
  }
  return url.toString();
}
