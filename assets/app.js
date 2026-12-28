'use strict';

const {
  escapeHtml,
  extractInputLinks,
  badgeFor,
  formatHistoryTime,
  preserveItemState,
  finishMessage,
  bindHoverDelegation,
} = window.PickerCore;

let state = {
  results: [],
  saveInProgress: false,
  activeDownloadJobId: '',
  parseInProgress: false,
  parseJobId: '',
  retryGroup: null,
  viewGeneration: 0,
  filter: 'all', // all | video | image
  hideSaved: false,
  historyFilter: 'all',
  maxBatchLinks: 1,
  historyLimit: 1,
  lastDownloadJobId: '',
  composerCollapsed: false,
};

const AUTO_PARSE_STORAGE_KEY = 'svp_auto_parse_on_paste';
const IMAGE_FALLBACK_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.5"/><path d="m21 15-4.5-4.5a1.5 1.5 0 0 0-2.1 0L6 19"/></svg>';

const $ = (id) => document.getElementById(id);
const api = () => window.pywebview && window.pywebview.api;
let resultPresence = null;
let historyLoadSequence = 0;
let historySearchTimer = 0;
let historyShownCount = 0;
let historyTotalCount = 0;
let previewTrigger = null;
let previewCurrentRef = null;
let hoverTimer = 0;
let hoverCard = null;
let hoverVideo = null;
let pointerCard = null;

function readAutoParsePref() {
  try {
    return window.localStorage && window.localStorage.getItem(AUTO_PARSE_STORAGE_KEY) === '1';
  } catch {
    return false;
  }
}

function writeAutoParsePref(enabled) {
  try {
    if (window.localStorage) window.localStorage.setItem(AUTO_PARSE_STORAGE_KEY, enabled ? '1' : '0');
  } catch {}
}

function syncComposerLayout() {
  const hasWork = state.results.length > 0 || state.parseInProgress;
  document.body.classList.toggle('app-empty', !hasWork);
  const collapsed = Boolean(hasWork && state.composerCollapsed);
  const bar = $('composer-collapsed-bar');
  const expanded = $('composer-expanded');
  const collapseBtn = $('collapse-composer');
  if (bar) bar.hidden = !collapsed;
  if (expanded) expanded.hidden = collapsed;
  if (collapseBtn) collapseBtn.hidden = !hasWork;
  const summary = $('composer-collapsed-summary');
  if (summary) {
    summary.hidden = state.parseInProgress;
    if (!state.parseInProgress) {
      const total = state.results.reduce((sum, r) => sum + r.items.length, 0);
      const profiles = state.results.filter((r) => r.origin_type === 'profile').length;
      summary.textContent = state.results.length
        ? (profiles ? `已解析 ${profiles} 个主页 · ${total} 个资源` : `已解析 ${state.results.length} 个作品 · ${total} 个资源`)
        : '点击展开输入新链接';
    }
  }
}

function setComposerCollapsed(collapsed) {
  state.composerCollapsed = Boolean(collapsed);
  syncComposerLayout();
}

function syncResultPresence(force = false) {
  const hasResults = state.results.length > 0;
  if (!force && resultPresence === hasResults) return;
  resultPresence = hasResults;
  const bridge = api();
  if (!bridge || !bridge.set_result_presence) return;
  Promise.resolve(bridge.set_result_presence(hasResults)).catch(() => { resultPresence = null; });
}

