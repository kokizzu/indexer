// Polls arrive in update order. Preserve history order, but anchor active lanes.
export function orderMediaRuns(runs) {
  function rank(run) {
    if (run.status !== 'running' && run.status !== 'queued') return 3;
    if (run.queueName === 'qbt-sort') return 0;
    if (run.queueName === 'integrity-check') return 1;
    return 2;
  }
  return [...runs].sort((a, b) => {
    const delta = rank(a) - rank(b);
    if (delta || rank(a) === 3) return delta;
    return String(a.queueName).localeCompare(String(b.queueName)) ||
      Number(b.status === 'running') - Number(a.status === 'running') ||
      String(a.id).localeCompare(String(b.id));
  });
}

export function isMediaOpsPollingEnabled(activeTab, visibilityState, hasFocus = true) {
  return activeTab === 'mediaOps' && visibilityState === 'visible' && hasFocus;
}

export function reconcileMediaOpsPolling(activeTab, timer, refresh, scheduler, visibilityState, hasFocus = true) {
  if (isMediaOpsPollingEnabled(activeTab, visibilityState, hasFocus) && timer === null) {
    return scheduler.setInterval(refresh, 3000);
  }
  if (!isMediaOpsPollingEnabled(activeTab, visibilityState, hasFocus) && timer !== null) {
    scheduler.clearInterval(timer);
    return null;
  }
  return timer;
}
