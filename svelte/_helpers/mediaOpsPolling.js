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