async function copyToClipboard(text) {
  const bridge = api();
  if (bridge && bridge.copy_text) {
    const result = await bridge.copy_text(text);
    if (result && result.ok) return true;
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  return false;
}

function updateLinkCount() {
  const count = extractInputLinks($('links').value).length;
  const node = $('link-count');
  const limit = $('profile-mode').checked ? 1 : state.maxBatchLinks;
  node.classList.toggle('has-links', count > 0 && count <= limit);
  node.classList.toggle('over-limit', count > limit);
  node.textContent = count > limit
    ? (limit === 1 ? `已识别 ${count} 条 · 主页模式仅限 1 条` : `已识别 ${count} 条 · 仅解析前 ${limit} 条`)
    : (count ? `已识别 ${count} 条` : '0 条');
  node.title = count > limit ? `超出单批上限 ${count - limit} 条` : '';
}

function updateProfileMode() {
  const active = $('profile-mode').checked;
  $('profile-disclosure').hidden = !active;
  $('links').placeholder = active
    ? '粘贴一段抖音主页分享文案，程序会自动提取其中的链接…'
    : '粘贴抖音分享链接或整段文案，支持批量多行…';
  $('batch-note').textContent = active ? '第三方接口 · 不发送 Cookie' : `上限 ${state.maxBatchLinks} 条 · 无需登录`;
  if (!state.parseInProgress) $('parse').textContent = active ? '解析主页' : '解析链接';
  updateLinkCount();
}

function toast(message) {
  const node = $('toast');
  node.textContent = message;
  node.classList.add('show');
  clearTimeout(window.toastTimer);
  window.toastTimer = setTimeout(() => node.classList.remove('show'), 3600);
}

function stopHoverPreview() {
  clearTimeout(hoverTimer);
  hoverTimer = 0;
  if (hoverVideo) {
    hoverVideo.pause();
    hoverVideo.removeAttribute('src');
    hoverVideo.load();
    hoverVideo.remove();
  }
  hoverVideo = null;
  hoverCard = null;
}

function startHoverPreview(card) {
  if (card === hoverCard) return;
  stopHoverPreview();
  hoverCard = card;
  hoverTimer = setTimeout(() => {
    if (!card.isConnected || card.offsetParent === null || document.hidden || !$('media-preview').hidden) return;
    const ref = itemAt(card);
    if (!ref || !ref.item.media_url) return;
    const video = document.createElement('video');
    video.className = 'hover-video';
    video.setAttribute('aria-hidden', 'true');
    video.muted = true;
    video.playsInline = true;
    video.preload = 'none';
    video.src = ref.item.media_url;
    video.addEventListener('playing', () => video.classList.add('playing'));
    video.addEventListener('timeupdate', () => { if (video.currentTime >= 6) stopHoverPreview(); });
    video.addEventListener('error', () => { if (hoverVideo === video) stopHoverPreview(); });
    card.querySelector('.thumb-frame').append(video);
    hoverVideo = video;
    video.play().catch(() => { if (hoverVideo === video) stopHoverPreview(); });
  }, 200);
}

function closeMediaPreview() {
  const layer = $('media-preview');
  if (layer.hidden) return;
  const video = layer.querySelector('video');
  if (video) { video.pause(); video.removeAttribute('src'); video.load(); }
  $('media-preview-content').replaceChildren();
  layer.hidden = true;
  document.body.classList.remove('preview-open');
  previewCurrentRef = null;
  const trigger = previewTrigger;
  previewTrigger = null;
  if (trigger && trigger.isConnected) trigger.focus();
}

function stepMediaPreview(delta) {
  if (!previewCurrentRef) return;
  const visible = allItems().filter(visibleEntry);
  if (visible.length <= 1) return;
  const currentIdx = visible.findIndex(
    (entry) => entry.group === previewCurrentRef.group && entry.index === previewCurrentRef.index,
  );
  if (currentIdx < 0) return;
  const nextEntry = visible[(currentIdx + delta + visible.length) % visible.length];
  if (!nextEntry) return;
  openMediaPreview(nextEntry.item, previewTrigger, { group: nextEntry.group, index: nextEntry.index });
}

function openMediaPreview(item, trigger, ref = null) {
  stopHoverPreview();
  const image = item.kind === 'image';
  const src = image ? (item.preview_url || item.media_url) : item.media_url;
  if (!src) { toast('该内容没有可用的预览地址。'); return; }
  const savedTrigger = trigger || previewTrigger;
  closeMediaPreview();
  previewTrigger = savedTrigger;
  if (ref) {
    previewCurrentRef = ref;
  } else if (savedTrigger && savedTrigger.dataset && savedTrigger.dataset.group !== undefined) {
    previewCurrentRef = { group: Number(savedTrigger.dataset.group), index: Number(savedTrigger.dataset.item) };
  }
  const media = document.createElement(image ? 'img' : 'video');
  media.className = 'media-preview-media';
  media.src = src;
  if (image) {
    media.alt = '图片放大预览';
  } else {
    media.controls = true;
    media.autoplay = true;
    media.playsInline = true;
    media.preload = 'metadata';
    media.addEventListener('click', (event) => {
      event.stopPropagation();
      if (media.paused) media.play().catch(() => {});
      else media.pause();
    });
  }
  $('media-preview-content').replaceChildren(media);
  $('media-preview').hidden = false;
  document.body.classList.add('preview-open');
  $('media-preview-close').focus();
  if (!image) media.play().catch(() => toast('视频预览无法播放，可关闭后重试。'));
}

/* ── 本地解析记录 ─────────────────────── */
function renderParseHistory(records = [], total = 0) {
  const list = $('history-list');
  historyShownCount = records.length;
  historyTotalCount = total;
  const hasFilter = Boolean($('history-search').value.trim() || state.historyFilter !== 'all');
  $('history-count').textContent = records.length === total ? `${total} 条` : `${records.length}/${total} 条`;
  const clearBtn = $('clear-history');
  if (clearBtn) {
    clearBtn.textContent = hasFilter ? `删除筛选 (${records.length})` : '清空';
    clearBtn.disabled = hasFilter ? records.length === 0 : total === 0;
  }
  if (!records.length) {
    list.innerHTML = `<div class="history-empty">${hasFilter ? '没有符合当前搜索或筛选条件的记录。' : '还没有解析记录。<br>完成一次解析后会自动保存在这里。'}</div>`;
    return;
  }
  list.innerHTML = records.map((record) => {
    const status = record.result_status === 'success'
      ? 'success'
      : (record.result_status === 'partial'
        ? 'partial'
        : (record.result_status === 'cancelled' ? 'cancelled' : 'failed'));
    const statusLabel = status === 'success'
      ? '成功'
      : (status === 'partial' ? '部分成功' : (status === 'cancelled' ? '已终止' : '失败'));
    const author = record.author ? `作者：${escapeHtml(record.author)}` : '作者未返回';
    const resourceText = (status === 'success' || status === 'partial') ? `${record.item_count || 0} 个资源` : (record.content_label || '');
    const inputUrl = record.input_url || record.source_url || '';
    const fillBtn = inputUrl
      ? `<button class="history-mini-btn history-fill" type="button" data-fill-url="${escapeHtml(inputUrl)}" title="填入输入框">填入</button>`
      : '';
    const delBtn = record.id !== undefined
      ? `<button class="history-mini-btn danger history-delete" type="button" data-delete-id="${escapeHtml(record.id)}" aria-label="删除该条记录" title="删除">删除</button>`
      : '';
    return `<article class="history-item" role="listitem">
      <div class="history-item-top"><span class="history-time">${escapeHtml(formatHistoryTime(record.parsed_at))}</span><span class="history-result ${status}">${statusLabel}</span>${record.error_code ? `<span class="history-error-code">${escapeHtml(record.error_code)}</span>` : ''}</div>
      <div class="history-title" title="${escapeHtml(record.title || '')}">${escapeHtml(record.title || '未填写文案')}</div>
      <div class="history-meta"><span class="history-author">${author}</span>${resourceText ? `<span class="history-resource-count">${escapeHtml(resourceText)}</span>` : ''}</div>
      <div class="history-item-foot">
        <button class="history-url" type="button" data-history-url="${escapeHtml(inputUrl)}" title="点击复制解析前链接">${escapeHtml(inputUrl || '原始链接未记录')}</button>
        ${fillBtn}${delBtn}
      </div>
    </article>`;
  }).join('');
}

async function loadParseHistory() {
  const bridge = api();
  if (!bridge || !bridge.get_parse_history) return;
  const sequence = ++historyLoadSequence;
  $('history-list').innerHTML = '<div class="history-empty">正在读取本地解析记录…</div>';
  try {
    const result = await bridge.get_parse_history($('history-search').value.trim(), state.historyFilter);
    if (sequence !== historyLoadSequence) return;
    if (!result.ok) throw new Error(result.message);
    renderParseHistory(result.records || [], result.total || 0);
  } catch (error) {
    if (sequence !== historyLoadSequence) return;
    $('history-count').textContent = '';
    $('history-list').innerHTML = `<div class="history-empty">${escapeHtml(error.message || '解析记录读取失败。')}</div>`;
  }
}

function openParseHistory() {
  if (window.PickerPlugin && window.PickerPlugin.close) window.PickerPlugin.close();
  $('history-popover').hidden = false;
  $('history-button').setAttribute('aria-expanded', 'true');
  loadParseHistory();
  requestAnimationFrame(() => $('history-search').focus());
}

function closeParseHistory() {
  $('history-popover').hidden = true;
  $('history-button').setAttribute('aria-expanded', 'false');
  historyLoadSequence += 1;
}

function renderDiagnostics(runtime = {}) {
  const checks = runtime.checks || [];
  const errors = Number(runtime.error_count) || 0;
  const warnings = Number(runtime.warning_count) || 0;
  $('runtime-summary').textContent = errors
    ? `${errors} 项错误 · ${warnings} 项提醒。正式分发或关键功能可能不可用。`
    : (warnings ? `${warnings} 项提醒；核心运行时正常。` : '运行环境检查通过。');
  $('runtime-list').innerHTML = checks.map((check) => (
    `<div class="runtime-check ${escapeHtml(check.level || 'ok')}"><span class="runtime-check-dot" aria-hidden="true"></span><div><strong>${escapeHtml(check.name || '组件')}</strong><span>${escapeHtml(check.detail || '')}${check.guidance ? `<br>${escapeHtml(check.guidance)}` : ''}</span></div></div>`
  )).join('');
  const button = $('diagnostics-button');
  button.classList.toggle('has-error', errors > 0);
  button.classList.toggle('has-warning', !errors && warnings > 0);
  const statusLabel = errors ? `运行环境存在 ${errors} 项错误` : (warnings ? `运行环境有 ${warnings} 项提醒` : '运行环境正常');
  const appHint = $('runtime-version').title ? ` · ${$('runtime-version').title}` : '';
  button.title = `${statusLabel}（点击查看诊断）${appHint}`;
}

async function loadDiagnostics() {
  $('runtime-summary').textContent = '正在检查运行环境…';
  $('runtime-list').innerHTML = '';
  try { renderDiagnostics(await api().get_runtime_diagnostics()); }
  catch (error) { $('runtime-summary').textContent = error.message || '运行环境检查失败。'; }
}

function openDiagnostics() {
  closeParseHistory();
  if (window.PickerPlugin && window.PickerPlugin.close) window.PickerPlugin.close();
  $('runtime-popover').hidden = false;
  $('diagnostics-button').setAttribute('aria-expanded', 'true');
  loadDiagnostics();
}

function closeDiagnostics() {
  $('runtime-popover').hidden = true;
  $('diagnostics-button').setAttribute('aria-expanded', 'false');
}

function setBusy(value, total = 0) {
  state.parseInProgress = value;
  $('parse').textContent = value ? '正在解析…' : ($('profile-mode').checked ? '解析主页' : '解析链接');
  $('parse').disabled = value;
  $('clear').disabled = value;
  if ($('clear-compact')) $('clear-compact').disabled = value;
  $('paste').disabled = value;
  $('links').disabled = value;
  $('profile-mode').disabled = value;
  $('cancel-parse').hidden = !value;
  $('cancel-parse').disabled = false;
  $('cancel-parse').textContent = '终止解析';
  if ($('cancel-parse-compact')) {
    $('cancel-parse-compact').hidden = !value;
    $('cancel-parse-compact').disabled = false;
    $('cancel-parse-compact').textContent = '终止解析';
  }
  $('parse-state').hidden = !value;
  if ($('parse-state-compact')) $('parse-state-compact').hidden = !value;
  if (value) setParseProgress(0, total, '正在准备解析…');
  syncComposerLayout();
}

function setParseProgress(completed, total, current = '') {
  const pct = total > 0 ? Math.round((completed / total) * 100) : 0;
  const text = current || `正在解析 ${Math.min(completed + 1, total || 1)}/${total || '…'}`;
  $('parse-progress-fill').style.width = `${pct}%`;
  $('parse-copy').textContent = text;
  if ($('parse-progress-fill-compact')) $('parse-progress-fill-compact').style.width = `${pct}%`;
  if ($('parse-copy-compact')) $('parse-copy-compact').textContent = text;
}

/* ── 选择与统计 ─────────────────────── */
function allItems() {
  const list = [];
  state.results.forEach((group, g) => group.items.forEach((item, i) => list.push({ group: g, index: i, item })));
  return list;
}

// 从卡片的 data 属性取回其状态对象，供事件委托使用。
function itemAt(node) {
  const group = state.results[+node.dataset.group];
  const item = group && group.items[+node.dataset.item];
  return item ? { group: +node.dataset.group, index: +node.dataset.item, item } : null;
}

// 通过容器 class 让 CSS 承担筛选隐藏，再逐段落标记空态。零 DOM 重建。
function applyVisibility() {
  const box = $('results');
  box.classList.toggle('filter-video', state.filter === 'video');
  box.classList.toggle('filter-image', state.filter === 'image');
  box.classList.toggle('hide-saved', state.hideSaved);
  if (hoverCard && hoverCard.offsetParent === null) stopHoverPreview();
  box.querySelectorAll('.media-section').forEach((section) => {
    const cards = section.querySelectorAll('.media');
    const anyVisible = Array.from(cards).some((card) => card.offsetParent !== null);
    section.classList.toggle('is-empty', cards.length > 0 && !anyVisible);
  });
}

function visibleEntry(entry) {
  const kind = entry.item.kind;
  if (state.filter === 'video' && kind !== 'video') return false;
  if (state.filter === 'image' && kind !== 'image') return false;
  if (state.hideSaved) {
    const s = entry.item.save_state;
    if (s === 'saved' || s === 'existing') return false;
  }
  return true;
}

function selectedValues() { return allItems().filter((e) => e.item.selected !== false).map((e) => e.item); }

function visibleSelectedValues() {
  return allItems().filter((e) => visibleEntry(e) && e.item.selected !== false).map((e) => e.item);
}

function updateCounter() {
  const total = allItems().length;
  const selected = selectedValues().length;
  const visibleSelected = visibleSelectedValues().length;
  const hiddenSelected = Math.max(0, selected - visibleSelected);
  if (hiddenSelected > 0) {
    $('counter').innerHTML = `已选 <b>${selected}</b> 项（可见 ${visibleSelected} · 隐藏 ${hiddenSelected}）`;
    $('sel-count').innerHTML = total ? `共 ${total} 项 · 已选 <b>${selected}</b>（当前可见 ${visibleSelected}）` : '';
  } else {
    $('counter').innerHTML = `已选 <b>${selected}</b> 项`;
    $('sel-count').innerHTML = total ? `共 ${total} 项 · 已选 <b>${selected}</b>` : '';
  }
  const btn = $('download');
  btn.disabled = state.saveInProgress || selected === 0;
  btn.textContent = hiddenSelected > 0 ? `保存全部已选 (${selected})` : '保存已选资源';
  btn.title = selected === 0 ? '请先勾选要保存的资源' : `保存已选的 ${selected} 项资源`;
  const visBtn = $('download-visible');
  if (visBtn) {
    visBtn.hidden = hiddenSelected === 0 || visibleSelected === 0;
    visBtn.disabled = state.saveInProgress || visibleSelected === 0;
    visBtn.textContent = `仅存可见 (${visibleSelected})`;
  }
  const cancelBtn = $('cancel-download');
  if (cancelBtn) cancelBtn.hidden = !state.saveInProgress;
}

// 从状态同步全部卡片的选中态（仅批量操作时调用，逐项勾选走 O(1) 路径）
function syncSelectionUI() {
  document.querySelectorAll('#results .media').forEach((card) => {
    const ref = itemAt(card);
    if (!ref) return;
    const selected = ref.item.selected !== false;
    const check = card.querySelector('.resource-check');
    if (check) check.checked = selected;
    card.classList.toggle('checked', selected);
    card.setAttribute('aria-checked', selected);
  });
}

function setSelection(entries, value) {
  entries.forEach((e) => { e.item.selected = value; });
  syncSelectionUI();
  updateCounter();
}

function syncFilterButtons() {
  if ($('filter-all')) $('filter-all').setAttribute('aria-pressed', state.filter === 'all');
  $('filter-video').setAttribute('aria-pressed', state.filter === 'video');
  $('filter-image').setAttribute('aria-pressed', state.filter === 'image');
  $('hide-saved').setAttribute('aria-pressed', state.hideSaved);
}

/* ── 保存状态反馈 ───────────────────── */
function setDownloadStatus(text = '', tone = '') {
  const node = $('download-status');
  node.hidden = !text;
  node.textContent = text;
  node.title = text;
  node.className = 'save-status' + (tone ? ` ${tone}` : '');
  $('save-progress').classList.toggle('visible', tone === 'working');
}

function setProgress(completed, total) {
  const pct = total > 0 ? Math.round((completed / total) * 100) : 0;
  $('progress-fill').style.width = `${pct}%`;
}

/* ── 卡片渲染 ───────────────────────── */
function sizeThumbnail(image) {
  if (!image.naturalWidth || !image.naturalHeight) return;
  const card = image.closest('.media');
  if (!card) return;
  const ratio = image.naturalWidth / image.naturalHeight;
  card.classList.toggle('landscape', ratio > 1.15);
}

function mediaCard(item, group, index, opts = {}) {
  const image = item.kind === 'image';
  const preview = item.preview_url || (image ? item.media_url : '');
  // 双层缩略图：横图 8:5、竖图 3:4；底层模糊铺底，上层 contain 居中完整呈现。
  let thumbInner;
  if (preview) {
    const src = escapeHtml(preview);
    thumbInner =
      `<img class="thumb-blur" src="${src}" alt="" aria-hidden="true" loading="lazy">`
      + `<img class="thumb-main" src="${src}" alt="${image ? '图片' : '视频首帧'}预览" loading="lazy">`;
  } else {
    thumbInner = image ? `<span class="thumb-empty">${IMAGE_FALLBACK_SVG}</span>` : '';
  }
  const frameClass = preview ? 'thumb-frame' : (image ? 'thumb-frame' : 'thumb-frame video-empty');
  const selected = item.selected !== false;
  const status = item.save_state || '';
  const saved = status === 'saved';
  const existing = status === 'existing';
  const stateClass = `${saved || existing ? ' is-saved' : ''}${existing ? ' is-existing' : ''}`;
  const statusText = saved ? '已保存' : existing ? '文件已存在' : status === 'failed' ? '保存失败' : status === 'cancelled' ? '已取消' : '';
  const action = saved || existing ? '' : `<button class="save-one" data-group="${group}" data-item="${index}" ${state.saveInProgress ? 'disabled' : ''}>保存</button>`;
  const options = Array.isArray(item.quality_options) ? item.quality_options : [];
  const quality = options.length > 1
    ? `<select class="quality-select" data-group="${group}" data-item="${index}" aria-label="选择素材 ${index + 1} 清晰度">${options.map((option) => `<option value="${escapeHtml(option.url || '')}" ${option.url === item.media_url ? 'selected' : ''}>${escapeHtml(option.label || '清晰度')}</option>`).join('')}</select>`
    : '';
  const previewButton = `<button class="preview-button" type="button" data-group="${group}" data-item="${index}" aria-label="${image ? '放大预览图片' : '播放预览视频'}" title="${image ? '放大预览' : '播放预览'}"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-4-4"/><path d="M11 8v6M8 11h6"/></svg></button>`;
  const indexLabel = opts.compact ? `#${group + 1}` : `#${index + 1}`;
  const captionTitle = opts.showCaption ? String(opts.title || item.title || '').trim() : '';
  const captionMeta = opts.showCaption ? String(opts.meta || '').trim() : '';
  const captionHtml = captionTitle
    ? `<div class="card-caption"><div class="card-caption-title" title="${escapeHtml(captionTitle)}">${escapeHtml(captionTitle)}</div>${captionMeta ? `<div class="card-caption-meta">${escapeHtml(captionMeta)}</div>` : ''}</div>`
    : '';
  return `<article class="media ${selected ? 'checked' : ''}${stateClass}${captionHtml ? ' has-caption' : ''}" data-group="${group}" data-item="${index}" data-kind="${escapeHtml(item.kind)}" tabindex="0" role="checkbox" aria-checked="${selected}" aria-label="素材 ${index + 1}">
    ${badgeFor(item)}<span class="item-index">${indexLabel}</span>
    <span class="check"><input class="resource-check" data-group="${group}" data-item="${index}" type="checkbox" ${selected ? 'checked' : ''} aria-label="选择素材 ${index + 1}"></span>
    <div class="${frameClass}">${thumbInner}<span class="selection-wash" aria-hidden="true"></span>${previewButton}${quality}<span class="save-state ${escapeHtml(status)}">${statusText}</span>${action}</div>
    ${captionHtml}
  </article>`;
}

function mediaSection(result, group, kind, label) {
  const entries = result.items.map((item, index) => ({ item, index })).filter((e) => e.item.kind === kind);
  if (!entries.length) return '';
  const isProfile = result.origin_type === 'profile';
  // 渲染全部卡片，交由 CSS 处理筛选隐藏；空态占位常驻，由 applyVisibility 切换。
  const grid = entries
    .map((e) => mediaCard(e.item, group, e.index, { showCaption: isProfile, title: e.item.title || '' }))
    .join('')
    + '<div class="grid-empty">当前筛选条件下无内容。</div>';
  return `<section class="media-section" data-kind="${kind}"><div class="media-section-head"><strong>${label}</strong><span>${entries.length} 项</span></div><div class="media-grid">${grid}</div></section>`;
}

function classifiedMedia(result, group) {
  return `<div class="media-groups">${mediaSection(result, group, 'video', '视频 / Live 图')}${mediaSection(result, group, 'image', '图片')}</div>`;
}

function applySaveResults(results) {
  results.forEach((result) => {
    state.results.forEach((group) => group.items.forEach((item) => {
      const sameMedia = result.media_url
        ? item.media_url === result.media_url
        : item.suggested_name === result.name;
      if (sameMedia) item.save_state = result.status;
    }));
  });
}

function setDuplicateDetails(results = []) {
  const duplicates = results.filter((result) => result.status === 'existing');
  const details = $('duplicate-details');
  details.hidden = !duplicates.length;
  details.open = false;
  $('duplicate-summary').textContent = duplicates.length
    ? `查看 ${duplicates.length} 个内容完全一致的重复项（SHA-256）`
    : '真正重复的内容';
  $('duplicate-list').innerHTML = duplicates.map((result) => (
    `<li><strong>${escapeHtml(result.name || '资源')}</strong>：${escapeHtml(result.reason || '内容一致')}<br><code>${escapeHtml(result.matched_path || result.path || '')}</code></li>`
  )).join('');
}

function setFailureDetails(results = []) {
  const failures = results.filter((result) => result.status === 'failed' || result.status === 'cancelled');
  const details = $('failure-details');
  details.hidden = !failures.length;
  details.open = Boolean(failures.length);
  $('failure-summary').textContent = failures.length
    ? `${failures.length} 个项目未保存完成（其他成功结果已保留）`
    : '保存失败的项目';
  $('failure-list').innerHTML = failures.map((result) => (
    `<li><strong>${escapeHtml(result.name || '资源')}</strong>：${escapeHtml(result.error || '保存过程中出现未知错误')}</li>`
  )).join('');
  $('retry-failed').hidden = !failures.length;
}

async function monitorDownload(jobId, viewGeneration) {
  try {
    while (true) {
      await new Promise((resolve) => setTimeout(resolve, 280));
      const status = await api().download_status(jobId);
      const currentView = state.viewGeneration === viewGeneration;
      const current = status.current ? ` · ${status.current}` : '';
      const progress = `正在保存 ${status.completed || 0}/${status.total || 0}`;
      if (currentView) {
        setDownloadStatus(`${progress}${current}`, 'working');
        setProgress(status.completed || 0, status.total || 0);
      }
      if (!status.done) continue;
      state.lastDownloadJobId = jobId;
      state.activeDownloadJobId = '';
      state.saveInProgress = false;
      if (!currentView) return;
      applySaveResults(status.results || []);
      const message = finishMessage(status);
      const tone = (status.failed || status.cancelled) ? 'err' : 'ok';
      setDownloadStatus(message, tone);
      render();
      setDownloadStatus(message, tone); // render 后重设，避免被清
      setDuplicateDetails(status.results || []);
      setFailureDetails(status.results || []);
      toast(message);
      return;
    }
  } catch (error) {
    state.activeDownloadJobId = '';
    state.saveInProgress = false;
    if (state.viewGeneration !== viewGeneration) return;
    render();
    setDownloadStatus('保存状态读取异常', 'err');
    toast(error.message || '读取保存进度失败，请检查目标目录后重试。');
  }
}

async function startSave(values) {
  if (state.saveInProgress) { toast('当前保存尚未完成，请稍候。'); return; }
  if (!values.length) { toast('请先勾选要保存的资源。'); return; }
  const viewGeneration = state.viewGeneration;
  state.saveInProgress = true;
  state.activeDownloadJobId = '';
  const cancelBtn = $('cancel-download');
  if (cancelBtn) {
    cancelBtn.disabled = false;
    cancelBtn.textContent = '取消保存';
  }
  updateCounter();
  document.querySelectorAll('.save-one').forEach((node) => { node.disabled = true; });
  setDuplicateDetails([]);
  setFailureDetails([]);
  setDownloadStatus(`正在保存 0/${values.length}`, 'working');
  setProgress(0, values.length);
  try {
    state.lastDownloadJobId = '';
    const job = await api().start_download(values, $('folder').value);
    if (!job.ok) throw new Error(job.message);
    state.activeDownloadJobId = job.job_id;
    monitorDownload(job.job_id, viewGeneration);
  } catch (error) {
    state.saveInProgress = false;
    state.activeDownloadJobId = '';
    if (state.viewGeneration !== viewGeneration) return;
    render();
    setDownloadStatus('保存未开始', 'err');
    toast(error.message || '保存失败，请检查目录权限和网络连接。');
  }
}

async function saveOne(button) {
  if (state.saveInProgress) { toast('当前保存尚未完成，请稍候。'); return; }
  const item = state.results[+button.dataset.group].items[+button.dataset.item];
  button.textContent = '保存中';
  button.disabled = true;
  await startSave([item]);
}

/* ── 主渲染 ─────────────────────────── */
function updateSummary() {
  const total = state.results.reduce((sum, r) => sum + r.items.length, 0);
  const profiles = state.results.filter((r) => r.origin_type === 'profile').length;
  const failedGroups = state.results.filter((r) => !r.items.length).length;
  const partialGroups = state.results.filter((r) => r.items.length && r.error).length;
  let summaryText = `${profiles ? `${profiles} 个主页` : `${state.results.length} 个作品`} · ${total} 个资源`;
  if (partialGroups > 0) summaryText += ` · ${partialGroups} 个部分结果`;
  if (failedGroups > 0) summaryText += ` · ${failedGroups} 个失败`;
  $('summary').textContent = summaryText;
}

function buildSourceSection(result, group) {
  const section = document.createElement('article');
  section.className = 'source';
  section.dataset.group = group;
  const okCount = result.items.length;
  const cancelled = result.error_code === 'PARSE-CANCELLED';
  const label = okCount ? `${okCount} 个资源` : (cancelled ? '已终止解析' : '解析失败');
  const tagClass = okCount ? (result.error ? 'partial' : '') : 'error';
  const profileChip = result.origin_type === 'profile'
    ? '<span class="profile-chip">第三方主页</span>'
    : '';
  const storyChip = result.content_type === 'story'
    ? `<span class="story-chip">${escapeHtml(result.content_label || '限时日常')}</span>`
    : '';
  const errorBoxClass = okCount ? 'error-box is-partial' : 'error-box';
  const errorCodeLabel = result.error_code || (okCount ? 'PARTIAL' : 'PARSE-UNKNOWN');
  const error = result.error
    ? `<div class="${errorBoxClass}"><div class="error-copy"><div class="error-meta"><span class="error-code">${escapeHtml(errorCodeLabel)}</span><span class="error-text">${escapeHtml(result.error)}</span></div>${result.error_hint ? `<span class="error-hint">${escapeHtml(result.error_hint)}</span>` : ''}</div><span class="error-actions"><button class="button light copy-link" data-url="${escapeHtml(result.page_url || result.source_url || '')}">复制原链接</button><button class="button light retry-parse" data-group="${group}" aria-label="重新解析第 ${group + 1} 条链接">重新解析</button></span></div>`
    : '';
  const body = okCount ? `${error}${classifiedMedia(result, group)}` : error;
  section.innerHTML = `<div class="source-head">
      <div class="source-title"><span class="source-index">${group + 1}</span><div class="source-title-text"><strong>${profileChip}${storyChip}${escapeHtml(result.title || '分享链接')}</strong><span>${escapeHtml(result.page_url || result.source_url || '')}</span></div></div>
      <div class="source-head-actions">
        ${okCount ? `<button class="group-toggle" data-group="${group}">整组选中/取消</button>` : ''}
        <span class="tag ${tagClass}">${label}</span>
      </div>
    </div>${body}`;
  return section;
}

function isCompactSingleSource(result) {
  return Boolean(
    result
    && result.origin_type !== 'profile'
    && !result.error
    && Array.isArray(result.items)
    && result.items.length === 1,
  );
}

function createCompactGridSection() {
  const section = document.createElement('section');
  section.className = 'source compact-source-group';
  section.innerHTML = '<div class="media-section"><div class="media-grid compact-grid"><div class="grid-empty">当前筛选条件下无内容。</div></div></div>';
  return section;
}

function appendCompactCard(section, result, group) {
  const grid = section.querySelector('.compact-grid');
  if (!grid) return;
  const item = result.items[0];
  const holder = document.createElement('div');
  const title = result.title || item.title || `作品 ${group + 1}`;
  const meta = result.author || '';
  holder.innerHTML = mediaCard(item, group, 0, { compact: true, showCaption: true, title, meta });
  const card = holder.firstElementChild;
  const empty = grid.querySelector('.grid-empty');
  if (card) {
    if (empty) grid.insertBefore(card, empty);
    else grid.appendChild(card);
  }
}

function render() {
  stopHoverPreview();
  const results = $('results');
  results.innerHTML = '';
  $('workspace').hidden = false;
  updateSummary();
  let compactSection = null;
  state.results.forEach((result, group) => {
    if (isCompactSingleSource(result)) {
      if (!compactSection) {
        compactSection = createCompactGridSection();
        results.appendChild(compactSection);
      }
      appendCompactCard(compactSection, result, group);
    } else {
      compactSection = null;
      results.appendChild(buildSourceSection(result, group));
    }
  });
  if (!state.results.length) results.innerHTML = '<div class="empty">没有发现可展示的资源。请检查链接后重试。</div>';

  // 事件通过 #results 委托一次性绑定（见 bindResultsDelegation），此处只做视图同步。
  applyVisibility();
  syncFilterButtons();
  updateCounter();
  syncResultPresence();
  syncComposerLayout();
  requestAnimationFrame(syncSaveBarHeight);
}

function appendSourceSections(fromIndex) {
  const results = $('results');
  $('workspace').hidden = false;
  const emptyNode = results.querySelector('.empty');
  if (emptyNode) emptyNode.remove();
  for (let group = fromIndex; group < state.results.length; group += 1) {
    const result = state.results[group];
    if (isCompactSingleSource(result)) {
      const last = results.lastElementChild;
      const compactSection = (last && last.classList.contains('compact-source-group'))
        ? last
        : results.appendChild(createCompactGridSection());
      appendCompactCard(compactSection, result, group);
    } else {
      results.appendChild(buildSourceSection(result, group));
    }
  }
  updateSummary();
  applyVisibility();
  syncFilterButtons();
  updateCounter();
  syncResultPresence();
  syncComposerLayout();
  requestAnimationFrame(syncSaveBarHeight);
}

function syncCardAfterQualityChange(card, groupIndex, itemIndex, item) {
  card.classList.remove('is-saved', 'is-existing');
  const stateBadge = card.querySelector('.save-state');
  if (stateBadge) {
    stateBadge.className = 'save-state';
    stateBadge.textContent = '';
  }
  const frame = card.querySelector('.thumb-frame');
  if (frame && !frame.querySelector('.save-one')) {
    const button = document.createElement('button');
    button.className = 'save-one';
    button.dataset.group = String(groupIndex);
    button.dataset.item = String(itemIndex);
    button.disabled = state.saveInProgress;
    button.textContent = '保存';
    frame.append(button);
  }
  applyVisibility();
  updateCounter();
}

function retryResult(previous, status) {
  const parsed = (status.results || [])[0];
  const next = parsed || {
    source_url: previous.source_url,
    page_url: previous.page_url || previous.source_url,
    title: previous.title || '分享链接',
    status: 'empty',
    error: status.message || '重新解析没有返回可展示的资源。',
    error_code: status.error_code || 'PARSE-UNEXPECTED',
    error_hint: '请稍后再试；若持续出现，请反馈错误码和原链接。',
    retryable: true,
    items: [],
  };
  next.items = Array.isArray(next.items) ? next.items : [];
  return next;
}

function replaceSourceSection(group) {
  const oldSection = $('results').querySelector(`.source[data-group="${group}"]`);
  if (!oldSection) { render(); return; }
  const scrollTop = window.scrollY;
  oldSection.replaceWith(buildSourceSection(state.results[group], group));
  updateSummary();
  applyVisibility();
  syncFilterButtons();
  updateCounter();
  // 卡片从错误态变成缩略图后高度会变化，保持用户当前阅读位置。
  window.scrollTo(0, scrollTop);
}

function setRetryBusy(group, busy) {
  state.retryGroup = busy ? group : null;
  $('parse').disabled = busy || state.parseInProgress;
  $('clear').disabled = busy || state.parseInProgress;
  $('paste').disabled = busy || state.parseInProgress;
  $('links').disabled = busy || state.parseInProgress;
  $('profile-mode').disabled = busy || state.parseInProgress;
  document.querySelectorAll('.retry-parse').forEach((node) => {
    node.disabled = busy;
    if (+node.dataset.group === group) node.textContent = busy ? '重试中…' : '重新解析';
  });
  const section = $('results').querySelector(`.source[data-group="${group}"]`);
  if (section) section.classList.toggle('is-retrying', busy);
}

function mergeProfileRetryResult(previous, incoming) {
  const prevItems = Array.isArray(previous && previous.items) ? previous.items : [];
  const nextItems = Array.isArray(incoming && incoming.items) ? incoming.items : [];
  if (!prevItems.length) return { merged: incoming, addedCount: nextItems.length };
  if (!nextItems.length) {
    return {
      merged: {
        ...previous,
        error: incoming.error || previous.error || '',
        error_code: incoming.error_code || previous.error_code || '',
        error_hint: incoming.error_hint || previous.error_hint || '',
      },
      addedCount: 0,
    };
  }
  const seen = new Set(prevItems.map((it) => String(it.media_url || it.suggested_name || '')));
  const appended = [];
  nextItems.forEach((it) => {
    const key = String(it.media_url || it.suggested_name || '');
    if (!key || seen.has(key)) return;
    seen.add(key);
    appended.push(it);
  });
  return {
    merged: {
      ...previous,
      title: incoming.title || previous.title,
      author: incoming.author || previous.author,
      error: incoming.error || previous.error || '',
      error_code: incoming.error_code || previous.error_code || '',
      error_hint: incoming.error_hint || previous.error_hint || '',
      items: prevItems.concat(appended),
    },
    addedCount: appended.length,
  };
}

async function retryOne(button) {
  const group = +button.dataset.group;
  const previous = state.results[group];
  if (!previous) { toast('该条解析记录已经失效。'); return; }
  if (state.parseInProgress || state.retryGroup !== null) {
    toast('已有解析任务正在进行，请等待结束或先终止当前任务。');
    return;
  }
  const source = previous.page_url || previous.source_url;
  if (!source) { toast('该条记录没有可重新解析的原链接。'); return; }
  const isProfile = previous.origin_type === 'profile';
  const viewGeneration = state.viewGeneration;
  setRetryBusy(group, true);
  try {
    const job = await api().start_parse(source, isProfile);
    if (!job.ok) throw new Error(job.message);
    let status;
    while (true) {
      await new Promise((resolve) => setTimeout(resolve, 250));
      status = await api().parse_status(job.job_id);
      if (state.viewGeneration !== viewGeneration) return;
      if (status.done) break;
    }
    const rawNext = retryResult(previous, status);
    let addedProfileCount = null;
    if (isProfile) {
      const { merged, addedCount } = mergeProfileRetryResult(previous, rawNext);
      addedProfileCount = addedCount;
      state.results[group] = preserveItemState(merged, previous);
    } else {
      state.results[group] = preserveItemState(rawNext, previous);
    }
    replaceSourceSection(group);
    if (!$('history-popover').hidden) setTimeout(loadParseHistory, 150);
    const current = state.results[group];
    if (isProfile) {
      toast(
        addedProfileCount > 0
          ? `主页补充解析完成：共 ${current.items.length} 个资源（本轮新增 ${addedProfileCount} 个）。`
          : `主页补充解析完成：共 ${current.items.length} 个资源（本轮未发现更多新增）。`,
      );
    } else {
      toast(current.items.length
        ? `第 ${group + 1} 条重新解析成功，其他结果保持不变。`
        : `[${current.error_code || 'PARSE-UNKNOWN'}] ${current.error || '重新解析仍未返回资源。'}`);
    }
  } catch (error) {
    if (state.viewGeneration === viewGeneration) {
      toast(error.message || '该条链接重新解析失败，请稍后再试。');
    }
  } finally {
    if (state.viewGeneration === viewGeneration) setRetryBusy(group, false);
    else state.retryGroup = null;
  }
}

// 切换单张卡片的选中态（O(1)，不触发重建）。
function toggleCard(card) {
  const ref = itemAt(card);
  if (!ref) return;
  const next = ref.item.selected === false;
  ref.item.selected = next;
  const check = card.querySelector('.resource-check');
  if (check) check.checked = next;
  card.classList.toggle('checked', next);
  card.setAttribute('aria-checked', next);
  updateCounter();
}

/* ── 事件委托：绑定一次，跨渲染复用 ── */
function bindResultsDelegation() {
  const box = $('results');
  bindHoverDelegation(box, {
    getHoverCard: () => hoverCard,
    startHoverPreview,
    stopHoverPreview,
  });

  // 记录当前悬停的任意素材卡片（含图片与视频），供空格键 QuickLook 预览使用。
  box.addEventListener('pointerover', (event) => {
    const card = event.target.closest('.media');
    if (card) pointerCard = card;
  });
  box.addEventListener('pointerout', (event) => {
    const card = event.target.closest('.media');
    if (card && card === pointerCard && !card.contains(event.relatedTarget)) {
      pointerCard = null;
    }
  });

  // 捕获阶段处理缩略图加载与降级，避免在 HTML 中写内联 onload/onerror。
  box.addEventListener('load', (event) => {
    const target = event.target;
    if (target && target.classList && target.classList.contains('thumb-main')) {
      sizeThumbnail(target);
    }
  }, true);
  box.addEventListener('error', (event) => {
    const target = event.target;
    if (!target || !target.classList) return;
    if (target.tagName === 'IMG' && (target.classList.contains('thumb-main') || target.classList.contains('thumb-blur'))) {
      const baseSrc = target.dataset.baseSrc || target.getAttribute('src') || '';
      const attempt = Number(target.dataset.retryCount || 0);
      if (baseSrc.startsWith('http://127.0.0.1:') && attempt < 2) {
        target.dataset.baseSrc = baseSrc;
        target.dataset.retryCount = String(attempt + 1);
        const sep = baseSrc.includes('?') ? '&' : '?';
        setTimeout(() => {
          if (target.isConnected) target.src = `${baseSrc}${sep}retry=${attempt + 1}`;
        }, attempt === 0 ? 200 : 600);
        return;
      }
    }
    if (target.classList.contains('thumb-blur')) {
      target.remove();
    } else if (target.classList.contains('thumb-main')) {
      const fallback = document.createElement('span');
      fallback.className = 'thumb-empty';
      fallback.innerHTML = IMAGE_FALLBACK_SVG;
      target.replaceWith(fallback);
    }
  }, true);

  box.addEventListener('click', async (event) => {
    const preview = event.target.closest('.preview-button');
    if (preview) {
      event.stopPropagation();
      const ref = itemAt(preview);
      if (ref) openMediaPreview(ref.item, preview);
      return;
    }
    const saveBtn = event.target.closest('.save-one');
    if (saveBtn) { event.stopPropagation(); saveOne(saveBtn); return; }
    const toggle = event.target.closest('.group-toggle');
    if (toggle) {
      const g = +toggle.dataset.group;
      const entries = state.results[g].items.map((item, index) => ({ group: g, index, item })).filter(visibleEntry);
      if (!entries.length) return;
      setSelection(entries, entries.some((e) => e.item.selected === false));
      return;
    }
    const copy = event.target.closest('.copy-link');
    if (copy) {
      const url = copy.dataset.url;
      if (!url) { toast('该条目没有可用链接。'); return; }
      try {
        const ok = await copyToClipboard(url);
        toast(ok ? '原链接已复制。' : '复制失败，请手动复制。');
      } catch {
        toast('复制失败，请手动复制。');
      }
      return;
    }
    const retry = event.target.closest('.retry-parse');
    if (retry) {
      retryOne(retry);
      return;
    }
    const card = event.target.closest('.media');
    if (card && !event.target.closest('button,input,select')) toggleCard(card);
  });

  box.addEventListener('change', (event) => {
    const quality = event.target.closest('.quality-select');
    if (quality) {
      const card = quality.closest('.media');
      if (card === hoverCard) stopHoverPreview();
      const groupIndex = +quality.dataset.group;
      const itemIndex = +quality.dataset.item;
      const group = state.results[groupIndex];
      const item = group && group.items[itemIndex];
      if (item) {
        item.media_url = quality.value;
        const option = (item.quality_options || []).find((value) => value.url === quality.value);
        item.quality_label = option ? option.label : '';
        item.save_state = '';
        if (card) syncCardAfterQualityChange(card, groupIndex, itemIndex, item);
      }
      event.stopPropagation();
      return;
    }
    const check = event.target.closest('.resource-check');
    if (!check) return;
    const card = check.closest('.media');
    const ref = itemAt(card);
    if (!ref) return;
    ref.item.selected = check.checked;
    card.classList.toggle('checked', check.checked);
    card.setAttribute('aria-checked', check.checked);
    updateCounter();
  });

  box.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter') return;
    if (event.target.closest('button,input,select')) return;
    const card = event.target.closest('.media');
    if (card) { event.preventDefault(); toggleCard(card); }
  });
}

