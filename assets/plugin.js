'use strict';

(() => {
  const { escapeHtml, formatHistoryTime } = window.PickerCore;
  const $ = (id) => document.getElementById(id);
  const api = () => window.pywebview && window.pywebview.api;
  const workspace = () => window.PickerWorkspace || {};

  let pluginState = null;
  let loadedFolderVideos = [];
  let baselinePickerOpen = false;
  let pollTimer = 0;
  let busyOperation = false;
  let loginDetectedNotified = false;

  function notify(message) {
    if (workspace().toast) workspace().toast(message);
  }

  function isOpen() {
    const popover = $('plugin-popover');
    return Boolean(popover && !popover.hidden);
  }

  function setEntryExpanded(expanded) {
    const val = String(Boolean(expanded));
    const topBtn = $('plugin-button');
    if (topBtn) topBtn.setAttribute('aria-expanded', val);
  }

  function openPopover() {
    if (workspace().closeMainPopovers) workspace().closeMainPopovers();
    const popover = $('plugin-popover');
    if (!popover) return;
    popover.hidden = false;
    setEntryExpanded(true);
    refreshState();
  }

  function closePopover() {
    const popover = $('plugin-popover');
    if (!popover || popover.hidden) return;
    popover.hidden = true;
    setEntryExpanded(false);
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    pollTimer = 0;
    if (!pluginState) return;
    const fast = Boolean(
      pluginState.login_in_progress
      || pluginState.checking
      || pluginState.preparsing
      || pluginState.unfavoriting
    );
    if (!fast && !pluginState.enabled && !isOpen()) return;
    const delay = fast ? 1800 : (isOpen() ? 8000 : 15000);
    pollTimer = setTimeout(() => {
      refreshState({ silent: true });
    }, delay);
  }

  function renderTopbarButton(st) {
    const button = $('plugin-button');
    const badge = $('plugin-badge');
    const count = Number(st.total_queue_count) || 0;
    const isActive = Boolean(st.enabled && !st.last_error);
    const hasError = Boolean(st.enabled && st.last_error);
    if (button && badge) {
      button.classList.toggle('is-active', isActive);
      button.classList.toggle('has-error', hasError);
      button.title = st.enabled
        ? `抖音收藏监控：${st.monitor_label || '运行中'}${count ? `（${count} 条待处理）` : ''}`
        : '抖音收藏监控插件（默认关闭，点击配置）';
      badge.hidden = count <= 0;
      badge.textContent = count > 99 ? '99+' : String(count);
    }
  }

  function renderFolders(st) {
    const select = $('plugin-folder-select');
    if (!select) return;
    const folders = Array.isArray(st.folders) ? st.folders : [];
    const selectedId = String(st.selected_folder_id || '');
    if (!folders.length) {
      if (selectedId) {
        select.innerHTML = `<option value="${escapeHtml(selectedId)}" selected>${escapeHtml(st.selected_folder_name || selectedId)}</option>`;
      } else {
        select.innerHTML = '<option value="">请先登录后点击「刷新收藏夹」…</option>';
      }
      return;
    }
    const placeholder = selectedId ? '' : '<option value="" selected>请选择要监控的收藏夹…</option>';
    const options = folders.map((folder) => {
      const id = String(folder.collects_id || '');
      const countText = Number(folder.total_number) > 0 ? ` (${folder.total_number})` : '';
      const label = `${folder.name || id}${countText}`;
      return `<option value="${escapeHtml(id)}" ${id === selectedId ? 'selected' : ''}>${escapeHtml(label)}</option>`;
    }).join('');
    select.innerHTML = placeholder + options;
  }

  function renderBaselinePicker() {
    const picker = $('plugin-baseline-picker');
    const loadBtn = $('plugin-load-videos-btn');
    if (!picker) return;
    if (!baselinePickerOpen || !loadedFolderVideos.length) {
      picker.hidden = true;
      picker.innerHTML = '';
      if (loadBtn && !busyOperation) loadBtn.textContent = '选基点视频';
      return;
    }
    if (loadBtn && !busyOperation) loadBtn.textContent = '收起列表';
    const currentId = pluginState ? String(pluginState.baseline_aweme_id || '') : '';
    picker.hidden = false;
    picker.innerHTML = loadedFolderVideos.map((video, index) => {
      const id = String(video.aweme_id || '');
      const selected = id && id === currentId;
      const author = video.author ? ` · ${video.author}` : '';
      return `<button class="plugin-baseline-option${selected ? ' is-selected' : ''}" type="button" data-pick-baseline="${escapeHtml(id)}" data-pick-title="${escapeHtml(video.title || '')}">
        <span class="plugin-baseline-option-title">#${index + 1} ${escapeHtml(video.title || id)}</span>
        <span class="plugin-baseline-option-meta">${escapeHtml(video.media_type === 'video' ? '视频' : '图文')}${escapeHtml(author)}</span>
      </button>`;
    }).join('');
  }

  function renderQueue(st) {
    const list = $('plugin-queue-list');
    const summary = $('plugin-queue-summary');
    const loadPreparsedBtn = $('plugin-load-preparsed-btn');
    const parsePendingBtn = $('plugin-parse-pending-btn');
    const preparsePendingBtn = $('plugin-preparse-pending-btn');
    const clearBtn = $('plugin-clear-queue-btn');
    if (!list) return;

    const queue = Array.isArray(st.queue) ? st.queue : [];
    const pendingCount = Number(st.pending_count) || 0;
    const preparsedCount = Number(st.preparsed_count) || 0;
    const preparseEnabled = Boolean(st.auto_preparse);

    const maxBatch = Math.max(1, Number((workspace().maxBatchLinks && workspace().maxBatchLinks()) || 30));
    summary.textContent = (preparseEnabled || preparsedCount > 0)
      ? `待解析 ${pendingCount} 条 · 已预解析 ${preparsedCount} 条`
      : `待解析 ${pendingCount} 条`;
    loadPreparsedBtn.hidden = preparsedCount === 0;
    loadPreparsedBtn.textContent = `打开预解析 (${preparsedCount})`;
    parsePendingBtn.hidden = pendingCount === 0;
    parsePendingBtn.textContent = pendingCount > maxBatch
      ? `解析前 ${maxBatch} 条 (共 ${pendingCount} 条)`
      : `解析全部 (${pendingCount})`;
    // Hide pre-parse trigger completely when pre-parsing is turned OFF.
    preparsePendingBtn.hidden = !preparseEnabled || pendingCount === 0 || Boolean(st.preparsing);
    preparsePendingBtn.textContent = `预解析 (${pendingCount})`;
    clearBtn.disabled = queue.length === 0;

    if (!queue.length) {
      list.innerHTML = '<div class="plugin-queue-empty">暂无新收藏；扫描到后会自动保存，移交解析后自动清除对应记录。</div>';
      return;
    }

    list.innerHTML = queue.map((item) => {
      const id = String(item.aweme_id || '');
      const status = String(item.status || 'pending');
      const statusText = status === 'preparsed'
        ? `已预解析 (${item.item_count || 0} 项)`
        : (status === 'preparsing' ? '预解析中…' : (status === 'failed' ? '解析失败' : '待解析'));
      const metaParts = [];
      if (item.author) metaParts.push(item.author);
      if (item.folder_name) metaParts.push(item.folder_name);
      if (item.discovered_at) metaParts.push(formatHistoryTime(item.discovered_at));
      const preparseAction = preparseEnabled
        ? `<button class="history-mini-btn" type="button" data-queue-preparse="${escapeHtml(id)}" ${status === 'preparsing' ? 'disabled' : ''}>预解析</button>`
        : '';
      const actions = status === 'preparsed'
        ? `<button class="history-mini-btn" type="button" data-queue-load="${escapeHtml(id)}">打开筛选</button>`
        : `<button class="history-mini-btn" type="button" data-queue-parse="${escapeHtml(id)}">解析</button>
           ${preparseAction}
           ${item.share_url ? `<button class="history-mini-btn" type="button" data-queue-copy="${escapeHtml(item.share_url)}">复制链接</button>` : ''}`;
      const errBlock = item.error_message
        ? `<div class="plugin-queue-err">${escapeHtml(item.error_message)}</div>`
        : '';
      return `<article class="plugin-queue-item" role="listitem">
        <div class="plugin-queue-item-top">
          <span class="plugin-queue-title" title="${escapeHtml(item.title || id)}">${escapeHtml(item.title || id)}</span>
          <span class="plugin-queue-state ${escapeHtml(status)}">${escapeHtml(statusText)}</span>
        </div>
        ${errBlock}
        <div class="plugin-queue-item-foot">
          <span class="plugin-queue-item-meta">${escapeHtml(metaParts.join(' · ') || id)}</span>
          ${actions}
          <button class="history-mini-btn danger" type="button" data-queue-delete="${escapeHtml(id)}">移除</button>
        </div>
      </article>`;
    }).join('');
  }

  function renderUnfavoriteQueue(st) {
    const section = $('plugin-unfavorite-section');
    const list = $('plugin-unfavorite-list');
    const summary = $('plugin-unfavorite-summary');
    const runBtn = $('plugin-unfavorite-now-btn');
    const stopBtn = $('plugin-stop-unfavorite-btn');
    const clearBtn = $('plugin-clear-unfavorite-btn');
    if (!section || !list) return;

    const items = Array.isArray(st.unfavorite_queue) ? st.unfavorite_queue : [];
    const count = items.length;
    const running = Boolean(st.unfavoriting);
    // Keep the section and manual one-click button always visible so users
    // can always see and trigger manual unfavorite at any time.
    section.hidden = false;
    summary.textContent = running
      ? `执行中 ${st.unfavorite_progress || ''} · 剩余 ${count} 条`.trim()
      : `${count} 条`;

    runBtn.hidden = running;
    runBtn.disabled = count === 0 || !st.logged_in || Boolean(st.login_in_progress);
    runBtn.textContent = count > 0 ? `一键取消收藏 (${count})` : '一键取消收藏';
    stopBtn.hidden = !running;
    clearBtn.disabled = count === 0 || running;

    if (!count) {
      list.innerHTML = '<div class="plugin-queue-empty">暂无待取消项；移交解析后会自动在后台限速取消收藏，完成后自动清除。</div>';
      return;
    }

    list.innerHTML = items.map((item) => {
      const id = String(item.aweme_id || '');
      const status = String(item.status || 'ready');
      const statusText = status === 'failed' ? '取消失败' : (status === 'running' ? '取消中…' : '待取消');
      const metaParts = [];
      if (item.author) metaParts.push(item.author);
      if (item.parsed_at) metaParts.push(`获取于 ${formatHistoryTime(item.parsed_at)}`);
      const errBlock = item.error_message
        ? `<div class="plugin-queue-err">${escapeHtml(item.error_message)}</div>`
        : '';
      return `<article class="plugin-queue-item" role="listitem">
        <div class="plugin-queue-item-top">
          <span class="plugin-queue-title" title="${escapeHtml(item.title || id)}">${escapeHtml(item.title || id)}</span>
          <span class="plugin-queue-state ${escapeHtml(status)}">${escapeHtml(statusText)}</span>
        </div>
        ${errBlock}
        <div class="plugin-queue-item-foot">
          <span class="plugin-queue-item-meta">${escapeHtml(metaParts.join(' · ') || id)}</span>
          <button class="history-mini-btn" type="button" data-unfav-one="${escapeHtml(id)}" ${running || !st.logged_in ? 'disabled' : ''}>取消收藏</button>
          <button class="history-mini-btn danger" type="button" data-unfav-ignore="${escapeHtml(id)}" ${running ? 'disabled' : ''}>忽略</button>
        </div>
      </article>`;
    }).join('');
  }

  function renderState(st) {
    if (!st || !st.ok) return;
    pluginState = st;
    renderTopbarButton(st);

    $('plugin-enabled-toggle').checked = Boolean(st.enabled);
    $('plugin-enabled-label').textContent = st.enabled ? '开启' : '关闭';

    const dot = $('plugin-status-dot');
    dot.className = 'plugin-status-dot';
    if (st.last_error) dot.classList.add('error');
    else if (st.checking || st.preparsing || st.unfavoriting || st.login_in_progress) dot.classList.add('working');
    else if (st.monitor_phase === 'monitoring') dot.classList.add('monitoring');
    else if (st.enabled) dot.classList.add('warn');

    $('plugin-status-label').textContent = st.monitor_label || '未开启';
    const metaNode = $('plugin-status-meta');
    if (st.last_error) {
      metaNode.className = 'is-error';
      metaNode.textContent = st.last_error;
    } else if (st.status_message) {
      metaNode.className = '';
      metaNode.textContent = st.status_message;
    } else if (st.enabled) {
      const parts = [];
      if (st.last_check_at) parts.push(`上次检查：${formatHistoryTime(st.last_check_at)}`);
      if (st.next_check_at) parts.push(`下次检查：${formatHistoryTime(st.next_check_at)}`);
      metaNode.className = '';
      metaNode.textContent = parts.length
        ? parts.join(' · ')
        : `每隔 ${st.poll_interval_minutes || 10} 分钟在后台静默检查指定收藏夹。`;
    } else {
      metaNode.className = '';
      metaNode.textContent = '插件默认关闭；打开开关后将随主程序自动启停隐式监控。';
    }

    const loginDetected = Boolean(st.login_in_progress && st.login_detected);
    if (loginDetected && !loginDetectedNotified) {
      loginDetectedNotified = true;
      notify('已检测到抖音登录成功！建议先在登录窗口开启「保存登录信息」，完成后可手动关闭窗口（约 30 秒后自动关闭）。');
    } else if (!loginDetected) {
      loginDetectedNotified = false;
    }

    const accountChip = $('plugin-account-status');
    accountChip.className = `plugin-chip${(st.logged_in || loginDetected) ? ' ok' : ''}`;
    accountChip.textContent = st.login_in_progress
      ? (loginDetected ? '已登录 · 待关窗' : '登录中…')
      : (st.logged_in ? (st.account_name ? `已登录 · ${st.account_name}` : '已登录') : '未登录');

    $('plugin-login-btn').textContent = st.logged_in ? '重新登录' : '登录抖音';
    $('plugin-login-btn').disabled = Boolean(st.login_in_progress || busyOperation);
    const verifyBtn = $('plugin-verify-login-btn');
    if (verifyBtn) {
      verifyBtn.hidden = Boolean(st.login_in_progress);
      verifyBtn.disabled = Boolean(st.login_in_progress || busyOperation);
    }
    const cancelLoginBtn = $('plugin-cancel-login-btn');
    cancelLoginBtn.hidden = !st.login_in_progress;
    cancelLoginBtn.textContent = loginDetected ? '完成并关闭登录窗' : '关闭登录窗';
    $('plugin-logout-btn').hidden = !st.logged_in || Boolean(st.login_in_progress);

    renderFolders(st);

    const baselineDisplay = $('plugin-baseline-display');
    const baselineTitle = st.baseline_aweme_id ? (st.baseline_title || '已选视频') : '未设置（首次扫描将自动以最新一条为基点）';
    baselineDisplay.textContent = baselineTitle;
    baselineDisplay.title = st.baseline_aweme_id ? baselineTitle : '';

    const intervalInput = $('plugin-interval-input');
    if (document.activeElement !== intervalInput) {
      intervalInput.value = String(st.poll_interval_minutes || 10);
    }
    $('plugin-auto-preparse-toggle').checked = Boolean(st.auto_preparse);
    const autoUnfav = $('plugin-auto-unfavorite-toggle');
    if (autoUnfav) autoUnfav.checked = Boolean(st.auto_unfavorite);

    const canScan = Boolean(st.logged_in && !st.login_in_progress && !busyOperation);
    $('plugin-refresh-folders-btn').disabled = Boolean(st.login_in_progress || busyOperation);
    $('plugin-load-videos-btn').disabled = !canScan || !st.selected_folder_id;
    $('plugin-check-now-btn').disabled = !canScan || !st.selected_folder_id || Boolean(st.checking);
    $('plugin-check-now-btn').textContent = st.checking ? '扫描中…' : '立即扫描';

    renderBaselinePicker();
    renderQueue(st);
    renderUnfavoriteQueue(st);
    schedulePoll();
  }

  async function refreshState(options = {}) {
    const bridge = api();
    if (!bridge || !bridge.plugin_get_state) return;
    try {
      const st = await bridge.plugin_get_state();
      if (st && st.ok) renderState(st);
    } catch (error) {
      if (!options.silent) notify(error.message || '无法读取收藏监控插件状态。');
    }
  }

  function bindEvents() {
    const button = $('plugin-button');
    if (!button) return;

    const togglePopover = () => {
      if (isOpen()) closePopover();
      else openPopover();
    };
    button.addEventListener('click', togglePopover);
    $('plugin-close').addEventListener('click', closePopover);

    document.addEventListener('click', (event) => {
      if (isOpen() && !event.target.closest('#plugin-popover,#plugin-button')) {
        closePopover();
      }
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && isOpen()) {
        closePopover();
        button.focus();
      }
    });

    $('plugin-enabled-toggle').addEventListener('change', async (event) => {
      const enabled = Boolean(event.target.checked);
      try {
        const st = await api().plugin_set_enabled(enabled);
        renderState(st);
        notify(enabled ? '已开启抖音收藏监控插件（将随主程序自动启停）。' : '已关闭抖音收藏监控插件。');
      } catch (error) {
        event.target.checked = !enabled;
        notify(error.message || '切换插件开关失败。');
      }
    });

    $('plugin-login-btn').addEventListener('click', async () => {
      try {
        const res = await api().plugin_start_login();
        notify(res.message || '已打开独立登录窗口。');
        await refreshState({ silent: true });
      } catch (error) {
        notify(error.message || '打开抖音登录窗口失败。');
      }
    });

    $('plugin-cancel-login-btn').addEventListener('click', async () => {
      try {
        const res = await api().plugin_cancel_login();
        notify(res.message || '已关闭登录窗口。');
        await refreshState({ silent: true });
      } catch (error) {
        notify(error.message || '关闭登录窗口失败。');
      }
    });

    $('plugin-logout-btn').addEventListener('click', async () => {
      try {
        const st = await api().plugin_logout();
        loadedFolderVideos = [];
        baselinePickerOpen = false;
        renderState(st);
        notify('已退出抖音登录并清除插件会话。');
      } catch (error) {
        notify(error.message || '退出登录失败。');
      }
    });

    async function runRefreshFolders(triggerBtn, idleLabel) {
      busyOperation = true;
      if (triggerBtn) {
        triggerBtn.disabled = true;
        triggerBtn.textContent = '检测中…';
      }
      try {
        const res = await api().plugin_refresh_folders();
        if (res.state) renderState(res.state);
        notify(res.message || (res.ok ? '已检测到登录状态并刷新收藏夹列表。' : '未检测到有效登录状态。'));
      } catch (error) {
        notify(error.message || '检测登录状态或刷新收藏夹失败。');
      } finally {
        busyOperation = false;
        if (triggerBtn) triggerBtn.textContent = idleLabel;
        if (pluginState) renderState(pluginState);
      }
    }

    const verifyBtn = $('plugin-verify-login-btn');
    if (verifyBtn) {
      verifyBtn.addEventListener('click', () => runRefreshFolders(verifyBtn, '检测登录状态'));
    }

    $('plugin-refresh-folders-btn').addEventListener('click', () => (
      runRefreshFolders($('plugin-refresh-folders-btn'), '刷新收藏夹')
    ));

    $('plugin-folder-select').addEventListener('change', async (event) => {
      const folderId = String(event.target.value || '');
      if (!folderId) return;
      const option = event.target.selectedOptions[0];
      const folderName = option ? option.textContent.replace(/\s*\(\d+\)\s*$/, '').trim() : '';
      try {
        const res = await api().plugin_select_folder(folderId, folderName);
        loadedFolderVideos = [];
        baselinePickerOpen = false;
        if (res.state) renderState(res.state);
        notify(res.message || '已切换监控收藏夹。');
      } catch (error) {
        notify(error.message || '切换收藏夹失败。');
      }
    });

    $('plugin-load-videos-btn').addEventListener('click', async () => {
      if (baselinePickerOpen) {
        baselinePickerOpen = false;
        renderBaselinePicker();
        return;
      }
      const folderId = $('plugin-folder-select').value || (pluginState && pluginState.selected_folder_id) || '';
      if (!folderId) {
        notify('请先选择一个收藏夹。');
        return;
      }
      busyOperation = true;
      const btn = $('plugin-load-videos-btn');
      btn.disabled = true;
      btn.textContent = '读取中…';
      try {
        const res = await api().plugin_load_folder_videos(folderId, 200);
        if (!res.ok) {
          notify(res.message || '读取收藏夹视频失败。');
          if (res.state) renderState(res.state);
          else await refreshState({ silent: true });
          return;
        }
        loadedFolderVideos = Array.isArray(res.videos) ? res.videos : [];
        baselinePickerOpen = loadedFolderVideos.length > 0;
        renderBaselinePicker();
        notify(res.message || `已加载 ${loadedFolderVideos.length} 条视频。`);
      } catch (error) {
        notify(error.message || '读取收藏夹视频失败。');
      } finally {
        busyOperation = false;
        btn.textContent = baselinePickerOpen ? '收起列表' : '选基点视频';
        if (pluginState) renderState(pluginState);
      }
    });

    $('plugin-baseline-picker').addEventListener('click', async (event) => {
      const option = event.target.closest('[data-pick-baseline]');
      if (!option) return;
      const awemeId = option.dataset.pickBaseline;
      const title = option.dataset.pickTitle || '';
      const snapshotIds = loadedFolderVideos.map((v) => String(v.aweme_id || '')).filter(Boolean);
      try {
        const res = await api().plugin_set_baseline(awemeId, title, snapshotIds);
        if (res.ok) baselinePickerOpen = false;
        if (res.state) renderState(res.state);
        notify(res.message || '基点视频已设置。');
      } catch (error) {
        notify(error.message || '设置基点视频失败。');
      }
    });

    $('plugin-set-baseline-btn').addEventListener('click', async () => {
      const raw = ($('plugin-baseline-input').value || '').trim();
      if (!raw) {
        notify('请输入基点视频的分享链接或视频 ID。');
        return;
      }
      const snapshotIds = loadedFolderVideos.map((v) => String(v.aweme_id || '')).filter(Boolean);
      try {
        const res = await api().plugin_set_baseline(raw, '', snapshotIds);
        if (res.ok) {
          $('plugin-baseline-input').value = '';
          baselinePickerOpen = false;
        }
        if (res.state) renderState(res.state);
        notify(res.message || '基点视频已设置。');
      } catch (error) {
        notify(error.message || '设置基点视频失败。');
      }
    });

    $('plugin-interval-input').addEventListener('change', async (event) => {
      const value = Number(event.target.value) || 10;
      try {
        const st = await api().plugin_update_config(value, null, null);
        renderState(st);
        notify(`扫描间隔已设为每 ${st.poll_interval_minutes} 分钟。`);
      } catch (error) {
        notify(error.message || '保存扫描间隔失败。');
      }
    });

    $('plugin-auto-preparse-toggle').addEventListener('change', async (event) => {
      const autoPreparse = Boolean(event.target.checked);
      try {
        const st = await api().plugin_update_config(null, autoPreparse, null);
        renderState(st);
        notify(autoPreparse ? '已开启后台预解析。' : '已关闭后台预解析，相关按钮已隐藏。');
      } catch (error) {
        event.target.checked = !autoPreparse;
        notify(error.message || '更新预解析设置失败。');
      }
    });

    const autoUnfavToggle = $('plugin-auto-unfavorite-toggle');
    if (autoUnfavToggle) {
      autoUnfavToggle.addEventListener('change', async (event) => {
        const autoUnfavorite = Boolean(event.target.checked);
        try {
          const st = await api().plugin_update_config(null, null, autoUnfavorite);
          renderState(st);
          notify(autoUnfavorite ? '已开启：获取新收藏链接后将按风控节奏自动彻底取消收藏。' : '已关闭自动取消收藏（仍可在下方随时手动一键取消）。');
        } catch (error) {
          event.target.checked = !autoUnfavorite;
          notify(error.message || '更新取消收藏设置失败。');
        }
      });
    }

    $('plugin-check-now-btn').addEventListener('click', async () => {
      busyOperation = true;
      const btn = $('plugin-check-now-btn');
      btn.disabled = true;
      btn.textContent = '扫描中…';
      try {
        const res = await api().plugin_check_now();
        if (res.state) renderState(res.state);
        notify(res.message || '检查完成。');
      } catch (error) {
        notify(error.message || '立即检查失败。');
      } finally {
        busyOperation = false;
        if (pluginState) renderState(pluginState);
      }
    });

    $('plugin-open-dir-btn').addEventListener('click', async () => {
      try {
        const res = await api().plugin_open_storage_dir();
        if (!res.ok) notify(res.message || '无法打开插件目录。');
      } catch (error) {
        notify(error.message || '无法打开插件目录。');
      }
    });

    $('plugin-load-preparsed-btn').addEventListener('click', async () => {
      await loadPreparsedToWorkspace(null);
    });

    async function handOverAndUnfavorite(awemeIds) {
      const ids = (Array.isArray(awemeIds) ? awemeIds : []).map((id) => String(id || '').trim()).filter(Boolean);
      if (!ids.length) return;
      try {
        const qRes = await api().plugin_delete_queue_items(ids);
        if (qRes && qRes.state) renderState(qRes.state);
      } catch {}
      try {
        const uRes = await api().plugin_start_unfavorite(ids);
        if (uRes && uRes.state) renderState(uRes.state);
      } catch {}
    }

    $('plugin-parse-pending-btn').addEventListener('click', async () => {
      if (!pluginState) return;
      const pendingItems = (pluginState.queue || [])
        .filter((item) => item.status !== 'preparsed' && item.share_url);
      if (!pendingItems.length) {
        notify('没有待解析的原始分享链接。');
        return;
      }
      const maxBatch = Math.max(1, Number((workspace().maxBatchLinks && workspace().maxBatchLinks()) || 30));
      const batch = pendingItems.slice(0, maxBatch);
      const links = batch.map((item) => item.share_url);
      const ids = batch.map((item) => String(item.aweme_id || '')).filter(Boolean);
      const remaining = Math.max(0, pendingItems.length - batch.length);
      closePopover();
      const started = await workspace().parseLinksDirectly(links);
      if (started) {
        await handOverAndUnfavorite(ids);
        notify(
          remaining > 0
            ? `已移交前 ${links.length} 条链接开始解析，并同步在后台取消对应收藏；剩余 ${remaining} 条待解析。`
            : `已移交 ${links.length} 条链接开始解析，并同步在后台取消对应收藏。`,
        );
      }
    });

    $('plugin-preparse-pending-btn').addEventListener('click', async () => {
      try {
        const res = await api().plugin_preparse_items(null);
        notify(res.message || '已开始后台预解析。');
        await refreshState({ silent: true });
      } catch (error) {
        notify(error.message || '启动后台预解析失败。');
      }
    });

    $('plugin-clear-queue-btn').addEventListener('click', async () => {
      try {
        const res = await api().plugin_delete_queue_items(null);
        if (res.state) renderState(res.state);
        notify(res.message || '已清空队列。');
      } catch (error) {
        notify(error.message || '清空队列失败。');
      }
    });

    $('plugin-queue-list').addEventListener('click', async (event) => {
      const loadBtn = event.target.closest('[data-queue-load]');
      if (loadBtn) {
        await loadPreparsedToWorkspace([loadBtn.dataset.queueLoad]);
        return;
      }
      const parseBtn = event.target.closest('[data-queue-parse]');
      if (parseBtn && pluginState) {
        const target = (pluginState.queue || []).find((item) => item.aweme_id === parseBtn.dataset.queueParse);
        if (target && target.share_url) {
          closePopover();
          const started = await workspace().parseLinksDirectly([target.share_url]);
          if (started) {
            await handOverAndUnfavorite([target.aweme_id]);
            notify('已移交该条链接开始解析，并同步在后台取消收藏。');
          }
        }
        return;
      }
      const preparseBtn = event.target.closest('[data-queue-preparse]');
      if (preparseBtn) {
        try {
          const res = await api().plugin_preparse_items([preparseBtn.dataset.queuePreparse]);
          notify(res.message || '已开始后台预解析。');
          await refreshState({ silent: true });
        } catch (error) {
          notify(error.message || '预解析失败。');
        }
        return;
      }
      const copyBtn = event.target.closest('[data-queue-copy]');
      if (copyBtn) {
        const ok = await workspace().copyToClipboard(copyBtn.dataset.queueCopy);
        notify(ok ? '分享链接已复制。' : '复制失败。');
        return;
      }
      const deleteBtn = event.target.closest('[data-queue-delete]');
      if (deleteBtn) {
        try {
          const res = await api().plugin_delete_queue_items([deleteBtn.dataset.queueDelete]);
          if (res.state) renderState(res.state);
          notify(res.message || '已移除。');
        } catch (error) {
          notify(error.message || '移除失败。');
        }
      }
    });

    const unfavNowBtn = $('plugin-unfavorite-now-btn');
    if (unfavNowBtn) {
      unfavNowBtn.addEventListener('click', async () => {
        try {
          const res = await api().plugin_start_unfavorite(null);
          if (res.state) renderState(res.state);
          notify(res.message || '已开始后台彻底取消收藏。');
        } catch (error) {
          notify(error.message || '启动取消收藏失败。');
        }
      });
    }

    const stopUnfavBtn = $('plugin-stop-unfavorite-btn');
    if (stopUnfavBtn) {
      stopUnfavBtn.addEventListener('click', async () => {
        try {
          const res = await api().plugin_stop_unfavorite();
          if (res.state) renderState(res.state);
          notify(res.message || '已停止取消收藏。');
        } catch (error) {
          notify(error.message || '停止失败。');
        }
      });
    }

    const clearUnfavBtn = $('plugin-clear-unfavorite-btn');
    if (clearUnfavBtn) {
      clearUnfavBtn.addEventListener('click', async () => {
        try {
          const res = await api().plugin_delete_unfavorite_items(null);
          if (res.state) renderState(res.state);
          notify(res.message || '已忽略全部待取消收藏项。');
        } catch (error) {
          notify(error.message || '清空失败。');
        }
      });
    }

    const unfavList = $('plugin-unfavorite-list');
    if (unfavList) {
      unfavList.addEventListener('click', async (event) => {
        const oneBtn = event.target.closest('[data-unfav-one]');
        if (oneBtn) {
          try {
            const res = await api().plugin_start_unfavorite([oneBtn.dataset.unfavOne]);
            if (res.state) renderState(res.state);
            notify(res.message || '已开始取消该条收藏。');
          } catch (error) {
            notify(error.message || '取消收藏失败。');
          }
          return;
        }
        const ignoreBtn = event.target.closest('[data-unfav-ignore]');
        if (ignoreBtn) {
          try {
            const res = await api().plugin_delete_unfavorite_items([ignoreBtn.dataset.unfavIgnore]);
            if (res.state) renderState(res.state);
            notify(res.message || '已忽略。');
          } catch (error) {
            notify(error.message || '忽略失败。');
          }
        }
      });
    }
  }

  async function loadPreparsedToWorkspace(awemeIds) {
    try {
      const res = await api().plugin_consume_preparsed(awemeIds);
      if (res.state) renderState(res.state);
      if (!res.ok || !res.results || !res.results.length) {
        notify(res.message || '没有可载入的预解析结果。');
        return;
      }
      closePopover();
      workspace().loadPreparsedResults(res.results);
      notify(res.message || `已载入 ${res.results.length} 条预解析结果，请勾选要保存的资源。`);
    } catch (error) {
      notify(error.message || '载入预解析结果失败。');
    }
  }

  bindEvents();

  window.PickerPlugin = {
    init(initialPluginState) {
      if (initialPluginState) renderState(initialPluginState);
      else refreshState({ silent: true });
    },
    refreshState,
    open: openPopover,
    close: closePopover,
  };
})();
