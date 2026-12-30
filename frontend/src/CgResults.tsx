import { useEffect, useId, useRef, useState } from 'react';
import type { RefObject } from 'react';
import { apiUrl } from './api';
import { formatCgMaterial, formatCgTimestamp } from './cg';
import CgTimeline from './CgTimeline';
import { Empty } from './presentation';
import type { CgHit, CgResult, CgSearchResponse, CgStatus, CgStoryTarget } from './types';

export interface CgPreview {
  src: string;
  filename: string;
  version?: string;
  hit: CgHit;
}

type CgActions = {
  copy: (filename: string) => void;
  openStory: (target: CgStoryTarget, trigger: HTMLButtonElement) => void;
  preview: (item: CgPreview) => void;
};

function CgFrame({ hit, filename, version, revision, copy, openStory, preview, browse }: CgActions & {
  hit: CgHit;
  filename: string;
  version: string;
  revision: string;
  browse: (time: number) => void;
}) {
  const [unavailable, setUnavailable] = useState(false);
  const src = apiUrl(`cg/images/${encodeURIComponent(revision)}/${encodeURIComponent(hit.image_key)}`);
  const timestamp = formatCgTimestamp(hit.time_ms);
  const action = hit.match_kind === 'action';
  const target = hit.story_target;
  const contextId = useId();
  const context = target?.location === 'context';
  return <figure className="cg-frame">
    {unavailable
      ? <div className="cg-frame-image cg-frame-unavailable" role="img" aria-label="截图暂不可用">截图暂不可用</div>
      : <button type="button" className="cg-frame-image" onClick={() => preview({ src, filename, version, hit })}
        aria-label={`放大截图 · ${filename} · ${timestamp}`}>
        <img src={src} alt={hit.description || `${filename} · ${timestamp}`} loading="lazy" decoding="async" onError={() => setUnavailable(true)} />
        <span className="cg-preview-icon" aria-hidden="true">⤢</span>
      </button>}
    <figcaption className="cg-frame-caption">
      <div className="cg-frame-meta">
        <span className={`cg-match-kind${action ? ' cg-match-action' : ''}`}>{action ? '动作序列' : '画面'}</span>
        <time className="cg-timestamp" dateTime={`PT${hit.time_ms / 1000}S`} title="截图在原片中的时间">{timestamp}</time>
        {action && hit.evidence_start_ms != null && hit.evidence_end_ms != null && hit.evidence_start_ms < hit.evidence_end_ms &&
          <span className="cg-evidence" title="支持动作描述的首尾画面">动作范围 {formatCgTimestamp(hit.evidence_start_ms)}–{formatCgTimestamp(hit.evidence_end_ms)}</span>}
      </div>
      {!!hit.people?.length && <p className="cg-people">{hit.people.join(' · ')}</p>}
      {hit.description && <p className="cg-description">{hit.description}</p>}
      <div className="cg-copy-actions">
        <button type="button" className="text-button" onClick={() => copy(timestamp)}>复制时间</button>
        <button type="button" className="text-button" onClick={() => copy(formatCgMaterial(filename, version, hit.time_ms, hit.description, hit.evidence_start_ms, hit.evidence_end_ms))}>复制素材信息</button>
        <button type="button" className="text-button" onClick={() => browse(hit.time_ms)}>浏览附近镜头</button>
      </div>
      {target?.mission_id && (target.line_id || context) && <div className="cg-story">
        <button type="button" className="text-button cg-story-link" title={context ? undefined : target.mission_name}
          aria-describedby={context ? contextId : undefined} onClick={e => openStory(target, e.currentTarget)}>
          查看剧情 <span aria-hidden="true">→</span>
        </button>
        {context && <p className="cg-story-context" id={contextId}>
          {target.mission_name && <strong>{target.mission_name}</strong>}
          <span>跳至 CG 所在的剧情上下文</span>
        </p>}
      </div>}
    </figcaption>
  </figure>;
}

