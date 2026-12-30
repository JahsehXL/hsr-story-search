import { useEffect, useRef, useState } from 'react';
import { apiUrl, request } from './api';
import { cgFrameWindow, formatCgMaterial, formatCgTimestamp, nearestCgFrame } from './cg';
import { errorText } from './presentation';
import type { CgPreview } from './CgResults';
import type { CgResult, CgStoryTarget, CgTimeline as TimelineData } from './types';

export default function CgTimeline({ item, revision, snapshot, initialTime, preview, copy, openStory }: {
  item: CgResult;
  revision: string;
  snapshot: string;
  initialTime: number;
  preview: (item: CgPreview) => void;
  copy: (text: string) => void;
  openStory: (target: CgStoryTarget, trigger: HTMLButtonElement) => void;
}) {
  const [data, setData] = useState<TimelineData | null>(null);
  const [index, setIndex] = useState(0);
  const [error, setError] = useState('');
  const strip = useRef<HTMLDivElement>(null);
  const timeline = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (data) timeline.current?.scrollIntoView({ block: 'nearest' });
  }, [data]);
  useEffect(() => {
    const track = strip.current;
    const selected = track?.querySelector<HTMLButtonElement>('[aria-pressed="true"]');
    if (track && selected) {
      track.scrollLeft = selected.offsetLeft - (track.clientWidth - selected.offsetWidth) / 2;
    }
  }, [data, index]);
  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({ cg_revision: revision, snapshot });
    void request<TimelineData>(`cg/frames/${encodeURIComponent(item.video_id)}?${params}`, { signal: controller.signal })
      .then(value => {
        if (controller.signal.aborted) return;
        if (value.cg_revision !== revision || value.snapshot !== snapshot || value.video_id !== item.video_id) {
          throw new Error('素材版本已变更，请重新搜索后再查看');
        }
        setData(value);
        setIndex(Math.max(0, nearestCgFrame(value.frames, initialTime)));
      })
      .catch(failure => { if (!controller.signal.aborted) setError(errorText(failure)); });
    return () => controller.abort();
  }, [initialTime, item.video_id, revision, snapshot]);
  if (error) return <p className="inline-alert" role="alert">{error}</p>;
  if (!data) return <p className="cg-timeline-status" role="status">正在加载镜头时间轴…</p>;
  if (!data.frames.length) return <p className="cg-timeline-status">这段素材没有可浏览的截图。</p>;
  const current = data.frames[index];
  const { start, end } = cgFrameWindow(data.frames.length, index);
  const target = current.story_target;
  const original = nearestCgFrame(data.frames, initialTime);
  const hit = item.hits.find(frame => frame.time_ms === initialTime);
  const from = hit?.evidence_start_ms;
  const to = hit?.evidence_end_ms;
  const src = apiUrl(`cg/images/${encodeURIComponent(revision)}/${encodeURIComponent(current.image_key)}`);
  return <div className="cg-timeline" ref={timeline}>
    <div className="cg-timeline-heading">
      <strong>关键帧时间轴</strong>
      <span>{index + 1} / {data.frames.length} · {formatCgTimestamp(current.time_ms)} / {formatCgTimestamp(data.duration_ms)}</span>
    </div>
    {from != null && to != null && from < to && <div className="cg-action-range">
      <button type="button" className="text-button" onClick={() => setIndex(nearestCgFrame(data.frames, from))}>
        动作起点 {formatCgTimestamp(from)}
      </button>
      <button type="button" className="text-button" onClick={() => setIndex(nearestCgFrame(data.frames, to))}>
        动作终点 {formatCgTimestamp(to)}
      </button>
    </div>}
    <button type="button" className="cg-frame-image" aria-label="放大当前镜头"
      onClick={() => preview({ src, filename: item.filename, version: item.version, hit: current })}>
      <img src={src} alt={current.description} />
      <span className="cg-preview-icon" aria-hidden="true">⤢</span>
    </button>
    <input className="cg-timeline-range" type="range" min={0} max={Math.max(data.duration_ms, current.time_ms, 1)}
      aria-valuetext={formatCgTimestamp(current.time_ms)}
      onKeyDown={event => {
        const delta = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1 }[event.key];
        if (delta) {
          event.preventDefault();
          setIndex(Math.max(0, Math.min(data.frames.length - 1, index + delta)));
        }
      }}
      value={current.time_ms} aria-label="选择素材时间" onChange={event =>
        setIndex(nearestCgFrame(data.frames, Number(event.target.value)))} />
    <div className="cg-timeline-controls">
      <button type="button" className="text-button" disabled={index === 0} onClick={() => setIndex(index - 1)}>← 上一镜头</button>
      <button type="button" className="text-button" disabled={index === data.frames.length - 1} onClick={() => setIndex(index + 1)}>下一镜头 →</button>
      <button type="button" className="text-button" disabled={index === original} onClick={() => setIndex(original)}>回到命中帧</button>
    </div>
    <div className="cg-timeline-thumbnails" aria-label="附近关键帧" ref={strip}>
      {data.frames.slice(start, end).map((frame, offset) => {
        const position = start + offset;
        const src = apiUrl(`cg/images/${encodeURIComponent(revision)}/${encodeURIComponent(frame.image_key)}`);
        return <button type="button" key={frame.image_key} aria-pressed={position === index}
          aria-label={`选择 ${formatCgTimestamp(frame.time_ms)} 的截图`}
          onClick={() => position === index ? preview({ src, filename: item.filename, version: item.version, hit: frame }) : setIndex(position)}>
          <img src={src} alt="" loading="lazy" decoding="async" />
          <time>{formatCgTimestamp(frame.time_ms)}</time>
        </button>;
      })}
    </div>
    <p className="cg-timeline-description">{current.description || '此处暂无画面描述'}</p>
    {current.caption && <p className="cg-timeline-caption">字幕 · {current.caption}</p>}
    <div className="cg-copy-actions">
      <button type="button" className="text-button" onClick={() => copy(formatCgTimestamp(current.time_ms))}>复制时间</button>
      <button type="button" className="text-button" onClick={() => copy(formatCgMaterial(item.filename, item.version, current.time_ms, current.description))}>复制素材信息</button>
    </div>
    {target?.mission_id && (target.line_id || target.location === 'context') &&
      <button type="button" className="text-button cg-story-link" onClick={event => openStory(target, event.currentTarget)}>
        查看剧情 {target.location === 'context' ? '· 剧情上下文' : ''} →
      </button>}
  </div>;
}
