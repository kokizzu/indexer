<script>
  import { onDestroy, onMount } from 'svelte';
  import { activeTab } from '../_states/activeTab.js';
  import { formatBytes } from '../_helpers/xFormatter.js';
  import { isMediaOpsPollingEnabled, reconcileMediaOpsPolling } from '../_helpers/mediaOpsPolling.js';

  let snapshot = { run: {}, runs: [], queues: [], items: [] };
  let loading = true;
  let error = '';
  let timer = null;
  let mounted = false;
  let refreshing = false;
  let starting = false;
  let integrityStarting = false;
  let selectedIntegrityRunId = '';
  let integrityDetailsLoading = false;
  let integrityDetailsError = '';
  let progressRequest = null;

  async function refresh(runId = selectedIntegrityRunId) {
    if (!isMediaOpsPollingEnabled($activeTab, document.visibilityState, document.hasFocus()) || refreshing) return;
    refreshing = true;
    const controller = new AbortController();
    progressRequest = controller;
    try {
      const query = runId ? `?runId=${encodeURIComponent(runId)}` : '';
      const response = await fetch(`/api/media-ops/progress${query}`, { signal: controller.signal });
      const body = await response.text();
      if (progressRequest !== controller) return;
      if (!response.ok) throw new Error(body || `HTTP ${response.status}`);
      snapshot = body ? JSON.parse(body) : { run: {}, runs: [], queues: [], items: [] };
      integrityDetailsError = '';
      error = '';
    } catch (err) {
      if (progressRequest === controller && err?.name !== 'AbortError') {
        error = String(err?.message || err);
        integrityDetailsError = runId ? error : '';
      }
    } finally {
      if (progressRequest === controller) {
        progressRequest = null;
        loading = false;
        integrityDetailsLoading = false;
        refreshing = false;
      }
    }
  }

  async function startSort() {
    if (starting || qbtActive) return;
    starting = true;
    try {
      const response = await fetch('/api/media-ops/start', { method: 'POST' });
      const body = await response.text();
      const data = body ? JSON.parse(body) : {};
      if (!response.ok && response.status !== 409) throw new Error(data.error || `HTTP ${response.status}`);
      if (data.run) snapshot = data;
      error = '';
    } catch (err) {
      error = String(err?.message || err);
    } finally {
      starting = false;
      if ($activeTab === 'mediaOps') refresh();
    }
  }

  async function startIntegrityCheck() {
    if (integrityStarting || integrityActiveRun) return;
    integrityStarting = true;
    try {
      const response = await fetch('/api/media-ops/integrity/start', { method: 'POST' });
      const body = await response.text();
      const data = body ? JSON.parse(body) : {};
      if (!response.ok && response.status !== 409) throw new Error(data.error || `HTTP ${response.status}`);
      if (data.run) {
        progressRequest?.abort();
        progressRequest = null;
        refreshing = false;
        snapshot = data;
        if (data.run.queueName === 'integrity-check' && data.run.id) {
          selectedIntegrityRunId = String(data.run.id);
        }
      }
      error = '';
    } catch (err) {
      error = String(err?.message || err);
    } finally {
      integrityStarting = false;
      if ($activeTab === 'mediaOps') refresh();
    }
  }

  function selectIntegrityRun(runId) {
    const nextRunId = selectedIntegrityRunId === String(runId) ? '' : String(runId);
    selectedIntegrityRunId = nextRunId;
    integrityDetailsLoading = Boolean(nextRunId);
    integrityDetailsError = '';
    progressRequest?.abort();
    progressRequest = null;
    refreshing = false;
    if ($activeTab === 'mediaOps') refresh(nextRunId);
  }

  function updatePolling(activeTabName) {
    if (!mounted) return;
    const visibilityState = document.visibilityState;
    const hasFocus = document.hasFocus();
    const pollingEnabled = isMediaOpsPollingEnabled(activeTabName, visibilityState, hasFocus);
    if (pollingEnabled && timer === null) {
      refresh();
    } else if (!pollingEnabled) {
      progressRequest?.abort();
    }
    timer = reconcileMediaOpsPolling(activeTabName, timer, refresh, window, visibilityState, hasFocus);
  }

  function onVisibilityChange() {
    updatePolling($activeTab);
  }

  function onWindowFocusChange() {
    updatePolling($activeTab);
  }

  $: if (mounted) updatePolling($activeTab);
  $: runs = snapshot?.runs || [];
  $: queues = snapshot?.queues || [];
  $: activeRuns = runs.filter((recent) => recent.status === 'running' || recent.status === 'queued');
  $: activeSortRun = activeRuns.find((recent) => recent.queueName === 'qbt-sort');
  $: integrityActiveRun = activeRuns.find((recent) => recent.queueName === 'integrity-check');
  $: qbtActive = Boolean(activeSortRun);
  $: run = activeSortRun || runs.find((recent) => recent.queueName === 'qbt-sort') || snapshot?.run || {};
  $: selectedIntegrityRun = runs.find((recent) => String(recent.id) === selectedIntegrityRunId) ||
    (String(snapshot?.run?.id || '') === selectedIntegrityRunId ? snapshot?.run : null);
  $: viewRun = selectedIntegrityRun || run;
  $: items = snapshot?.items || [];
  $: verified = Number(viewRun.verified || 0);
  $: processed = verified + Number(viewRun.moved || 0) + Number(viewRun.deleted || 0) + Number(viewRun.held || 0) + Number(viewRun.failed || 0);
  $: percent = Number(viewRun.total || 0) ? Math.min(100, processed * 100 / Number(viewRun.total)) : 0;
  $: phase = viewRun.phase || viewRun.status || 'idle';

  function timestamp(value) {
    if (!value) return '-';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  function elapsed(value) {
    const start = Date.parse(value?.claimedAt || value?.startedAt || '');
    if (!Number.isFinite(start)) return '-';
    const finish = Date.parse(value?.finishedAt || '') || Date.now();
    const seconds = Math.max(0, Math.floor((finish - start) / 1000));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m ${remainder}s` : `${remainder}s`;
  }

  function queueLabel(name) {
    return ({ 'qbt-sort': 'qB sorting', 'index-sync': 'ClickHouse sync', 'integrity-check': 'Video integrity' })[name] || name;
  }

  function taskLabel(name) {
    return ({ 'full-video-decode': 'Full video decode' })[name] || name;
  }

  onMount(() => {
    mounted = true;
    document.addEventListener('visibilitychange', onVisibilityChange);
    window.addEventListener('blur', onWindowFocusChange);
    window.addEventListener('focus', onWindowFocusChange);
  });

  onDestroy(() => {
    document.removeEventListener('visibilitychange', onVisibilityChange);
    window.removeEventListener('blur', onWindowFocusChange);
    window.removeEventListener('focus', onWindowFocusChange);
    progressRequest?.abort();
    if (timer !== null) window.clearInterval(timer);
  });
</script>

<section id="tab-mediaOps" class:active={$activeTab === 'mediaOps'} class="tabPane">
  <header class="mediaOpsHeader">
    <div>
      <h1>Media Ops</h1>
      <div class="muted">{taskLabel(viewRun.task) || 'No sorter run recorded'} · {viewRun.status || 'idle'}</div>
    </div>
    <div class="mediaOpsActions">
      <button class="startButton" onclick={startSort} disabled={starting || qbtActive}>{starting ? 'Starting…' : qbtActive ? activeSortRun.status === 'queued' ? 'Sort queued' : 'Sort running' : 'Start sort'}</button>
      <button class="startButton" onclick={startIntegrityCheck} disabled={integrityStarting || Boolean(integrityActiveRun)}>{integrityStarting ? 'Queueing check…' : integrityActiveRun ? integrityActiveRun.status === 'queued' ? 'Video check queued' : 'Video check running' : 'Check videos'}</button>
      <button class="refreshButton" onclick={() => refresh()} disabled={refreshing} aria-label="Refresh progress" title="Refresh progress">↻</button>
    </div>
  </header>

  {#if error}
    <div class="mediaOpsError">{error}</div>
  {/if}
  {#if snapshot?.syncError}
    <div class="mediaOpsError">Path index sync pending: {snapshot.syncError}</div>
  {/if}

  <section class="mediaOpsCurrent" aria-live="polite">
    {#if activeRuns.length}
      {#each activeRuns as active (active.id)}
        <div class="mediaOpsActiveRun">
          <strong>{queueLabel(active.queueName)} · {active.phase || active.status}</strong>
          <span class="currentTitle">{active.currentItem || 'Queue worker active'}</span>
          <span class="muted">{active.lastError || active.activity || 'Waiting for worker activity'} · {elapsed(active)}</span>
        </div>
      {/each}
    {:else}
      <strong>{phase}</strong>
      <div class="muted">{viewRun.activity || viewRun.lastError || 'No active job'}</div>
    {/if}
    {#if snapshot?.message}<div class="muted">{snapshot.message}</div>{/if}
  </section>

  <section class="mediaOpsMetrics" aria-label="Media operation totals">
    <div><span>Verified</span><strong>{verified}</strong></div>
    <div><span>Moved</span><strong>{viewRun.moved || 0}</strong></div>
    <div><span>Deleted</span><strong>{viewRun.deleted || 0}</strong></div>
    <div><span>Running</span><strong>{viewRun.running || 0}</strong></div>
    <div><span>Pending</span><strong>{viewRun.pending || 0}</strong></div>
    <div><span>Held</span><strong>{viewRun.held || 0}</strong></div>
    <div><span>Failed</span><strong>{viewRun.failed || 0}</strong></div>
    <div><span>Index sync</span><strong>{snapshot?.pendingIndexSync || 0}</strong></div>
  </section>

  <div class="mediaOpsProgress" aria-label={`${percent.toFixed(1)} percent complete`}>
    <div style={`width:${percent.toFixed(1)}%`}></div>
  </div>
  <div class="mediaOpsMeta">
    <span>{processed} / {viewRun.total || 0} processed</span>
    <span>Elapsed {elapsed(viewRun)}</span>
    <span>Updated {timestamp(viewRun.updatedAt)}</span>
  </div>

  <section class="mediaOpsSection">
    <h2>Queue lanes</h2>
    <div class="mediaOpsTableWrap mediaOpsQueueWrap">
      <table class="mediaOpsTable">
        <thead><tr><th>Lane</th><th>Queued</th><th>Running</th><th>Completed</th><th>Partial</th><th>Failed</th></tr></thead>
        <tbody>
          {#if !queues.length}
            <tr><td colspan="6" class="mediaOpsEmpty">No queued work</td></tr>
          {:else}
            {#each queues as queue (queue.name)}
              <tr>
                <td>{queueLabel(queue.name)}</td><td>{queue.queued}</td><td>{queue.running}</td>
                <td>{queue.completed}</td><td>{queue.partial}</td><td>{queue.failed}</td>
              </tr>
            {/each}
          {/if}
        </tbody>
      </table>
    </div>
  </section>

  <section class="mediaOpsSection">
    <h2>Recent runs</h2>
    <div class="mediaOpsTableWrap mediaOpsRunsWrap">
      <table class="mediaOpsTable">
        <thead><tr><th>Task</th><th>Lane</th><th>Status</th><th>Elapsed</th><th>Activity / error</th><th>Items</th></tr></thead>
        <tbody>
          {#if !runs.length}
            <tr><td colspan="6" class="mediaOpsEmpty">No runs recorded</td></tr>
          {:else}
            {#each runs as recent (recent.id)}
              <tr>
                <td>{taskLabel(recent.task) || recent.id}</td><td>{queueLabel(recent.queueName || '')}</td>
                <td><span class={`state state-${recent.status}`}>{recent.status}</span></td>
                <td class="nowrap">{elapsed(recent)}</td><td>{recent.lastError || recent.activity || '-'}</td>
                <td>{#if recent.queueName === 'integrity-check'}<button class="detailsButton" type="button" aria-pressed={selectedIntegrityRunId === String(recent.id)} onclick={() => selectIntegrityRun(recent.id)}>{selectedIntegrityRunId === String(recent.id) ? 'Hide details' : 'Show details'}</button>{:else}-{/if}</td>
              </tr>
            {/each}
          {/if}
        </tbody>
      </table>
    </div>
  </section>

  <section class="mediaOpsSection" aria-label={selectedIntegrityRun ? 'Video integrity items' : 'Media operation items'}>
    <h2>{selectedIntegrityRun ? `Video integrity · ${taskLabel(selectedIntegrityRun.task)}` : 'Media operation items'}</h2>
    <div class="mediaOpsTableWrap">
      <table class="mediaOpsTable">
        <thead>
          <tr><th>Title</th><th>State</th><th>Category</th><th>Size</th><th>Source → Destination</th><th>Details</th></tr>
        </thead>
        <tbody>
          {#if loading && !items.length}
            <tr><td colspan="6" class="mediaOpsEmpty">Loading progress…</td></tr>
          {:else if selectedIntegrityRunId && integrityDetailsLoading}
            <tr><td colspan="6" class="mediaOpsEmpty">Loading video-check items…</td></tr>
          {:else if selectedIntegrityRunId && integrityDetailsError}
            <tr><td colspan="6" class="mediaOpsEmpty">Could not load video-check items: {integrityDetailsError}</td></tr>
          {:else if !items.length}
            <tr><td colspan="6" class="mediaOpsEmpty">No media operations recorded</td></tr>
          {:else}
            {#each items as item (item.id)}
              <tr>
                <td>{item.title || item.id}</td>
                <td><span class={`state state-${item.state}`}>{item.state}</span></td>
                <td>{item.category || '-'}</td>
                <td class="nowrap">{formatBytes(item.sizeBytes || 0)}</td>
                <td class="pathCell"><div>{item.sourcePath || '-'}</div><div>{item.destinationPath || '-'}</div></td>
                <td>{item.error || item.reason || '-'}</td>
              </tr>
            {/each}
          {/if}
        </tbody>
      </table>
    </div>
  </section>
</section>

<style>
  .mediaOpsHeader { display:flex; align-items:center; justify-content:space-between; gap:16px; margin-bottom:10px; }
  .mediaOpsHeader h1 { margin:0 0 5px; font-size:26px; }
  .mediaOpsActions { display:flex; align-items:center; gap:8px; flex-wrap:wrap; justify-content:flex-end; }
  .startButton { min-height:36px; padding:0 12px; }
  .detailsButton { min-height:30px; padding:0 9px; }
  .muted, .mediaOpsMeta, .mediaOpsMetrics span { color:var(--muted); }
  .refreshButton { width:36px; height:36px; padding:0; font-size:20px; line-height:1; }
  .mediaOpsCurrent { display:flex; align-items:baseline; flex-wrap:wrap; gap:8px 14px; min-height:38px; padding:8px 0 12px; border-bottom:1px solid var(--line); }
  .mediaOpsCurrent strong { text-transform:capitalize; }
  .mediaOpsCurrent .muted { min-width:0; overflow-wrap:anywhere; }
  .mediaOpsActiveRun { display:flex; align-items:baseline; flex-wrap:wrap; gap:5px 12px; width:100%; }
  .currentTitle { font-weight:600; overflow-wrap:anywhere; }
  .mediaOpsMetrics { display:grid; grid-template-columns:repeat(8,minmax(0,1fr)); gap:8px; margin-top:12px; }
  .mediaOpsMetrics > div { min-width:0; border:1px solid var(--line); padding:10px 12px; display:flex; flex-direction:column; gap:4px; }
  .mediaOpsMetrics span { font-size:12px; }
  .mediaOpsMetrics strong { font-size:18px; font-variant-numeric:tabular-nums; }
  .mediaOpsProgress { margin-top:14px; height:8px; background:var(--line); overflow:hidden; }
  .mediaOpsProgress > div { height:100%; background:var(--accent); transition:width .2s ease; }
  .mediaOpsMeta { display:flex; justify-content:space-between; gap:12px; margin:7px 0 14px; font-size:12px; }
  .mediaOpsSection { margin:14px 0; }
  .mediaOpsSection h2 { margin:0 0 6px; font-size:15px; font-weight:600; }
  .mediaOpsQueueWrap, .mediaOpsRunsWrap { max-height:220px; }
  .mediaOpsTableWrap { overflow:auto; max-height:calc(100vh - 310px); border-top:1px solid var(--line); }
  .mediaOpsTable { width:100%; border-collapse:collapse; font-size:13px; }
  .mediaOpsTable th, .mediaOpsTable td { padding:9px 10px; border-bottom:1px solid var(--line); text-align:left; vertical-align:top; }
  .mediaOpsTable th { position:sticky; top:0; background:var(--panel); z-index:1; }
  .pathCell { min-width:260px; max-width:420px; overflow-wrap:anywhere; color:var(--muted); font-size:12px; }
  .pathCell div + div { margin-top:3px; color:var(--ink); }
  .nowrap { white-space:nowrap; }
  .state { display:inline-block; min-width:52px; text-transform:uppercase; font-size:11px; }
  .state-moved, .state-deleted, .state-done, .state-verified { color:#35a879; }
  .state-failed { color:#db5363; }
  .state-held { color:#d79d42; }
  .mediaOpsEmpty { color:var(--muted); text-align:center !important; padding:30px !important; }
  .mediaOpsError { border-left:3px solid #db5363; padding:9px 12px; margin:8px 0; overflow-wrap:anywhere; }
  @media (max-width:900px) { .mediaOpsMetrics { grid-template-columns:repeat(4,minmax(0,1fr)); } .mediaOpsTableWrap { max-height:none; } }
  @media (max-width:560px) { .mediaOpsHeader { align-items:flex-start; } .mediaOpsMetrics { grid-template-columns:repeat(2,minmax(0,1fr)); } .mediaOpsMeta { flex-direction:column; } }
</style>
