'use strict';

(function (root) {
  function escapeHtml(value = '') {
    return String(value).replace(/[&<>'"]/g, (c) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      "'": '&#39;',
      '"': '&quot;',
    }[c]));
  }

  function extractInputLinks(text = '') {
    const matches = String(text).match(/https?:\/\/[^\s"'<>，。；！？、（）【】《》\u4e00-\u9fff]+/g) || [];
    return [...new Set(matches.map((raw) => raw.trim().replace(/[).,;，。]+$/g, '')).filter(Boolean))];
  }

  function isLiveItem(item) {
    if (!item || item.kind === 'image') return false;
    return Boolean(
      item.is_live
      || item.live_photo
      || item.media_type === 'live'
      || /live/i.test(String(item.relationship_note || ''))
    );
  }

  function badgeFor(item) {
    if (item.kind === 'image') return '<span class="badge image">图片</span>';
    return isLiveItem(item)
      ? '<span class="badge live">Live 图</span>'
      : '<span class="badge video">视频</span>';
  }

  function formatHistoryTime(value = '') {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value || '时间未知';
    const pad = (number) => String(number).padStart(2, '0');
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }

  function preserveItemState(result, previous) {
    if (!previous || previous.source_url !== result.source_url) return result;
    const oldItems = new Map(
      (previous.items || []).map((item) => [`${item.kind}\0${item.suggested_name || item.media_url}`, item])
    );
    (result.items || []).forEach((item) => {
      const old = oldItems.get(`${item.kind}\0${item.suggested_name || item.media_url}`);
      if (!old) return;
      item.selected = old.selected;
      item.save_state = old.save_state;
      if ((item.quality_options || []).some((option) => option.url === old.media_url)) {
        item.media_url = old.media_url;
        item.quality_label = old.quality_label;
      }
    });
    return result;
  }

  function finishMessage(status) {
    const total = Number(status.total) || 0;
    const completed = Number(status.completed) || 0;
    const saved = Number(status.saved) || 0;
    const existing = Number(status.existing) || 0;
    const failed = Number(status.failed) || 0;
    const cancelled = Number(status.cancelled) || 0;
    const pieces = [`已处理 ${completed}/${total}`];
    // Report only result categories that actually occurred in this run.
    // This keeps the fixed bar concise and makes every displayed number
    // useful: saved first, then true duplicates, then failures/cancellations.
    if (saved) pieces.push(`新保存 ${saved} 项`);
    if (existing) pieces.push(`内容重复 ${existing} 项`);
    if (failed) pieces.push(`失败 ${failed} 项`);
    if (cancelled) pieces.push(`已取消 ${cancelled} 项`);
    if (status.renamed) pieces.push(`同名改名 ${status.renamed} 项`);
    const unclassified = completed - saved - existing - failed - cancelled;
    if (unclassified > 0) pieces.push(`未分类 ${unclassified} 项`);
    const prefix = status.cancel_requested && cancelled ? '保存已取消' : '保存完成';
    return `${prefix} · ${pieces.join(' · ')}`;
  }

  function bindHoverDelegation(box, handlers) {
    box.addEventListener('pointerover', (event) => {
      if (event.pointerType !== 'mouse') return;
      const card = event.target.closest('.media[data-kind="video"]');
      if (card && !card.contains(event.relatedTarget)) handlers.startHoverPreview(card);
    });
    box.addEventListener('pointerout', (event) => {
      const card = event.target.closest('.media[data-kind="video"]');
      if (card && card === handlers.getHoverCard() && !card.contains(event.relatedTarget)) {
        handlers.stopHoverPreview();
      }
    });
  }

  const exported = {
    escapeHtml,
    extractInputLinks,
    isLiveItem,
    badgeFor,
    formatHistoryTime,
    preserveItemState,
    finishMessage,
    bindHoverDelegation,
  };

  root.PickerCore = exported;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = exported;
  }
})(typeof globalThis !== 'undefined' ? globalThis : window);
