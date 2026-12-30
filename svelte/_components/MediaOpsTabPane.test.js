import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { compile } from 'svelte/compiler';
import { orderMediaRuns } from '../_helpers/mediaOpsPolling.js';

test('active lanes do not jump when the most recent worker changes', () => {
  const sort = { id: 'b', queueName: 'qbt-sort', status: 'running' };
  const check = { id: 'a', queueName: 'integrity-check', status: 'running' };
  const done = { id: 'c', status: 'completed' };
  const older = { id: 'd', status: 'failed' };
  const input = [done, check, sort, older];
  assert.deepEqual(orderMediaRuns(input), [sort, check, done, older]);
  assert.deepEqual(input, [done, check, sort, older]);
  assert.deepEqual(orderMediaRuns([sort, done, check, older]), [sort, check, done, older]);
  assert.match(source, /runs = orderMediaRuns\(snapshot/);
});

const componentPath = new URL('./MediaOpsTabPane.svelte', import.meta.url);
const source = readFileSync(componentPath, 'utf8');

test('item statistics distinguish live FFmpeg from previous move rate', () => {
  for (const field of ['currentItems', 'lifetimeItems', 'past24Items', 'minElapsedMs',
    'medianElapsedMs', 'averageElapsedMs', 'maxElapsedMs', 'currentFFmpegSpeedX',
    'lastMoveMiBPerSecond', 'currentMoveMiBPerSecond', 'waitingItems', 'oldestWaitMs', 'longestActiveMs']) {
    assert.ok(source.includes('queue.' + field), field);
  }
});

test('follow-up reviews identify the folder and reason', () => {
  assert.ok(source.includes('{job.scope}'));
  assert.ok(source.includes('{job.reason}'));
});

test('pause controls send an explicit state and never pause index sync', () => {
  assert.ok(source.includes("fetch('/api/media-ops/queue/pause'"));
  assert.ok(source.includes("queue.name === 'qbt-sort' || queue.name === 'integrity-check'"));
  assert.ok(source.includes('JSON.stringify({ queue: queue.name, paused: !queue.paused })'));
  assert.ok(source.includes("queue.paused ? 'Resume' : 'Pause'"));
});

test('Media Ops pane compiles with queue controls and a phase timeline', () => {
  const compiled = compile(source, { filename: componentPath.pathname, generate: 'client' });
  assert.ok(compiled.js.code.length > 0);
  assert.match(source, /fetch\('\/api\/media-ops\/integrity\/start',\s*\{\s*method:\s*'POST'\s*\}\)/);
  assert.match(source, /queueName === 'integrity-check'/);
  assert.match(source, /full-video-decode': 'Full video decode'/);
  assert.match(source, /mediaOpsTimelineWrap/);
  assert.match(source, /mediaOpsTimelineTable/);
  assert.match(source, /<colgroup>[\s\S]*?<\/colgroup>/);
  assert.match(source, /table-layout:\s*fixed/);
  assert.match(source, /mediaOpsTimelineTable[\s\S]*?Activity \/ error/);
  assert.match(source, /Longest completed phase/);
  assert.match(source, /steps\s*=\s*snapshot\?\.steps/);
  assert.match(source, /<th>Interrupted<\/th>/);
  assert.match(source, /queue\.interrupted/);
  assert.match(source, /snapshot\?\.message/);
});

test('run details fetch any selected queue and prefer the active qB run', () => {
  const refreshHandler = source.match(/async function refresh\([\s\S]*?\n  async function startSort\(\)/)?.[0] || '';
  const startHandler = source.match(/async function startIntegrityCheck\([\s\S]*?\n  function selectRun\(/)?.[0] || '';

  assert.match(refreshHandler, /runId\s*=\s*selectedRunId/);
  assert.match(refreshHandler, /\?runId=\$\{encodeURIComponent\(runId\)\}/);
  assert.match(refreshHandler, /recent\.queueName === 'qbt-sort'/);
  assert.doesNotMatch(refreshHandler, /integrity\/start/);
  assert.match(startHandler, /method:\s*'POST'/);
  assert.match(source, /aria-pressed=\{selectedRunId === String\(recent\.id\)\}/);
  assert.match(source, /onclick=\{\(\) => selectRun\(recent\.id\)\}/);
  assert.match(source, /Follow active queue/);
});

test('Hnime organization starts through its endpoint and labels the qB-sort run', () => {
  const startHandler = source.match(/async function startHnimeSort\(\)[\s\S]*?\n  async function startIntegrityCheck\(/)?.[0] || '';

  assert.match(startHandler, /fetch\('\/api\/media-ops\/hnime\/start',\s*\{\s*method:\s*'POST'\s*\}\)/);
  assert.match(startHandler, /if\s*\(hnimeStarting\s*\|\|\s*qbtActive\)\s*return/);
  assert.match(source, /disabled=\{hnimeStarting\s*\|\|\s*qbtActive\}/);
  assert.match(source, /'hnime-collection-sort': 'Hnime organization'/);
  assert.match(source, /currentRunLabel\(active\)/);
  assert.match(source, /taskLabel\(recent\.task\)/);
});

test('Hnime can request a safe-boundary replan while its run is active', () => {
  const replanHandler = source.match(/async function replanHnime\(\)[\s\S]*?\n  async function startIntegrityCheck\(/)?.[0] || '';

  assert.match(replanHandler, /fetch\('\/api\/media-ops\/hnime\/replan'/);
  assert.match(replanHandler, /JSON\.stringify\(\{ runId: activeHnimeRun\.id \}\)/);
  assert.match(source, /recent\.task === 'hnime-collection-sort' && recent\.status === 'running'/);
  assert.match(source, /Finish the current qB item, then rebuild the unapplied Hnime plan from live state/);
  assert.match(source, /activeHnimeRun\.replanRequested/);
  assert.match(source, /viewRun\.superseded/);
});

test('verified items contribute to the selected run progress and polling remains focus gated', () => {
  assert.match(source, /\$: verified = Number\(viewRun\.verified \|\| 0\);/);
  assert.match(source, /\$: processed = verified \+/);
  assert.match(source, /\$: percent = Number\(viewRun\.total \|\| 0\)/);
  assert.match(source, /<span>Verified<\/span><strong>\{verified\}<\/strong>/);
  assert.match(source, /if\s*\(!isMediaOpsPollingEnabled\(\$activeTab,\s*document\.visibilityState,\s*document\.hasFocus\(\)\)\s*\|\|\s*refreshing\)\s*return;/);
});