/* ── 回到顶部 ───────────────────────── */
function bindToTop() {
  const btn = $('to-top');
  const onScroll = () => btn.classList.toggle('show', window.scrollY > 240);
  window.addEventListener('scroll', onScroll, { passive: true });
  btn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
  onScroll();
}

function syncSaveBarHeight() {
  const bar = document.querySelector('.save-bar');
  if (!bar || !bar.offsetHeight) return;
  document.documentElement.style.setProperty('--save-bar-height', `${Math.ceil(bar.getBoundingClientRect().height)}px`);
}

function bindSaveBarHeight() {
  const bar = document.querySelector('.save-bar');
  if (!bar) return;
  if ('ResizeObserver' in window) new ResizeObserver(syncSaveBarHeight).observe(bar);
  window.addEventListener('resize', syncSaveBarHeight, { passive: true });
  syncSaveBarHeight();
}

function clearWorkspace() {
  stopHoverPreview();
  pointerCard = null;
  state.viewGeneration += 1;
  state.results = [];
  state.filter = 'all';
  state.hideSaved = false;
  state.composerCollapsed = false;
  $('links').value = '';
  updateLinkCount();
  $('workspace').hidden = true;
  $('results').innerHTML = '';
  $('summary').textContent = '';
  updateCounter();
  setDownloadStatus('');
  setDuplicateDetails([]);
  setFailureDetails([]);
  const notice = $('toast');
  notice.classList.remove('show');
  notice.textContent = '';
  syncResultPresence();
  syncComposerLayout();
  $('links').focus();
}