function CgCard({ item, revision, snapshot, copy, openStory, preview }: { item: CgResult; revision: string; snapshot: string } & CgActions) {
  const [expanded, setExpanded] = useState(false);
  const [timelineSelection, setTimelineSelection] = useState<{ time: number; sequence: number } | null>(null);
  const timelineRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (timelineSelection) timelineRef.current?.scrollIntoView({ block: 'nearest' });
  }, [timelineSelection]);
  const id = useId();
  const [first, ...extra] = item.hits;
  const frame = (hit: CgHit) => <CgFrame key={JSON.stringify([revision, hit.image_key, hit.time_ms, hit.match_kind])}
    hit={hit} filename={item.filename} version={item.version} revision={revision} copy={copy} openStory={openStory} preview={preview}
    browse={time => setTimelineSelection(previous => ({ time, sequence: (previous?.sequence || 0) + 1 }))} />;
  return <article className="cg-card" aria-labelledby={id}>
    {first && frame(first)}
    <footer className="cg-card-footer">
      <div className="cg-file">
        <h3 id={id}>{item.filename}</h3>
        <span className="cg-version">{item.version ? `版本 ${item.version}` : '版本待核实'}</span>
      </div>
      <button type="button" className="text-button cg-copy" aria-label={`复制文件名 · ${item.filename}`} onClick={() => copy(item.filename)}>复制文件名</button>
    </footer>
    {extra.length > 0 && <div className="cg-extra">
      <button type="button" className="cg-expand" aria-expanded={expanded} aria-controls={`${id}-frames`} onClick={() => setExpanded(!expanded)}>
        {expanded ? '收起其他匹配镜头' : `展开其余 ${extra.length} 个匹配镜头`} <span aria-hidden="true">{expanded ? '⌃' : '⌄'}</span>
      </button>
      <div id={`${id}-frames`} hidden={!expanded}>{expanded && extra.map(frame)}</div>
    </div>}
    {first && <div className="cg-extra">
      <button type="button" className="cg-expand" aria-expanded={timelineSelection != null} aria-controls={`${id}-timeline`}
        onClick={() => setTimelineSelection(timelineSelection ? null : { time: first.time_ms, sequence: 1 })}>
        {timelineSelection ? '收起镜头时间轴' : '浏览附近镜头和时间轴'} <span aria-hidden="true">{timelineSelection ? '⌃' : '⌄'}</span>
      </button>
      <div id={`${id}-timeline`} ref={timelineRef}>{timelineSelection && <CgTimeline key={`${timelineSelection.time}-${timelineSelection.sequence}`}
        item={item} revision={revision} snapshot={snapshot} initialTime={timelineSelection.time}
        copy={copy} openStory={openStory} preview={preview} />}</div>
    </div>}
  </article>;
}

export default function CgResults({ hasQuery, status, response, searching, error, hidden, scrollRef, canUseSemantics,
  onKeySettings, onSearch, onNextPage, resultKey, ...actions }: CgActions & {
  hasQuery: boolean;
  status?: CgStatus;
  response: CgSearchResponse | null;
  searching: boolean;
  error: string;
  hidden: boolean;
  scrollRef: RefObject<HTMLDivElement | null>;
  canUseSemantics: boolean;
  onKeySettings: () => void;
  onSearch: (query: string) => void;
  onNextPage: () => void;
  resultKey: number;
}) {
  const examples = ['风堇举起白金方盒', '雪地里的巨大机器人', '姬子先闭眼再抬头'];
  return <section className="results-panel cg-results" aria-label="CG 搜索结果" hidden={hidden}>
    <div className="results-heading cg-results-heading">
      <h2>CG 素材档案{response && <span className="cg-mode-badge">{!hasQuery ? '筛选浏览' : response.search_mode === 'hybrid' ? '关键词 + 语义' : '关键词'}</span>}</h2>
      {response && <span role="status">找到 {response.total.toLocaleString('zh-CN')} 段{response.truncated ? ' · 部分结果' : ''} <small>· 已收录 {status?.video_count.toLocaleString('zh-CN')} 段 · {(response.elapsed_ms / 1000).toFixed(2)} 秒</small></span>}
      {!response && status?.ready && <span>{status.video_count.toLocaleString('zh-CN')} 段素材 · {status.frame_count.toLocaleString('zh-CN')} 张画面</span>}
    </div>
    <div className="results-scroll cg-scroll" ref={scrollRef} aria-busy={searching}>
      {error && <p className="inline-alert" role="alert">{error}</p>}
      {response?.notice && !(status?.semantic_ready && !canUseSemantics && response.notice.startsWith('当前使用关键词检索')) &&
        <p className="search-notice" role="status">{response.notice}</p>}
      {status?.semantic_ready && !canUseSemantics && (!response || hasQuery) &&
        <div className="cg-key-notice"><p>当前按关键词匹配</p><button type="button" className="text-button" onClick={onKeySettings}>开启语义搜索 →</button></div>}
      {response ? <>
        {response.results.length ? <div className="cg-grid" key={resultKey}>{response.results.map(item =>
          <CgCard key={item.video_id} item={item} revision={response.cg_revision} snapshot={response.snapshot} {...actions} />)}</div>
          : <Empty title="没有找到相关镜头"><p>试试缩短描述，或换用角色名、场景物件和具体动作。</p></Empty>}
        {response.results.length > 0 && response.results.length < response.total && <button type="button" className="secondary cg-more"
          disabled={searching} onClick={onNextPage}>{searching ? '正在加载…' : '加载更多素材'}</button>}
      </> : status?.ready ? <div className="cg-welcome">
        <span className="cg-welcome-symbol" aria-hidden="true">▣</span>
        <h2>找回你记得的镜头</h2>
        <p>描述画面中的人物、物件或连续动作，找到原片文件名和时间点。</p>
        <div className="suggestions cg-suggestions">{examples.map(example => <button key={example} type="button" disabled={searching}
          onClick={() => onSearch(example)}>{example}<span aria-hidden="true">↗</span></button>)}</div>
      </div> : <Empty title="CG 索引尚未就绪"><p>在本地安装 CG 数据包后，即可搜索画面和连续动作。</p></Empty>}
    </div>
  </section>;
}
