import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { preserveItemState, finishMessage, extractInputLinks } = require('../assets/app-core.js');

const previousResults = [{
  source_url: 'work-1',
  items: [
    { kind: 'video', suggested_name: 'first.mp4', media_url: 'low', selected: false, save_state: 'saved', quality_label: '低画质' },
    { kind: 'image', suggested_name: 'cover.jpg', media_url: 'cover', selected: false },
  ],
}];
const incoming = [
  {
    source_url: 'work-1',
    items: [
      { kind: 'video', suggested_name: 'first.mp4', media_url: 'high', selected: true, preview_url: 'new-poster', quality_options: [{ url: 'high' }, { url: 'low' }] },
      { kind: 'video', suggested_name: 'second.mp4', media_url: 'second', selected: true },
    ],
  },
  { source_url: 'work-2', items: [{ kind: 'video', media_url: 'third', selected: true }] },
];

const merged = incoming.map((result, index) => preserveItemState(result, previousResults[index]));
assert.equal(merged[0].items[0].selected, false);
assert.equal(merged[0].items[0].media_url, 'low');
assert.equal(merged[0].items[0].quality_label, '低画质');
assert.equal(merged[0].items[0].save_state, 'saved');
assert.equal(merged[0].items[0].preview_url, 'new-poster');
assert.equal(merged[0].items[1].selected, true);
assert.equal(merged[1].items[0].selected, true);

assert.equal(
  finishMessage({ total: 3, completed: 3, saved: 1, existing: 0, failed: 0, cancelled: 2, cancel_requested: true }),
  '保存已取消 · 已处理 3/3 · 新保存 1 项 · 已取消 2 项',
);
assert.deepEqual(
  extractInputLinks('复制 https://v.douyin.com/abc/，还有 https://v.douyin.com/abc/。'),
  ['https://v.douyin.com/abc/'],
);

const appJs = readFileSync(new URL('../assets/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const css = readFileSync(new URL('../assets/app.css', import.meta.url), 'utf8');
assert(appJs.includes('state.results[group] = preserveItemState(rawNext, previous)'));
assert(appJs.includes('state.results[group] = preserveItemState(merged, previous)'));
assert(appJs.includes("$('results').innerHTML = '';"));
assert(appJs.includes('state.results = incoming.map((result, index) => preserveItemState(result, state.results[index]))'));
// v3.1.0 workbench & de-cluttered UI checks
assert(html.includes('id="filter-all"'));
assert(html.includes('id="composer-collapsed-bar"'));
assert(html.includes('id="auto-parse-toggle"'));
assert(html.includes('data-plugin-tab="queue"'));
assert(html.includes('data-plugin-tab="settings"'));
assert(html.includes('data-interval-preset="10"'));
assert(!appJs.includes('🖼'));
assert(appJs.includes('function triggerQuickLook()'));
assert(css.includes('#results .media-section[data-kind] .badge.video'));