async function initialize() {
  const initial = await api().get_initial_state();
  $('folder').value = initial.folder;
  state.maxBatchLinks = Math.max(1, Number(initial.max_batch_links) || 1);
  state.historyLimit = Math.max(1, Number(initial.history_limit) || 1);
  updateProfileMode();
  $('history-limit-copy').textContent = `保存在本机，最多 ${state.historyLimit} 条`;
  const version = initial.version || '未知';
  const build = initial.build ? ` (${initial.build})` : '';
  $('runtime-version').textContent = `v${version}`;
  $('runtime-version').title = initial.app_path
    ? `v${version}${build} · 实际运行位置：${initial.app_path}`
    : `v${version}${build}`;
  renderDiagnostics(initial.runtime || {});
  updateLinkCount();
  syncResultPresence(true);
  syncComposerLayout();
  if (window.PickerPlugin && window.PickerPlugin.init) {
    window.PickerPlugin.init(initial.plugin || null);
  }
}

window.addEventListener('pywebviewready', initialize);
window.addEventListener('focus', () => {
  const bridge = api();
  if (bridge && bridge.clear_notification) bridge.clear_notification();
  if (window.PickerPlugin && window.PickerPlugin.refreshState) {
    window.PickerPlugin.refreshState();
  }
});

$('history-button').addEventListener('click', () => {
  closeDiagnostics();
  if ($('history-popover').hidden) openParseHistory(); else closeParseHistory();
});
$('history-close').addEventListener('click', closeParseHistory);
$('diagnostics-button').addEventListener('click', () => {
  if ($('runtime-popover').hidden) openDiagnostics(); else closeDiagnostics();
});
$('runtime-close').addEventListener('click', closeDiagnostics);
$('refresh-diagnostics').addEventListener('click', loadDiagnostics);
$('export-diagnostics').addEventListener('click', async () => {
  const result = await api().export_diagnostics();
  if (!result.cancelled) toast(result.message || '诊断包导出完成。');
});

