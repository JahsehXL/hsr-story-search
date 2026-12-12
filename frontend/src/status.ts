import type { Status } from './types.ts';

// Admin status already includes job progress, so both views share one timer.
export function statusPollDelay(status: Status | null, settingsOpen: boolean): number {
  if (!status) return 6000;
  if (status.jobs?.some(job => job.status === 'queued' || job.status === 'running')) return 2500;
  return settingsOpen ? 10000 : 30000;
}

export function pollWhileVisible(refresh: () => Promise<unknown>, pollDelay: number) {
  let stopped = false;
  let pending = false;
  let timer: number | undefined;
  function schedule() {
    if (!stopped && !document.hidden) timer = setTimeout(poll, pollDelay);
  }
  async function poll() {
    if (pending || stopped || document.hidden) return;
    pending = true;
    try { await refresh(); } catch { /* Retry after the next interval. */ }
    finally { pending = false; schedule(); }
  }
  function onVisibilityChange() {
    clearTimeout(timer);
    if (!document.hidden) void poll();
  }
  schedule();
  document.addEventListener('visibilitychange', onVisibilityChange);
  return () => {
    stopped = true;
    clearTimeout(timer);
    document.removeEventListener('visibilitychange', onVisibilityChange);
  };
}
