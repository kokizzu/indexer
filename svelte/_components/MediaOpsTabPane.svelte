<script>
  import { onDestroy, onMount } from 'svelte';
  import { activeTab } from '../_states/activeTab.js';
  import { formatBytes } from '../_helpers/xFormatter.js';
  import { isMediaOpsPollingEnabled, orderMediaRuns, reconcileMediaOpsPolling } from '../_helpers/mediaOpsPolling.js';

  let snapshot = { run: {}, runs: [], queues: [], items: [], steps: [] };
  let loading = true;
  let error = '';
  let timer = null;
  let mounted = false;
  let refreshing = false;
  let starting = false;
  let hnimeStarting = false;
  let hnimeReplanning = false;
  let integrityStarting = false;
  let selectedRunId = '';
  let runDetailsLoading = false;
  let runDetailsError = '';
  let progressRequest = null;
  let changingLane = '';
  let laneError = '';

  async function changePause(queue) {
    if (changingLane) return;
    changingLane = queue.name;
    laneError = '';
    try {
      const response = await fetch('/api/media-ops/queue/pause', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ queue: queue.name, paused: !queue.paused })
      });
      if (!response.ok) throw new Error('Queue update failed: HTTP ' + response.status);
      const result = await response.json();
      progressRequest?.abort();
      progressRequest = null;
      refreshing = false;
      snapshot = { ...snapshot, queues: snapshot.queues.map(q =>
        q.name === result.queue ? { ...q, paused: result.paused } : q) };
      await refresh();
    } catch (err) {
      laneError = String(err?.message || err);
    } finally {
      changingLane = '';
    }
  }

  async function refresh(runId = selectedRunId) {
    if (!isMediaOpsPollingEnabled($activeTab, document.visibilityState, document.hasFocus()) || refreshing) return;
    refreshing = true;
    let followRunId = '';
    const controller = new AbortController();
    progressRequest = controller;
    try {
      const query = runId ? `?runId=${encodeURIComponent(runId)}` : '';
      const response = await fetch(`/api/media-ops/progress${query}`, { signal: controller.signal });
      const body = await response.text();
      if (progressRequest !== controller) return;
      if (!response.ok) throw new Error(body || `HTTP ${response.status}`);
      snapshot = body ? JSON.parse(body) : { run: {}, runs: [], queues: [], items: [], steps: [] };
      runDetailsError = '';
      error = '';
      if (!runId && !selectedRunId) {
        const activeSort = (snapshot.runs || []).find((recent) => recent.queueName === 'qbt-sort' && (recent.status === 'running' || recent.status === 'queued'));
        if (activeSort && String(snapshot.run?.id || '') !== String(activeSort.id)) {
          selectedRunId = String(activeSort.id);
          followRunId = selectedRunId;
          runDetailsLoading = true;
        }
      }
    } catch (err) {
      if (progressRequest === controller && err?.name !== 'AbortError') {
        error = String(err?.message || err);
        runDetailsError = runId ? error : '';
      }
    } finally {
      if (progressRequest === controller) {
        progressRequest = null;
        loading = false;
        runDetailsLoading = false;
        refreshing = false;
      }
    }
    if (followRunId && mounted && $activeTab === 'mediaOps') refresh(followRunId);
  }

  async function startSort() {
    if (starting || qbtActive) return;
    starting = true;
    try {
      const response = await fetch('/api/media-ops/start', { method: 'POST' });
      const body = await response.text();
      const data = body ? JSON.parse(body) : {};
      if (!response.ok && response.status !== 409) throw new Error(data.error || `HTTP ${response.status}`);
      if (data.run) {
        snapshot = data;
        if (data.run.id) selectedRunId = String(data.run.id);
      }
      error = '';
    } catch (err) {
      error = String(err?.message || err);
    } finally {
      starting = false;
      if ($activeTab === 'mediaOps') refresh();
    }
  }

  async function startHnimeSort() {
    if (hnimeStarting || qbtActive) return;
    hnimeStarting = true;
    try {
      const response = await fetch('/api/media-ops/hnime/start', { method: 'POST' });
      const body = await response.text();
      const data = body ? JSON.parse(body) : {};
      if (!response.ok && response.status !== 409) throw new Error(data.error || `HTTP ${response.status}`);
      if (data.run) {
        snapshot = data;
        if (data.run.id) selectedRunId = String(data.run.id);
      }
      error = '';
    } catch (err) {
      error = String(err?.message || err);
    } finally {
      hnimeStarting = false;
      if ($activeTab === 'mediaOps') refresh();
    }
  }

  async function replanHnime() {
    if (hnimeReplanning || !activeHnimeRun || activeHnimeRun.replanRequested) return;
    hnimeReplanning = true;
    try {
      const response = await fetch('/api/media-ops/hnime/replan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ runId: activeHnimeRun.id })
      });
      const body = await response.text();
      const data = body ? JSON.parse(body) : {};
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      snapshot = data;
      selectedRunId = String(data.run?.id || activeHnimeRun.id);
      error = '';
    } catch (err) {
      error = String(err?.message || err);
    } finally {
      hnimeReplanning = false;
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
        if (data.run.id) {
          selectedRunId = String(data.run.id);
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

  function selectRun(runId) {
    selectedRunId = String(runId);
    runDetailsLoading = true;
    runDetailsError = '';
    progressRequest?.abort();
    progressRequest = null;
    refreshing = false;
    if ($activeTab === 'mediaOps') refresh(selectedRunId);
  }

  function followLiveQueue() {
    selectedRunId = '';
    runDetailsLoading = true;
    runDetailsError = '';
    progressRequest?.abort();
    progressRequest = null;
    refreshing = false;
    if ($activeTab === 'mediaOps') refresh('');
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
  $: runs = orderMediaRuns(snapshot?.runs || []);
  $: queues = snapshot?.queues || [];
  $: steps = snapshot?.steps || [];
  $: activeRuns = runs.filter((recent) => recent.status === 'running' || recent.status === 'queued');
  $: activeSortRun = activeRuns.find((recent) => recent.queueName === 'qbt-sort');
  $: activeHnimeRun = activeRuns.find((recent) => recent.task === 'hnime-collection-sort' && recent.status === 'running');
  $: integrityActiveRun = activeRuns.find((recent) => recent.queueName === 'integrity-check');
  $: qbtActive = Boolean(activeSortRun);
  $: run = activeSortRun || runs.find((recent) => recent.queueName === 'qbt-sort') || snapshot?.run || {};
  $: selectedRun = runs.find((recent) => String(recent.id) === selectedRunId) ||
    (String(snapshot?.run?.id || '') === selectedRunId ? snapshot?.run : null);
  $: viewRun = selectedRun || run;
  $: items = snapshot?.items || [];
  $: verified = Number(viewRun.verified || 0);
  $: processed = verified + Number(viewRun.moved || 0) + Number(viewRun.deleted || 0) + Number(viewRun.held || 0) + Number(viewRun.failed || 0) + Number(viewRun.superseded || 0);
  $: percent = Number(viewRun.total || 0) ? Math.min(100, processed * 100 / Number(viewRun.total)) : 0;
  $: phase = viewRun.phase || viewRun.status || 'idle';
  $: activeStep = steps.find((step) => !isFinishedStep(step)) || null;
  $: slowestStep = steps.filter(isFinishedStep).reduce((slowest, step) => !slowest || Number(step.elapsedMs) > Number(slowest.elapsedMs) ? step : slowest, null);

  function timestamp(value) {
    if (!value) return '-';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
  }

  function elapsed(value) {
    const start = Date.parse(value?.claimedAt || value?.startedAt || '');
    if (!Number.isFinite(start)) return '-';
    const finishedAt = value?.finishedAt || '';
    const finish = finishedAt && !finishedAt.startsWith('0001-') ? Date.parse(finishedAt) : Date.now();
    const seconds = Math.max(0, Math.floor((finish - start) / 1000));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m ${remainder}s` : `${remainder}s`;
  }

  function duration(milliseconds) {
    if (milliseconds > 0 && milliseconds < 1000) return Math.round(milliseconds) + 'ms';
    const seconds = Math.max(0, Math.floor(Number(milliseconds || 0) / 1000));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remainder = seconds % 60;
    return hours ? `${hours}h ${minutes}m` : minutes ? `${minutes}m ${remainder}s` : `${remainder}s`;
  }

  function age(value) {
    const updated = Date.parse(value || '');
    if (!Number.isFinite(updated)) return '-';
    return duration(Math.max(0, Date.now() - updated));
  }

  function isFinishedStep(step) {
    const value = String(step?.finishedAt || '');
    return Boolean(value && !value.startsWith('0001-') && Number.isFinite(Date.parse(value)));
  }

  function queueLabel(name) {
    return ({ 'qbt-sort': 'qB sorting', 'index-sync': 'ClickHouse sync', 'integrity-check': 'Video integrity' })[name] || name;
  }

  function taskLabel(name) {
    return ({ 'full-video-decode': 'Full video decode', 'hnime-collection-sort': 'Hnime organization' })[name] || name;
  }

  function currentRunLabel(value) {
    const parts = [];
    if (value?.task === 'hnime-collection-sort') parts.push(taskLabel(value.task));
    parts.push(queueLabel(value?.queueName || ''));
    parts.push(value?.phase || value?.status || '');
    return parts.filter(Boolean).join(' · ');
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
      <div class="muted">{taskLabel(viewRun.task) || 'No sorter run recorded'} · {queueLabel(viewRun.queueName || '')} · {viewRun.status || 'idle'}</div>
    </div>
    <div class="mediaOpsActions">
      <button class="startButton" onclick={startSort} disabled={starting || qbtActive}>{starting ? 'Starting…' : qbtActive ? activeSortRun.status === 'queued' ? 'Sort queued' : 'Sort running' : 'Start sort'}</button>
      <button class="startButton" onclick={startHnimeSort} disabled={hnimeStarting || qbtActive} title={qbtActive ? 'A qB sorting run is already queued or running' : 'Organize Hnime downloads'}>{hnimeStarting ? 'Starting Hnime organization…' : qbtActive ? activeSortRun.status === 'queued' ? 'qB sort queued' : 'qB sort running' : 'Organize Hnime'}</button>
      {#if activeHnimeRun}
        <button class="startButton" onclick={replanHnime} disabled={hnimeReplanning || activeHnimeRun.replanRequested} title="Finish the current qB item, then rebuild the unapplied Hnime plan from live state">{hnimeReplanning ? 'Requesting replan…' : activeHnimeRun.replanRequested ? 'Replan requested…' : 'Replan Hnime'}</button>
      {/if}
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
          <strong>{currentRunLabel(active)}
            {#if queues.some(q => q.name === active.queueName && q.paused)}
              · {active.running ? 'Pausing after current work' : 'Paused'}
            {/if}
          </strong>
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

  <section class="mediaOpsDiagnosis" aria-label="Queue timing diagnosis">
    {#if activeStep}
      <div><strong>Current phase:</strong> {activeStep.phase} · {duration(activeStep.elapsedMs)} · last update {age(activeStep.updatedAt)} ago</div>
    {/if}
    {#if slowestStep}
      <div><strong>Longest completed phase:</strong> {slowestStep.phase} · {duration(slowestStep.elapsedMs)} · {slowestStep.activity || slowestStep.currentItem || 'No activity detail'}</div>
    {/if}
    {#if !activeStep && !slowestStep}
      <div class="muted">No phase timing recorded for this run</div>
    {/if}
  </section>

  <section class="mediaOpsMetrics" aria-label="Media operation totals">
    <div><span>Verified</span><strong>{verified}</strong></div>
    <div><span>Moved</span><strong>{viewRun.moved || 0}</strong></div>
    <div><span>Deleted</span><strong>{viewRun.deleted || 0}</strong></div>
    <div><span>Running</span><strong>{viewRun.running || 0}</strong></div>
    <div><span>Pending</span><strong>{viewRun.pending || 0}</strong></div>
    <div><span>Held</span><strong>{viewRun.held || 0}</strong></div>
    <div><span>Failed</span><strong>{viewRun.failed || 0}</strong></div>
    <div><span>Superseded</span><strong>{viewRun.superseded || 0}</strong></div>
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

  {#if snapshot?.followUps?.length}
    <section class="mediaOpsSection">
      <h2>After index sync</h2>
      <div class="mediaOpsTableWrap">
        <table class="mediaOpsTable">
          <colgroup><col style="width:24%"><col style="width:14%"><col style="width:12%"><col></colgroup>
          <thead><tr><th>Check</th><th>Status</th><th>Folders</th><th>Reason</th></tr></thead>
          <tbody>
            {#each snapshot.followUps as job}
              <tr><td>{job.lane === 'episode-coverage' ? 'Episode coverage' : 'English subtitles'}</td>
                <td>{job.state}</td><td>{job.scopes}</td>
                <td>{#if job.scope}<div class="muted">{job.scope}</div>{/if}{job.reason}</td></tr>
            {/each}
          </tbody>
        </table>
      </div>
    </section>
  {/if}

  <section class="mediaOpsSection">
    <h2>Item performance</h2>
    <div class="mediaOpsTableWrap">
      <table class="mediaOpsTable mediaOpsPerformance">
        <colgroup><col style="width:17%"><col style="width:11%"><col style="width:11%"><col><col><col><col><col><col><col style="width:18%"></colgroup>
        <thead><tr><th>Lane</th><th>Waiting</th><th>Active</th><th>Done 24h</th><th>Lifetime</th><th>Min</th><th>Median</th><th>Mean</th><th>Max</th><th>Throughput</th></tr></thead>
        <tbody>
          {#each queues as queue (queue.name)}
            <tr>
              <td>{queueLabel(queue.name)}</td>
              <td>{queue.waitingItems ?? '-'}
                {#if queue.waitingItems > 0}<div class="muted">Oldest {duration(queue.oldestWaitMs)}</div>{/if}
              </td>
              <td>{queue.currentItems ?? '-'}
                {#if queue.longestActiveMs > 0}<div class="muted">Longest {duration(queue.longestActiveMs)}</div>{/if}
              </td>
              <td>{queue.past24Items ?? '-'}</td><td>{queue.lifetimeItems ?? '-'}</td>
              {#each [queue.minElapsedMs, queue.medianElapsedMs, queue.averageElapsedMs, queue.maxElapsedMs] as ms}
                <td>{queue.timingSamples ? duration(ms) : '-'}</td>
              {/each}
              <td>
                {#if queue.currentFFmpegSpeedX > 0}<div>FFmpeg {queue.currentFFmpegSpeedX.toFixed(2)}x</div>{/if}
                {#if queue.currentMoveMiBPerSecond > 0 && queue.lastMoveMiBPerSecond != null}
                  <div>Moving {queue.currentMoveMiBPerSecond.toFixed(2)} MiB/s</div>
                {/if}
                {#if (queue.lastMoveMiBPerSecond ?? queue.currentMoveMiBPerSecond) > 0}
                  <div>Last move {(queue.lastMoveMiBPerSecond ?? queue.currentMoveMiBPerSecond).toFixed(2)} MiB/s</div>
                {:else if !queue.currentFFmpegSpeedX && !queue.currentMoveMiBPerSecond}
                  -
                {/if}
              </td>
            </tr>
          {:else}
            <tr><td colspan="9" class="mediaOpsEmpty">No item history</td></tr>
          {/each}
        </tbody>
      </table>
    </div>
  </section>

  <section class="mediaOpsSection">
    <h2>Queue lanes</h2>
    {#if laneError}<div class="mediaOpsError" role="alert">{laneError}</div>{/if}
    <div class="mediaOpsTableWrap mediaOpsQueueWrap">
      <table class="mediaOpsTable mediaOpsQueueTable">
        <colgroup><col style="width:25%"><col style="width:10%"><col style="width:10%"><col style="width:14%"><col style="width:13%"><col style="width:13%"><col style="width:15%"></colgroup>
        <thead><tr><th>Lane</th><th>Queued</th><th>Running</th><th>Completed</th><th>Partial</th><th>Failed</th><th>Interrupted</th></tr></thead>
        <tbody>
          {#if !queues.length}
            <tr><td colspan="7" class="mediaOpsEmpty">No queued work</td></tr>
          {:else}
            {#each queues as queue (queue.name)}
              <tr>
                <td>
                  <div class="laneControl">
                    {queueLabel(queue.name)}
                    {#if queue.name === 'qbt-sort' || queue.name === 'integrity-check'}
                      <button class="detailsButton" type="button" disabled={Boolean(changingLane)}
                        aria-label={(queue.paused ? 'Resume ' : 'Pause ') + queueLabel(queue.name)}
                        title={queue.paused ? 'Resume this queue' : 'Finish active items before pausing this queue'}
                        onclick={() => changePause(queue)}>{queue.paused ? 'Resume' : 'Pause'}</button>
                    {/if}
                  </div>
                </td><td>{queue.queued}</td><td>{queue.running}</td>
                <td>{queue.completed}</td><td>{queue.partial}</td><td>{queue.failed}</td><td>{queue.interrupted}</td>
              </tr>
            {/each}
          {/if}
        </tbody>
      </table>
    </div>
  </section>

  <section class="mediaOpsSection">
    <h2>Run steps</h2>
    {#if runDetailsLoading}
      <div class="mediaOpsEmpty">Loading run details…</div>
    {:else if runDetailsError}
      <div class="mediaOpsError">Could not load run details: {runDetailsError}</div>
    {:else if !steps.length}
      <div class="mediaOpsEmpty">No phase timing recorded for this run</div>
    {:else}
      <div class="mediaOpsTableWrap mediaOpsTimelineWrap">
        <table class="mediaOpsTable mediaOpsTimelineTable">
          <colgroup><col style="width:4%"><col style="width:11%"><col style="width:9%"><col style="width:8%"><col style="width:24%"><col style="width:32%"><col style="width:12%"></colgroup>
          <thead><tr><th>#</th><th>Phase</th><th>Status</th><th>Duration</th><th>Item</th><th>Activity / error</th><th>Last update</th></tr></thead>
          <tbody>
            {#each steps as step (step.id)}
              <tr>
                <td>{step.sequence}</td><td>{step.phase}</td>
                <td><span class={`state state-${step.status}`}>{step.status}</span></td>
                <td class="nowrap">{duration(step.elapsedMs)}</td><td>{step.currentItem || '-'}</td>
                <td>{step.lastError || step.activity || '-'}</td><td class="nowrap">{timestamp(step.updatedAt)}</td>
              </tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  </section>

  <section class="mediaOpsSection">
    <h2>Recent runs</h2>
    <div class="mediaOpsTableWrap mediaOpsRunsWrap">
      <table class="mediaOpsTable mediaOpsRunsTable">
        <colgroup><col style="width:22%"><col style="width:12%"><col style="width:10%"><col style="width:10%"><col style="width:34%"><col style="width:12%"></colgroup>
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
                <td><button class="detailsButton" type="button" aria-pressed={selectedRunId === String(recent.id)} onclick={() => selectRun(recent.id)}>{selectedRunId === String(recent.id) ? 'Viewing' : 'Details'}</button></td>
              </tr>
            {/each}
          {/if}
        </tbody>
      </table>
    </div>
  </section>

  <section class="mediaOpsSection" aria-label="Selected run items">
    <div class="mediaOpsSectionTitle">
      <h2>{taskLabel(viewRun.task) || 'Media operation'} items</h2>
      {#if selectedRunId}<button class="detailsButton" type="button" onclick={followLiveQueue}>Follow active queue</button>{/if}
    </div>
    <div class="mediaOpsTableWrap">
      <table class="mediaOpsTable mediaOpsItemsTable">
        <colgroup><col style="width:25%"><col style="width:9%"><col style="width:10%"><col style="width:10%"><col style="width:28%"><col style="width:18%"></colgroup>
        <thead>
          <tr><th>Title</th><th>State</th><th>Category</th><th>Size</th><th>Source → Destination</th><th>Details</th></tr>
        </thead>
        <tbody>
          {#if loading && !items.length}
            <tr><td colspan="6" class="mediaOpsEmpty">Loading progress…</td></tr>
          {:else if selectedRunId && runDetailsLoading}
            <tr><td colspan="6" class="mediaOpsEmpty">Loading run items…</td></tr>
          {:else if selectedRunId && runDetailsError}
            <tr><td colspan="6" class="mediaOpsEmpty">Could not load run items: {runDetailsError}</td></tr>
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
  .laneControl { display:flex; align-items:center; justify-content:space-between; gap:6px; flex-wrap:wrap; }
  .muted, .mediaOpsMeta, .mediaOpsMetrics span { color:var(--muted); }
  .refreshButton { width:36px; height:36px; padding:0; font-size:20px; line-height:1; }
  .mediaOpsCurrent { display:flex; align-items:baseline; flex-wrap:wrap; gap:8px 14px; min-height:38px; padding:8px 0 12px; border-bottom:1px solid var(--line); }
  .mediaOpsCurrent strong { text-transform:capitalize; }
  .mediaOpsCurrent .muted { min-width:0; overflow-wrap:anywhere; }
  .mediaOpsActiveRun { display:flex; align-items:baseline; flex-wrap:wrap; gap:5px 12px; width:100%; }
  .currentTitle { font-weight:600; overflow-wrap:anywhere; }
  .mediaOpsMetrics { display:grid; grid-template-columns:repeat(9,minmax(0,1fr)); gap:8px; margin-top:12px; }
  .mediaOpsMetrics > div { min-width:0; border:1px solid var(--line); padding:10px 12px; display:flex; flex-direction:column; gap:4px; }
  .mediaOpsMetrics span { font-size:12px; }
  .mediaOpsMetrics strong { font-size:18px; font-variant-numeric:tabular-nums; }
  .mediaOpsProgress { margin-top:14px; height:8px; background:var(--line); overflow:hidden; }
  .mediaOpsProgress > div { height:100%; background:var(--accent); transition:width .2s ease; }
  .mediaOpsMeta { display:flex; justify-content:space-between; gap:12px; margin:7px 0 14px; font-size:12px; }
  .mediaOpsSection { margin:14px 0; }
  .mediaOpsSection h2 { margin:0 0 6px; font-size:15px; font-weight:600; }
  .mediaOpsSectionTitle { display:flex; align-items:center; justify-content:space-between; gap:10px; }
  .mediaOpsQueueWrap, .mediaOpsRunsWrap, .mediaOpsTimelineWrap { max-height:260px; }
  .mediaOpsDiagnosis { display:flex; flex-wrap:wrap; gap:6px 18px; padding:8px 0; font-size:12px; border-bottom:1px solid var(--line); }
  .mediaOpsTableWrap { overflow:auto; max-height:calc(100vh - 310px); border-top:1px solid var(--line); }
  .mediaOpsTable { width:100%; min-width:760px; table-layout:fixed; border-collapse:collapse; font-size:13px; }
  .mediaOpsPerformance { min-width:1240px; font-variant-numeric:tabular-nums; }
  .mediaOpsTimelineTable, .mediaOpsRunsTable, .mediaOpsItemsTable { min-width:1080px; }
  .mediaOpsTable th, .mediaOpsTable td { padding:9px 10px; border-bottom:1px solid var(--line); text-align:left; vertical-align:top; overflow-wrap:anywhere; }
  .mediaOpsTable th { position:sticky; top:0; background:var(--panel); z-index:1; }
  .pathCell { color:var(--muted); font-size:12px; }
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