async function exportHistory(format) {
  const query = $('history-search').value.trim();
  const result = await api().export_parse_history(format, query, state.historyFilter);
  if (!result.cancelled) toast(result.message || '解析记录导出完成。');
}
$('export-history-csv').addEventListener('click', () => exportHistory('csv'));
$('export-history-txt').addEventListener('click', () => exportHistory('txt'));
$('clear-history').addEventListener('click', async () => {
  const bridge = api();
  if (!bridge || !bridge.delete_parse_history) return;
  const query = $('history-search').value.trim();
  const hasFilter = Boolean(query || state.historyFilter !== 'all');
  const promptText = hasFilter
    ? `确认删除当前筛选出的 ${historyShownCount} 条解析记录吗？`
    : `确认清空全部 ${historyTotalCount} 条本地解析记录吗？此操作不可撤销。`;
  if (!window.confirm(promptText)) return;
  const result = await bridge.delete_parse_history(null, query, state.historyFilter);
  toast(result.message || '已清空本地解析记录。');
  if (result.ok) loadParseHistory();
});

$('history-search').addEventListener('input', () => {
  clearTimeout(historySearchTimer);
  historySearchTimer = setTimeout(loadParseHistory, 180);
});
document.querySelectorAll('[data-history-filter]').forEach((button) => button.addEventListener('click', () => {
  state.historyFilter = button.dataset.historyFilter || 'all';
  document.querySelectorAll('[data-history-filter]').forEach((node) => node.setAttribute('aria-pressed', String(node === button)));
  loadParseHistory();
}));

