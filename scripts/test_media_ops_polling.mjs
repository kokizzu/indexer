import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { isMediaOpsPollingEnabled, reconcileMediaOpsPolling } from '../svelte/_helpers/mediaOpsPolling.js';

test('Media Ops polling reacts to tab activation and deactivation', () => {
  const source = readFileSync('svelte/_components/MediaOpsTabPane.svelte', 'utf8');
  assert.ok(/\$:\s*if\s*\(mounted\)\s*updatePolling\(\$activeTab\);/.test(source), 'reactive polling must depend directly on $activeTab');
  assert.ok(/if\s*\(!isMediaOpsPollingEnabled\(\$activeTab,\s*document\.visibilityState,\s*document\.hasFocus\(\)\)\s*\|\|\s*refreshing\)\s*return;/.test(source), 'refresh must reject callbacks after tab, document, or window deactivation');
  assert.ok(/document\.addEventListener\(['"]visibilitychange['"],\s*onVisibilityChange\)/.test(source), 'browser visibility changes must reconcile polling');
  assert.ok(/document\.removeEventListener\(['"]visibilitychange['"],\s*onVisibilityChange\)/.test(source), 'visibility listener must be cleaned up on destroy');
  assert.ok(/window\.addEventListener\(['"]blur['"],\s*onWindowFocusChange\)/.test(source), 'window blur must stop polling');
  assert.ok(/window\.addEventListener\(['"]focus['"],\s*onWindowFocusChange\)/.test(source), 'window focus must resume polling');
  assert.ok(/window\.removeEventListener\(['"]blur['"],\s*onWindowFocusChange\)/.test(source), 'window blur listener must be cleaned up on destroy');
  assert.ok(/window\.removeEventListener\(['"]focus['"],\s*onWindowFocusChange\)/.test(source), 'window focus listener must be cleaned up on destroy');
  assert.ok(/function onVisibilityChange\(\)\s*\{\s*updatePolling\(\$activeTab\);\s*\}/.test(source), 'visibility changes must update the polling state');
  assert.ok(/function onWindowFocusChange\(\)\s*\{\s*updatePolling\(\$activeTab\);\s*\}/.test(source), 'focus changes must update the polling state');
  assert.ok(/if\s*\(\$activeTab\s*===\s*'mediaOps'\)\s*refresh\(\);/.test(source), 'post-start refresh must not run after leaving the tab');

  const intervals = [];
  const cleared = [];
  const scheduler = {
    setInterval(callback, delay) {
      const id = intervals.length + 1;
      intervals.push({ id, callback, delay });
      return id;
    },
    clearInterval(id) {
      cleared.push(id);
    },
  };
  const refresh = () => {};

  let timer = reconcileMediaOpsPolling('browse', null, refresh, scheduler, 'visible');
  assert.equal(timer, null);
  assert.equal(intervals.length, 0);

  timer = reconcileMediaOpsPolling('mediaOps', timer, refresh, scheduler, 'visible');
  assert.equal(timer, 1);
  assert.equal(intervals[0].delay, 3000);
  timer = reconcileMediaOpsPolling('mediaOps', timer, refresh, scheduler, 'visible');
  assert.equal(intervals.length, 1, 'active tab must not create duplicate timers');

  timer = reconcileMediaOpsPolling('browse', timer, refresh, scheduler, 'visible');
  assert.equal(timer, null);
  assert.deepEqual(cleared, [1]);
  timer = reconcileMediaOpsPolling('mediaOps', timer, refresh, scheduler, 'visible');
  assert.equal(timer, 2, 'returning to the tab must resume polling');
});

test('Media Ops polling pauses for hidden documents and stale interval callbacks are gated', () => {
  const intervals = [];
  const cleared = [];
  const scheduler = {
    setInterval(callback, delay) {
      const id = intervals.length + 1;
      intervals.push({ id, callback, delay });
      return id;
    },
    clearInterval(id) {
      cleared.push(id);
    },
  };
  let activeTab = 'mediaOps';
  let visibilityState = 'hidden';
  let requests = 0;
  const refresh = () => {
    if (!isMediaOpsPollingEnabled(activeTab, visibilityState)) return;
    requests++;
  };

  let timer = reconcileMediaOpsPolling(activeTab, null, refresh, scheduler, visibilityState);
  assert.equal(timer, null, 'hidden browser documents must not start polling');
  assert.equal(intervals.length, 0);
  refresh();
  assert.equal(requests, 0, 'a late callback must not issue a request while hidden');

  visibilityState = 'visible';
  timer = reconcileMediaOpsPolling(activeTab, timer, refresh, scheduler, visibilityState);
  assert.equal(timer, 1);
  intervals[0].callback();
  assert.equal(requests, 1);

  visibilityState = 'hidden';
  timer = reconcileMediaOpsPolling(activeTab, timer, refresh, scheduler, visibilityState);
  assert.equal(timer, null);
  intervals[0].callback();
  assert.equal(requests, 1, 'a queued timer callback must be harmless after hiding the document');
  assert.deepEqual(cleared, [1]);
});

test('Media Ops polling pauses and gates stale callbacks when the browser window is blurred', () => {
  const intervals = [];
  const cleared = [];
  const scheduler = {
    setInterval(callback, delay) {
      const id = intervals.length + 1;
      intervals.push({ id, callback, delay });
      return id;
    },
    clearInterval(id) {
      cleared.push(id);
    },
  };
  let activeTab = 'mediaOps';
  let visibilityState = 'visible';
  let hasFocus = true;
  let requests = 0;
  const refresh = () => {
    if (!isMediaOpsPollingEnabled(activeTab, visibilityState, hasFocus)) return;
    requests++;
  };

  let timer = reconcileMediaOpsPolling(activeTab, null, refresh, scheduler, visibilityState, hasFocus);
  assert.equal(timer, 1);
  intervals[0].callback();
  assert.equal(requests, 1);

  hasFocus = false;
  timer = reconcileMediaOpsPolling(activeTab, timer, refresh, scheduler, visibilityState, hasFocus);
  assert.equal(timer, null, 'a blurred browser window must stop the polling interval');
  intervals[0].callback();
  assert.equal(requests, 1, 'a stale interval callback must not send a request after blur');
  assert.deepEqual(cleared, [1]);

  hasFocus = true;
  timer = reconcileMediaOpsPolling(activeTab, timer, refresh, scheduler, visibilityState, hasFocus);
  assert.equal(timer, 2, 'focus returning must resume polling');
});
