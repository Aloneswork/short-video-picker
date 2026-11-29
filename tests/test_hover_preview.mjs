import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { bindHoverDelegation, badgeFor, isLiveItem } = require('../assets/app-core.js');

const listeners = {};
const box = { addEventListener: (type, handler) => { listeners[type] = handler; } };
const card = { contains: () => false };
let started = 0;
let stopped = 0;
let currentHover = null;

bindHoverDelegation(box, {
  getHoverCard: () => currentHover,
  startHoverPreview: () => { started += 1; },
  stopHoverPreview: () => { stopped += 1; },
});

const target = { closest: () => card };
listeners.pointerover({ pointerType: 'touch', target, relatedTarget: null });
assert.equal(started, 0);
listeners.pointerover({ pointerType: 'mouse', target, relatedTarget: null });
assert.equal(started, 1);
listeners.pointerout({ target: { closest: () => null }, relatedTarget: null });
assert.equal(stopped, 0);
currentHover = card;
listeners.pointerout({ target, relatedTarget: null });
assert.equal(stopped, 1);

// Verify Live photo badge recognizes backend relationship_note as well as flags.
assert.equal(isLiveItem({ kind: 'video', relationship_note: 'Live 图动态视频' }), true);
assert.equal(badgeFor({ kind: 'video', relationship_note: 'Live 图动态视频' }), '<span class="badge live">Live 图</span>');
assert.equal(badgeFor({ kind: 'video', relationship_note: '' }), '<span class="badge video">视频</span>');
assert.equal(badgeFor({ kind: 'image' }), '<span class="badge image">图片</span>');