$('history-list').addEventListener('click', async (event) => {
  const fillBtn = event.target.closest('.history-fill');
  if (fillBtn && fillBtn.dataset.fillUrl) {
    const url = fillBtn.dataset.fillUrl;
    $('links').value += ($('links').value ? '\n' : '') + url;
    updateLinkCount();
    closeParseHistory();
    $('links').focus();
    toast('已将历史链接填入输入框。');
    return;
  }
  const deleteBtn = event.target.closest('.history-delete');
  if (deleteBtn && deleteBtn.dataset.deleteId !== undefined) {
    const bridge = api();
    if (!bridge || !bridge.delete_parse_history) return;
    const result = await bridge.delete_parse_history(Number(deleteBtn.dataset.deleteId));
    toast(result.message || '已删除该条解析记录。');
    if (result.ok) loadParseHistory();
    return;
  }
  const link = event.target.closest('[data-history-url]');
  if (!link || !link.dataset.historyUrl) return;
  try {
    const ok = await copyToClipboard(link.dataset.historyUrl);
    toast(ok ? '解析前链接已复制。' : '复制失败，请手动复制。');
  } catch {
    toast('复制失败，请手动复制。');
  }
});

document.addEventListener('click', (event) => {
  if (!$('media-preview').hidden && event.target === $('media-preview')) closeMediaPreview();
  if (!$('history-popover').hidden && !event.target.closest('#history-popover,#history-button')) closeParseHistory();
  if (!$('runtime-popover').hidden && !event.target.closest('#runtime-popover,#diagnostics-button')) closeDiagnostics();
});
function hasOpenPopover() {
  const pluginPopover = $('plugin-popover');
  return Boolean(
    !$('history-popover').hidden
    || !$('runtime-popover').hidden
    || (pluginPopover && !pluginPopover.hidden)
  );
}

