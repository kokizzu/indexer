import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { compile } from 'svelte/compiler';

const componentPath = new URL('./MediaOpsTabPane.svelte', import.meta.url);
const source = readFileSync(componentPath, 'utf8');

test('Media Ops pane compiles with explicit integrity queue controls', () => {
  const compiled = compile(source, { filename: componentPath.pathname, generate: 'client' });
  assert.ok(compiled.js.code.length > 0);
  assert.match(source, /fetch\('\/api\/media-ops\/integrity\/start',\s*\{\s*method:\s*'POST'\s*\}\)/);
  assert.match(source, /queueName === 'integrity-check'/);
  assert.match(source, /full-video-decode': 'Full video decode'/);
  assert.match(source, /snapshot\?\.message/);
});

test('integrity details fetch a selected run without starting work during status polling', () => {
  const refreshHandler = source.match(/async function refresh\([\s\S]*?\n  async function startSort\(\)/)?.[0] || '';
  const startHandler = source.match(/async function startIntegrityCheck\([\s\S]*?\n  function selectIntegrityRun\(/)?.[0] || '';

  assert.match(refreshHandler, /runId\s*=\s*selectedIntegrityRunId/);
  assert.match(refreshHandler, /\?runId=\$\{encodeURIComponent\(runId\)\}/);
  assert.doesNotMatch(refreshHandler, /integrity\/start/);
  assert.match(startHandler, /method:\s*'POST'/);
  assert.match(source, /aria-pressed=\{selectedIntegrityRunId === String\(recent\.id\)\}/);
  assert.match(source, /onclick=\{\(\) => selectIntegrityRun\(recent\.id\)\}/);
});

test('verified items contribute to the selected run progress and polling remains focus gated', () => {
  assert.match(source, /\$: verified = Number\(viewRun\.verified \|\| 0\);/);
  assert.match(source, /\$: processed = verified \+/);
  assert.match(source, /\$: percent = Number\(viewRun\.total \|\| 0\)/);
  assert.match(source, /<span>Verified<\/span><strong>\{verified\}<\/strong>/);
  assert.match(source, /if\s*\(!isMediaOpsPollingEnabled\(\$activeTab,\s*document\.visibilityState,\s*document\.hasFocus\(\)\)\s*\|\|\s*refreshing\)\s*return;/);
});