function isEditableElement(target) {
  if (!target) return false;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(target.isContentEditable);
}

function triggerQuickLook() {
  let candidate = (pointerCard && pointerCard.isConnected && pointerCard.offsetParent !== null)
    ? pointerCard
    : null;
  if (!candidate && document.activeElement) {
    const focused = document.activeElement.closest('.media');
    if (focused && focused.offsetParent !== null) candidate = focused;
  }
  if (!candidate) {
    candidate = Array.from(document.querySelectorAll('#results .media')).find((node) => node.offsetParent !== null) || null;
  }
  if (!candidate) return false;
  const ref = itemAt(candidate);
  if (!ref) return false;
  openMediaPreview(ref.item, candidate, { group: ref.group, index: ref.index });
  return true;
}

document.addEventListener('keydown', (event) => {
  const mod = event.metaKey || event.ctrlKey;
  if (!$('media-preview').hidden) {
    if (event.key === 'Escape') { closeMediaPreview(); return; }
    if (event.key === 'ArrowLeft') { event.preventDefault(); stepMediaPreview(-1); return; }
    if (event.key === 'ArrowRight') { event.preventDefault(); stepMediaPreview(1); return; }
    if (event.key === ' ') {
      event.preventDefault();
      const video = $('media-preview-content').querySelector('video');
      if (video) {
        if (video.paused) video.play().catch(() => {});
        else video.pause();
      } else {
        closeMediaPreview();
      }
      return;
    }
    return;
  }
  if (event.key === 'Escape' && !$('history-popover').hidden) {
    closeParseHistory();
    $('history-button').focus();
    return;
  }
  if (event.key === 'Escape' && !$('runtime-popover').hidden) {
    closeDiagnostics();
    $('diagnostics-button').focus();
    return;
  }
  if (hasOpenPopover()) return;

  // Cmd/Ctrl + Enter：直接触发解析
  if (mod && event.key === 'Enter') {
    if (!state.parseInProgress && state.retryGroup === null && $('links').value.trim()) {
      event.preventDefault();
      startParseText($('links').value, $('profile-mode').checked);
    }
    return;
  }
  // Cmd/Ctrl + L：展开并聚焦链接输入区
  if (mod && event.key.toLowerCase() === 'l') {
    event.preventDefault();
    setComposerCollapsed(false);
    $('links').focus();
    $('links').select();
    return;
  }
  // Cmd/Ctrl + S：保存已选资源
  if (mod && event.key.toLowerCase() === 's') {
    if (!$('workspace').hidden && !state.saveInProgress && selectedValues().length > 0) {
      event.preventDefault();
      startSave(selectedValues());
    }
    return;
  }
  // Cmd/Ctrl + A：画布内全选当前可见素材
  if (mod && event.key.toLowerCase() === 'a' && !isEditableElement(event.target) && !$('workspace').hidden) {
    event.preventDefault();
    setSelection(allItems().filter(visibleEntry), true);
    return;
  }
  // Space：QuickLook 快速预览当前悬停/聚焦/首个素材
  if (event.key === ' ' && !mod && !event.altKey && !isEditableElement(event.target) && !event.target.closest('button,a,summary') && !$('workspace').hidden) {
    if (triggerQuickLook()) event.preventDefault();
  }
});
$('media-preview-close').addEventListener('click', closeMediaPreview);
document.addEventListener('visibilitychange', () => { if (document.hidden) stopHoverPreview(); });
window.addEventListener('blur', stopHoverPreview);
bindResultsDelegation();
bindToTop();
bindSaveBarHeight();
$('links').addEventListener('input', updateLinkCount);
$('links').addEventListener('paste', () => {
  setTimeout(() => {
    updateLinkCount();
    const autoToggle = $('auto-parse-toggle');
    if (
      autoToggle
      && autoToggle.checked
      && !state.parseInProgress
      && state.retryGroup === null
      && extractInputLinks($('links').value).length > 0
    ) {
      startParseText($('links').value, $('profile-mode').checked);
    }
  }, 0);
});
document.addEventListener('paste', (event) => {
  if (isEditableElement(event.target) || hasOpenPopover() || !$('media-preview').hidden) return;
  const text = (event.clipboardData && event.clipboardData.getData('text/plain')) || '';
  if (!extractInputLinks(text).length) return;
  event.preventDefault();
  setComposerCollapsed(false);
  $('links').value = ($('links').value.trim() ? `${$('links').value}\n` : '') + text.trim();
  updateLinkCount();
  const autoToggle = $('auto-parse-toggle');
  if (autoToggle && autoToggle.checked && !state.parseInProgress && state.retryGroup === null) {
    startParseText($('links').value, $('profile-mode').checked);
  } else {
    $('links').focus();
    toast('已粘贴链接，按快捷键或点击「解析链接」开始。');
  }
});
$('profile-mode').addEventListener('change', updateProfileMode);
if ($('auto-parse-toggle')) {
  $('auto-parse-toggle').checked = readAutoParsePref();
  $('auto-parse-toggle').addEventListener('change', (event) => {
    const enabled = Boolean(event.target.checked);
    writeAutoParsePref(enabled);
    toast(enabled ? '已开启粘贴即解析。' : '已关闭粘贴即解析。');
  });
}
// 适配 macOS / Windows 快捷键符号
if (!/Mac|iPhone|iPad/i.test(navigator.platform || navigator.userAgent || '')) {
  document.querySelectorAll('[data-mod-key]').forEach((node) => { node.textContent = 'Ctrl'; });
}
updateLinkCount();
syncComposerLayout();

/* ── 顶部输入区按钮 ─────────────────── */
$('clear').addEventListener('click', clearWorkspace);
if ($('clear-compact')) $('clear-compact').addEventListener('click', clearWorkspace);
if ($('collapse-composer')) {
  $('collapse-composer').addEventListener('click', () => setComposerCollapsed(true));
}
if ($('expand-composer')) {
  $('expand-composer').addEventListener('click', () => {
    setComposerCollapsed(false);
    $('links').focus();
  });
}
if ($('composer-collapsed-bar')) {
  $('composer-collapsed-bar').addEventListener('click', (event) => {
    if (event.target.closest('button')) return;
    setComposerCollapsed(false);
    $('links').focus();
  });
}
$('paste').addEventListener('click', async () => {
  try {
    const bridge = api();
    let text = '';
    if (bridge && bridge.clipboard_text) {
      const result = await bridge.clipboard_text();
      if (!result.ok) throw new Error(result.message);
      text = result.text || '';
    } else {
      text = await navigator.clipboard.readText();
    }
    if (!text.trim()) { toast('剪贴板里没有可粘贴的文字。'); return; }
    $('links').value += ($('links').value ? '\n' : '') + text;
    updateLinkCount();
    const autoToggle = $('auto-parse-toggle');
    if (
      autoToggle
      && autoToggle.checked
      && !state.parseInProgress
      && state.retryGroup === null
      && extractInputLinks($('links').value).length > 0
    ) {
      startParseText($('links').value, $('profile-mode').checked);
      return;
    }
    $('links').focus();
  } catch (error) { toast(error.message || '无法读取剪贴板，请手动粘贴。'); }
});

async function monitorParse(jobId, viewGeneration) {
  let lastRendered = 0;
  try {
    while (true) {
      await new Promise((resolve) => setTimeout(resolve, 250));
      const status = await api().parse_status(jobId);
      if (state.viewGeneration !== viewGeneration) return;
      const completed = status.completed || 0;
      const total = status.total || 0;
      const copy = status.cancel_requested
        ? '正在终止解析…'
        : (status.done ? (status.cancelled ? '已终止解析' : '解析完成') : `正在解析 ${Math.min(completed + 1, total || 1)}/${total || '…'}`);
      setParseProgress(completed, total, copy);
      const incoming = status.results || [];
      if (status.done) {
        const prevLength = state.results.length;
        const incomingMapped = incoming.map((result, index) => preserveItemState(result, state.results[index]));
        const keepLiveHover = Boolean(
          lastRendered > 0
          && lastRendered === incomingMapped.length
          && hoverCard
          && hoverCard.isConnected,
        );
        state.results = incomingMapped;
        if (keepLiveHover) {
          updateSummary();
          applyVisibility();
          syncFilterButtons();
          updateCounter();
          syncResultPresence();
        } else if (lastRendered > 0 && incomingMapped.length > prevLength) {
          appendSourceSections(prevLength);
        } else {
          const scrollTop = window.scrollY;
          render();
          if (scrollTop > 0) window.scrollTo(0, scrollTop);
        }
      } else if (incoming.length > lastRendered) {
        const prevLength = state.results.length;
        state.results = incoming.map((result, index) => preserveItemState(result, state.results[index]));
        appendSourceSections(prevLength);
        lastRendered = incoming.length;
      }
      if (!status.done) continue;
      state.parseJobId = '';
      setBusy(false);
      if (!$('history-popover').hidden) setTimeout(loadParseHistory, 150);
      if (window.PickerPlugin && window.PickerPlugin.refreshState) {
        setTimeout(() => window.PickerPlugin.refreshState(), 180);
      }
      toast(status.error_code && status.error_code !== 'PARSE-CANCELLED'
        ? `[${status.error_code}] ${status.message}`
        : status.message);
      return;
    }
  } catch (error) {
    if (state.viewGeneration !== viewGeneration) return;
    state.parseJobId = '';
    setBusy(false);
    toast(error.message || '无法读取解析进度，请重新打开程序后再试。');
  }
}

async function startParseText(rawText, profileMode = false) {
  if (state.parseInProgress || state.retryGroup !== null) {
    toast('已有解析任务正在进行，请等待结束或先终止当前任务。');
    return false;
  }
  const total = profileMode ? 1 : Math.min(extractInputLinks(rawText).length, state.maxBatchLinks);
  setBusy(true, total);
  try {
    const job = await api().start_parse(rawText, profileMode);
    if (!job.ok) throw new Error(job.message);
    const viewGeneration = ++state.viewGeneration;
    stopHoverPreview();
    state.results = [];
    $('results').innerHTML = '';
    setDuplicateDetails([]);
    setFailureDetails([]);
    setDownloadStatus('');
    syncResultPresence();
    $('workspace').hidden = true;
    state.parseJobId = job.job_id;
    state.filter = 'all';
    state.hideSaved = false;
    state.composerCollapsed = true;
    syncComposerLayout();
    monitorParse(job.job_id, viewGeneration);
    return true;
  } catch (error) {
    setBusy(false);
    toast(error.message || '解析过程出现异常，请重新打开程序后再试。');
    return false;
  }
}

$('parse').addEventListener('click', () => {
  startParseText($('links').value, $('profile-mode').checked);
});

window.PickerWorkspace = {
  toast,
  copyToClipboard,
  isParseBusy() {
    return Boolean(state.parseInProgress || state.retryGroup !== null);
  },
  maxBatchLinks() {
    return Math.max(1, Number(state.maxBatchLinks) || 30);
  },
  closeMainPopovers() {
    closeParseHistory();
    closeDiagnostics();
  },
  loadPreparsedResults(incomingResults = []) {
    if (state.parseInProgress || state.retryGroup !== null) {
      toast('主界面正在解析，请等待当前任务完成后再打开预解析结果。');
      return false;
    }
    const valid = Array.isArray(incomingResults) ? incomingResults : [];
    if (!valid.length) return false;
    state.viewGeneration += 1;
    state.filter = 'all';
    state.hideSaved = false;
    state.results = state.results.length ? state.results.concat(valid) : valid.slice();
    state.composerCollapsed = true;
    render();
    const workspace = $('workspace');
    if (workspace) workspace.scrollIntoView({ behavior: 'smooth', block: 'start' });
    return true;
  },
  async parseLinksDirectly(links = []) {
    const cleaned = (Array.isArray(links) ? links : []).map((u) => String(u || '').trim()).filter(Boolean);
    if (!cleaned.length) return false;
    if ($('profile-mode').checked) {
      $('profile-mode').checked = false;
      updateProfileMode();
    }
    return startParseText(cleaned.join('\n'), false);
  },
};

async function requestCancelParse() {
  if (!state.parseJobId) return;
  const buttons = [$('cancel-parse'), $('cancel-parse-compact')].filter(Boolean);
  buttons.forEach((button) => {
    button.disabled = true;
    button.textContent = '终止中…';
  });
  setParseProgress(0, 0, '正在终止解析…');
  try { await api().cancel_parse(state.parseJobId); }
  catch {
    buttons.forEach((button) => {
      button.disabled = false;
      button.textContent = '终止解析';
    });
    toast('终止请求未送达，请再试一次。');
  }
}
$('cancel-parse').addEventListener('click', requestCancelParse);
if ($('cancel-parse-compact')) $('cancel-parse-compact').addEventListener('click', requestCancelParse);

/* ── 工具栏 ─────────────────────────── */
$('sel-all').addEventListener('click', () => setSelection(allItems().filter(visibleEntry), true));
$('sel-none').addEventListener('click', () => setSelection(allItems().filter(visibleEntry), false));
$('sel-invert').addEventListener('click', () => {
  allItems().filter(visibleEntry).forEach((e) => { e.item.selected = e.item.selected === false; });
  syncSelectionUI();
  updateCounter();
});
// 筛选仅切换 CSS class + 空态，不重建 DOM。
function setFilter(next) {
  state.filter = next === 'all' ? 'all' : (state.filter === next ? 'all' : next);
  applyVisibility();
  syncFilterButtons();
  updateCounter();
}
if ($('filter-all')) $('filter-all').addEventListener('click', () => setFilter('all'));
$('filter-video').addEventListener('click', () => setFilter('video'));
$('filter-image').addEventListener('click', () => setFilter('image'));
$('hide-saved').addEventListener('click', () => { state.hideSaved = !state.hideSaved; applyVisibility(); syncFilterButtons(); updateCounter(); });

/* ── 保存栏 ─────────────────────────── */
$('choose').addEventListener('click', async () => {
  const folder = await api().choose_folder();
  if (folder) $('folder').value = folder;
});
$('open-folder').addEventListener('click', async () => {
  const bridge = api();
  if (!bridge || !bridge.open_folder) return;
  const result = await bridge.open_folder($('folder').value);
  if (!result.ok) toast(result.message || '无法打开保存目录。');
});
$('download').addEventListener('click', () => startSave(selectedValues()));
if ($('download-visible')) {
  $('download-visible').addEventListener('click', () => startSave(visibleSelectedValues()));
}
$('cancel-download').addEventListener('click', async () => {
  if (!state.activeDownloadJobId) return;
  const button = $('cancel-download');
  button.disabled = true;
  button.textContent = '取消中…';
  try {
    await api().cancel_download(state.activeDownloadJobId);
  } catch {
    button.disabled = false;
    button.textContent = '取消保存';
    toast('取消保存请求未送达，请再试一次。');
  }
});
$('retry-failed').addEventListener('click', async () => {
  if (!state.lastDownloadJobId || state.saveInProgress) return;
  const viewGeneration = state.viewGeneration;
  state.saveInProgress = true;
  state.activeDownloadJobId = '';
  updateCounter();
  setDownloadStatus('正在重试失败项…', 'working');
  try {
    const job = await api().retry_download(state.lastDownloadJobId, $('folder').value);
    if (!job.ok) throw new Error(job.message);
    state.activeDownloadJobId = job.job_id;
    monitorDownload(job.job_id, viewGeneration);
  } catch (error) {
    state.saveInProgress = false;
    state.activeDownloadJobId = '';
    updateCounter();
    setDownloadStatus('重试未开始', 'err');
    toast(error.message || '重试失败项时出现错误。');
  }
});
