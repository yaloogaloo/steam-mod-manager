const cloudView = {
  selected: new Set(), expandedMods: new Set(), expandedTasks: new Set(), expandedHistoryItems: new Set(),
  tab: 'overview', appId: '', modPage: 0, v2Batch: '', v2Filter: '', v2Page: 0,
  historyStatus: '', historyType: '',
  state: null, signature: '', loaded: false, loading: false, reqId: 0,
  libraryRevision: 0, importing: false, connecting: false, connectRequest: '',
  clientRevision: 0, pollTimer: null, restorePendingUntil: 0
};
const cloudLabels = {
  disconnected: '未连接', connecting: '检查连接…', authorizing: '等待浏览器授权…',
  connected: '已连接', expired: '授权异常', readonly: '只读模式',
  backed_up: '已备份', backed_up_update_failed: '已备份 · 更新失败', pending: '待备份', failed: '失败'
};
const v2NonFinalStates = new Set(['QUEUED', 'RUNNING', 'PAUSING', 'PAUSED', 'BLOCKED']);
const v2ActiveBadgeLabels = {
  RUNNING: '备份中', PAUSING: '正在暂停', PAUSED: '已暂停', QUEUED: '排队中', BLOCKED: '已阻塞'
};
const v2BatchLabels = {
  QUEUED: '排队中', RUNNING: '备份中', PAUSING: '正在暂停', PAUSED: '已暂停',
  BLOCKED: '已阻塞', COMPLETED: '已完成', PARTIAL: '部分完成', FAILED: '失败', CANCELLED: '已取消'
};
const v2BatchTypeLabels = {
  full: '完整备份', incremental: '增量备份', selected: '选中备份', retry: '失败重试'
};

function v2BatchStateLabel(batch, forBadge = false) {
  if (!batch) return '';
  if (batch.state === 'PAUSING' && batch.stop_action === 'CANCEL') return '正在取消';
  if (forBadge) return v2ActiveBadgeLabels[batch.state] || v2BatchLabels[batch.state] || batch.state;
  return v2BatchLabels[batch.state] || batch.state;
}
const v2StageOrder = [
  ['WAITING', '等待'], ['SCANNING', '扫描'], ['ARCHIVING', '归档'], ['HASHING', '哈希'],
  ['UPLOADING', '上传'], ['VERIFYING', '校验'], ['COMMITTING', '提交'], ['COMPLETED', '完成']
];
const v2PipelineStageLabels = {
  SCANNING: '扫描', ARCHIVING: '归档', PACKAGING: '归档',
  HASHING: '哈希', UPLOADING: '上传', VERIFYING: '校验', REMOTE_VERIFYING: '校验',
  COMMITTING: '提交'
};
const v2StageLabels = {
  WAITING: '等待', PENDING: '等待', SCANNING: '扫描', ARCHIVING: '归档', PACKAGING: '归档',
  HASHING: '哈希', VERIFYING: '校验', UPLOADING: '上传', REMOTE_VERIFYING: '校验',
  COMMITTING: '提交', COMPLETED: '已完成', SKIPPED: '已复用', FAILED: '失败',
  PAUSED: '已暂停', CANCELLED: '已取消'
};

function resolveActiveBatch(v2) {
  if (v2?.active_batch && v2NonFinalStates.has(v2.active_batch.state)) return v2.active_batch;
  if (Array.isArray(v2?.active_batches)) {
    const first = v2.active_batches.find(b => v2NonFinalStates.has(b.state));
    if (first) return first;
  }
  return null;
}

function normalizePipelineStage(stage) {
  if (!stage) return 'WAITING';
  if (stage === 'PENDING') return 'WAITING';
  if (stage === 'PACKAGING') return 'ARCHIVING';
  if (stage === 'REMOTE_VERIFYING') return 'VERIFYING';
  return stage;
}

function showCloudError(msg) {
  const banner = $('cloud-error-banner');
  const el = $('cloud-message');
  if (el) el.textContent = msg || '';
  if (banner) banner.hidden = !msg;
}

async function cloudCommand(action, args = {}) {
  try {
    await rpc('cloud-command', {action, ...args}, true);
    showCloudError('');
    cloudView.signature = '';
    await refreshCloud(true);
    return true;
  } catch (error) {
    showCloudError(error.message);
    return false;
  }
}

async function importCloudClient() {
  if (cloudView.importing || cloudView.connecting) return;
  cloudView.importing = true;
  const banner = $('cloud-client-status');
  const started = performance.now();
  let requestId;
  let outcome = 'failed';
  let code = '-';
  function tracePhase(phase, status, code = '-') {
    try {
      window.chrome?.webview?.postMessage(JSON.stringify({
        v: 1, type: 'diag', kind: 'oauth-import', requestId, phase, status, code,
        ts: new Date().toISOString(), elapsedMs: Math.round(performance.now() - started)
      }));
    } catch { /* tracing must not affect the request */ }
  }
  function showPhase(phase) {
    const messages = {
      selecting: '等待选择 OAuth 客户端 JSON…',
      validating: '正在校验 OAuth 客户端 JSON…',
      saving: '正在安全保存 OAuth 客户端配置…'
    };
    if (!Object.hasOwn(messages, phase)) return;
    banner.dataset.phase = phase;
    banner.textContent = messages[phase];
    tracePhase(phase, 'start');
  }
  banner.dataset.state = 'pending';
  if ($('cloud-worker-status')) $('cloud-worker-status').textContent = '';
  renderCloudConnection(cloudView.state || {});
  try {
    const result = await rpc('cloud-command', {action: 'client'}, true, {
      trace: 'oauth', timeout: 130000, processingTimeout: 25000,
      onStart: id => { requestId = id; showPhase('selecting'); },
      onProgress: showPhase
    });
    if (result.status === 'cancelled') {
      outcome = 'cancelled';
      banner.dataset.state = '';
      banner.textContent = '';
      return;
    }
    if (!result.client || !['imported', 'unchanged'].includes(result.status)) {
      throw new Error('未收到 OAuth 客户端保存结果，请重试。');
    }
    cloudView.clientRevision++;
    cloudView.state = {...cloudView.state, client: true, connection: result.connection, user: result.user};
    cloudView.signature = '';
    outcome = result.status;
    banner.dataset.state = 'success';
    banner.textContent = result.status === 'unchanged' ? '此 OAuth 客户端已配置。' : 'OAuth 客户端已导入。';
  } catch (error) {
    code = error.code || 'import_failed';
    banner.dataset.state = 'error';
    banner.textContent = error.message;
  } finally {
    banner.dataset.phase = outcome;
    tracePhase('frontend-terminal', outcome, code);
    cloudView.importing = false;
    renderCloudConnection(cloudView.state || {});
    await refreshCloud(true);
  }
}

const connectPhases = {
  'connect-request-started': '正在读取 OAuth 配置…',
  'oauth-listener-started': '本机授权监听已启动…',
  'oauth-browser-opened': '请在默认浏览器完成 Google 授权…',
  'oauth-callback-received': '已收到 Google 授权回调…',
  'oauth-state-validated': '回调已校验，正在向 Google 请求访问凭证…',
  'oauth-token-exchanged': '已取得访问凭证，正在安全保存…',
  'oauth-token-saved': '凭证已保存，正在核验 Drive 账号…',
  'drive-identity-verified': 'Drive 账号已核验，正在检查 SMM 云端目录…',
  'drive-api-verified': 'Drive 目录查询已完成…'
};

async function connectCloud() {
  if (cloudView.importing || cloudView.connecting) return;
  cloudView.connecting = true;
  const banner = $('cloud-client-status');
  const started = performance.now();
  let outcome = 'failed', code = '-';
  function traceConnection(phase, status, code = '-') {
    try {
      window.chrome?.webview?.postMessage(JSON.stringify({
        v: 1, type: 'diag', kind: 'oauth-connect', requestId: cloudView.connectRequest, phase, status,
        code, ts: new Date().toISOString(), elapsedMs: Math.round(performance.now() - started)
      }));
    } catch { /* diagnostic only */ }
  }
  banner.dataset.state = 'pending';
  banner.textContent = '正在启动 Google Drive 连接…';
  if ($('cloud-worker-status')) $('cloud-worker-status').textContent = '';
  try {
    const action = cloudView.state?.connection === 'expired' ? 'authorize' : 'connect';
    const result = await rpc('cloud-command', {action}, true, {
      trace: 'oauth',
      onStart: id => {
        cloudView.connectRequest = id;
        renderCloudConnection(cloudView.state || {});
        traceConnection('connect-request-created', 'start');
      },
      onProgress: phase => {
        if (Object.hasOwn(connectPhases, phase)) {
          banner.textContent = connectPhases[phase];
          traceConnection(phase, 'ok');
        }
      }
    });
    if (result.status === 'cancelled') {
      outcome = 'cancelled';
      banner.dataset.state = '';
      banner.textContent = '已取消 Google Drive 连接。';
      return;
    }
    if (result.status !== 'connected' || result.connection !== 'connected') {
      throw new Error('未收到 Google Drive 连接结果，请重试。');
    }
    outcome = 'connected';
    cloudView.clientRevision++;
    cloudView.state = {...cloudView.state, connection: 'connected', user: result.user};
    cloudView.signature = '';
    banner.dataset.state = 'success';
    banner.textContent = 'Google Drive 已连接。';
  } catch (error) {
    code = error.code || 'connect_failed';
    banner.dataset.state = 'error';
    banner.textContent = error.message;
  } finally {
    traceConnection('connect-terminal', outcome, code);
    cloudView.connecting = false;
    cloudView.connectRequest = '';
    renderCloudConnection(cloudView.state || {});
    await refreshCloud(true);
  }
}

function cloudResolveAppId() {
  if (cloudView.appId && cloudView.appId !== '__other__' && /^-?\d+$/.test(String(cloudView.appId))) {
    return String(cloudView.appId);
  }
  const globalVal = $('game')?.value || '';
  if (globalVal && globalVal !== '__other__' && /^-?\d+$/.test(globalVal)) return globalVal;
  return '';
}

function stopCloudPoll() {
  if (cloudView.pollTimer) {
    clearTimeout(cloudView.pollTimer);
    cloudView.pollTimer = null;
  }
}

function scheduleCloudPoll(state) {
  stopCloudPoll();
  if (S.space !== 'cloud') return;
  const v2 = state?.v2 || {};
  const hasActiveBatch = Boolean(
    (v2.active_batch && ['QUEUED', 'RUNNING', 'PAUSING'].includes(v2.active_batch.state)) ||
    (v2.active_global_batch && ['QUEUED', 'RUNNING', 'PAUSING'].includes(v2.active_global_batch.state)) ||
    (v2.batches || []).some(b => ['QUEUED', 'RUNNING', 'PAUSING'].includes(b.state))
  );
  const authBusy = cloudView.connecting || ['connecting', 'authorizing'].includes(state?.connection);
  const restoreBusy = cloudView.restorePendingUntil > Date.now();
  if (hasActiveBatch || authBusy || restoreBusy) {
    cloudView.pollTimer = setTimeout(() => {
      cloudView.pollTimer = null;
      refreshCloud(false);
    }, 1200);
  }
}

function renderCloudLoading() {
  $('v2-game-title').textContent = '正在加载游戏备份数据…';
  $('v2-global-total').textContent = '正在读取库内统计…';
  $('v2-mods-body').innerHTML = '<tr><td colspan="8" class="quiet">正在加载当前游戏 Mod 清单…</td></tr>';
  $('v2-mod-page-info').textContent = '加载中…';
}

async function openCloud() {
  showSpace('cloud');
  switchCloudTab(cloudView.tab || 'overview');
  const globalVal = $('game')?.value || '';
  if (globalVal && globalVal !== '__other__' && /^-?\d+$/.test(globalVal)) {
    if (cloudView.appId !== globalVal) {
      cloudView.appId = globalVal;
      cloudView.selected.clear();
      cloudView.modPage = 0;
      cloudView.v2Batch = '';
      cloudView.v2Page = 0;
    }
  }
  cloudView.signature = '';
  await refreshCloud(true);
}

async function refreshCloud(force = false) {
  if (!bridge || S.space !== 'cloud') {
    stopCloudPoll();
    return;
  }
  const reqId = ++cloudView.reqId;
  const clientRevision = cloudView.clientRevision;
  if (!cloudView.loaded) {
    cloudView.loading = true;
    renderCloudLoading();
  }
  try {
    const state = await rpc('cloud-state', {
      app_id: cloudResolveAppId(),
      mod_search: $('v2-mod-search')?.value || '',
      mod_status: $('v2-mod-status')?.value || '',
      mod_source: $('v2-mod-source')?.value || '',
      mod_page: cloudView.modPage,
      v2_batch_id: cloudView.v2Batch,
      v2_task_filter: cloudView.v2Filter,
      v2_task_page: cloudView.v2Page
    }, false, {timeout: 12000});
    if (reqId !== cloudView.reqId || S.space !== 'cloud' || clientRevision !== cloudView.clientRevision) return;
    cloudView.loaded = true;
    cloudView.loading = false;
    cloudView.state = state;
    const signature = JSON.stringify(state);
    if (force || signature !== cloudView.signature) {
      cloudView.signature = signature;
      renderCloud(state);
    }
    scheduleCloudPoll(state);
  } catch (error) {
    if (reqId !== cloudView.reqId) return;
    cloudView.loading = false;
    showCloudError(error.message || '读取云端备份状态失败。');
    stopCloudPoll();
  }
}

async function refreshCloudLibrary() {
  if (!bridge || S.readOnly) return;
  try {
    const {library_revision: revision} = await rpc('cloud-state', {revision_only: true});
    if (revision > cloudView.libraryRevision && S.space === 'library') {
      cloudView.libraryRevision = revision;
      await load();
    }
  } catch (error) {
    showCloudError(error.message);
  }
}

function cloudBadge(state, labelMap = cloudLabels) {
  const text = labelMap[state] || v2StageLabels[state] || v2BatchLabels[state] || state || '—';
  return `<span class="badge cloud-badge" data-cloud-state="${escape(state || '')}">${escape(text)}</span>`;
}

function cloudEllipsis(value) {
  const text = value == null ? '' : String(value);
  return `<span class="cloud-ellipsis" title="${escape(text)}">${escape(text)}</span>`;
}

function formatCloudTime(ts) {
  if (ts === null || ts === undefined || ts === '') return '—';
  const d = typeof ts === 'number' ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function formatCloudDuration(sec) {
  if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return '—';
  const total = Math.max(0, Math.round(Number(sec)));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, '0')}m`;
  if (m > 0) return `${m}m ${String(s).padStart(2, '0')}s`;
  return `${s}s`;
}

function formatCloudSpeed(bps) {
  return bps > 0 ? `${size(Math.round(bps))}/s` : '—';
}

function switchCloudTab(name) {
  cloudView.tab = name;
  const space = $('cloud-space');
  if (space) space.dataset.activeTab = name;
  for (const tab of ['overview', 'tasks', 'failed', 'history']) {
    const active = tab === name;
    const btn = $('cloud-tab-' + tab);
    const view = $('cloud-view-' + tab);
    const ctrl = $('cloud-ctrl-' + tab);
    if (btn) {
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-selected', String(active));
    }
    if (view) view.hidden = !active;
    if (ctrl) ctrl.hidden = !active;
  }
}

function renderCloudConnection(state) {
  const conn = state.connection || 'disconnected';
  const connected = conn === 'connected';
  const readOnly = conn === 'readonly';
  const busy = ['authorizing', 'connecting'].includes(conn) || cloudView.connecting;
  const accountLabel = conn === 'disconnected' && state.client
    ? '待授权' : (cloudLabels[conn] || '未连接');
  const pill = $('cloud-account');
  if (pill) pill.dataset.connState = busy ? 'connecting' : conn;
  const accText = $('cloud-account-text');
  if (accText) accText.textContent = accountLabel;
  const emailEl = $('cloud-account-email');
  if (emailEl) {
    emailEl.textContent = state.user || (conn === 'disconnected' && state.client ? 'OAuth 客户端已导入，点击「连接」授权' : '尚未连接账号');
  }

  $('cloud-connect').textContent = conn === 'expired' ? '重新授权' : '连接';
  $('cloud-connect').hidden = readOnly || connected || !state.client || busy;
  $('cloud-connect').disabled = cloudView.importing || cloudView.connecting;
  $('cloud-import').disabled = busy || cloudView.importing;
  $('cloud-import').setAttribute('aria-busy', String(cloudView.importing));
  $('cloud-link-actions').hidden = readOnly;
  $('cloud-space').dataset.theme = state.settings?.light_theme ? 'light' : 'dark';
  $('cloud-theme').value = $('cloud-space').dataset.theme;
  $('cloud-cancel-connect').hidden = cloudView.importing || !busy;
  $('cloud-open-drive').hidden = !connected;
  $('cloud-disconnect').disabled = cloudView.importing || cloudView.connecting || (!connected && conn !== 'expired');
  $('cloud-refresh').disabled = !connected;

  const storage = state.v2?.storage || {};
  const limit = Number(storage.account_limit_bytes || state.quota?.limit || 0);
  const used = Number(storage.account_used_bytes || state.quota?.usage || 0);
  $('cloud-usage').textContent = limit > 0
    ? `${size(used)} / ${size(limit)}`
    : connected && used >= 0 ? size(used) : '—';
  $('v2-storage-smm').textContent = storage.smm_total_bytes != null ? size(storage.smm_total_bytes) : '—';
  const bar = $('v2-storage-bar');
  if (bar) {
    const pct = limit > 0 ? Math.min(100, (used / limit) * 100) : 0;
    bar.style.width = `${used > 0 && pct < 1.5 ? 1.5 : pct.toFixed(2)}%`;
  }
  const capStrip = $('cloud-capacity-strip');
  if (capStrip) {
    const avail = limit > 0 ? size(Math.max(0, limit - used)) : '—';
    const gameBytes = storage.game_cloud_bytes != null ? size(storage.game_cloud_bytes) : '—';
    capStrip.title = `可用空间: ${avail} · 当前游戏云端占用: ${gameBytes}`;
  }
}

function renderCloud(state) {
  renderCloudConnection(state);
  const connected = state.connection === 'connected';
  const v2 = state.v2 || {};
  $('cloud-disconnected-banner').hidden = connected || state.connection === 'readonly';
  showCloudError(v2.error || '');
  if ($('cloud-worker-status')) {
    $('cloud-worker-status').textContent = cloudView.importing || cloudView.connecting || state.activity === 'client'
      ? '' : (state.message || '');
  }
  $('cloud-open-recovery').hidden = !state.restore_output;
  $('cloud-restore-output').textContent = state.restore_output ? `最近恢复位置：${state.restore_output}` : '';

  renderCloudHeaderAndKpis(state, v2, connected);
  renderCloudMods(v2, connected);
  renderCloudTasks(v2, connected);
  renderCloudFailed(v2, connected);
  renderCloudHistory(v2, connected);
}

function renderCloudHeaderAndKpis(state, v2, connected) {
  const game = v2.game || null;
  if (game) {
    cloudView.appId = String(game.app_id);
    $('v2-game-title').textContent = game.name || `App ${game.app_id}`;
    $('v2-game-appid').textContent = game.app_id > 0 ? `AppID ${game.app_id}` : '自定义游戏';
    $('v2-game-appid').hidden = false;
  } else {
    $('v2-game-title').textContent = '当前库内暂无游戏';
    $('v2-game-appid').hidden = true;
  }

  const localTotal = game ? Number(game.local_total || 0) : 0;
  const backedUp = game ? Number(game.backed_up_count || 0) : 0;
  const pending = game ? Number(game.pending_count || 0) : 0;
  const failedCount = game ? Number(game.failed_count || 0) : 0;
  const coveragePct = game ? (game.coverage_pct ?? 0) : 0;

  const globalTotal = Number(v2.global_mod_total ?? 0).toLocaleString();
  const totalEl = $('v2-global-total');
  totalEl.textContent = game ? `当前游戏 ${localTotal.toLocaleString()} 个 Mod` : `库内 ${globalTotal} 个 Mod`;
  totalEl.title = `库内共 ${globalTotal} 个 Mod`;

  $('v2-kpi-local').textContent = String(localTotal);
  $('v2-kpi-backed-up').textContent = String(backedUp);
  $('v2-kpi-pending').textContent = String(pending);
  $('v2-kpi-failed').textContent = String(failedCount);

  const pctNum = Math.max(0, Math.min(100, Number(coveragePct) || 0));
  const circumference = 2 * Math.PI * 18;
  const ring = $('v2-kpi-coverage-ring');
  if (ring) {
    ring.setAttribute('stroke-dasharray', circumference.toFixed(2));
    ring.setAttribute('stroke-dashoffset', (circumference * (1 - pctNum / 100)).toFixed(2));
  }
  const ringText = $('v2-kpi-coverage-ring-text');
  if (ringText) ringText.textContent = `${pctNum}%`;
  $('v2-kpi-last-backup').textContent = game?.last_backup_at ? `最近备份: ${formatCloudTime(game.last_backup_at)}` : '尚未备份';

  const activeBatch = resolveActiveBatch(v2);
  const gameBusy = Boolean(activeBatch);
  const canWrite = connected && Boolean(game) && (localTotal > 0);
  const fullBtn = $('v2-btn-full');
  const fullLabel = $('v2-btn-full-label');
  if (fullLabel) fullLabel.textContent = '迁移当前游戏资产';
  fullBtn.disabled = !canWrite || gameBusy;
  $('v2-btn-incremental').disabled = !canWrite || gameBusy || !(game && pending > 0);

  const tasksTabBadge = $('v2-tasks-tab-badge');
  if (activeBatch) {
    const label = v2BatchStateLabel(activeBatch, true);
    tasksTabBadge.textContent = label;
    tasksTabBadge.dataset.batchState = activeBatch.state;
    tasksTabBadge.hidden = false;
  } else {
    tasksTabBadge.hidden = true;
    tasksTabBadge.removeAttribute('data-batch-state');
  }
  const failedTabBadge = $('v2-failed-tab-badge');
  failedTabBadge.textContent = String(failedCount);
  failedTabBadge.hidden = failedCount <= 0;
}

function renderCloudMods(v2, connected) {
  cloudView.modPage = v2.game_mods_page || 0;
  const mods = v2.game_mods || [];
  const total = v2.game_mods_total || 0;
  const pages = v2.game_mods_pages || 1;
  const activeBatch = resolveActiveBatch(v2);
  const gameBusy = Boolean(activeBatch && ['QUEUED', 'RUNNING', 'PAUSING', 'PAUSED', 'BLOCKED'].includes(activeBatch.state));
  const backupDisabled = !connected || gameBusy;
  const backupTitle = gameBusy ? '当前游戏存在未完成的备份批次，请先处理当前批次' : '';
  const rows = mods.map(m => {
    const mid = String(m.mod_id);
    const expanded = cloudView.expandedMods.has(mid);
    const checked = cloudView.selected.has(mid);
    return `<tr>
      <td><input type="checkbox" aria-label="选中 ${escape(m.name)}" data-v2-mod-select="${mid}" ${checked ? 'checked' : ''} ${connected ? '' : 'disabled'}></td>
      <td><button type="button" class="cloud-name-btn" data-v2-mod-expand="${mid}" aria-expanded="${expanded}">${cloudEllipsis(m.name)}</button></td>
      <td>${escape(m.source_type || 'other')}</td>
      <td>${m.local_size_bytes > 0 ? size(m.local_size_bytes) : '—'}</td>
      <td>${m.archive_bytes > 0 ? size(m.archive_bytes) : '—'}</td>
      <td>${cloudBadge(m.cloud_state)}</td>
      <td>${formatCloudTime(m.last_backup_at)}</td>
      <td><div class="cloud-actions">
        <button type="button" class="cloud-row-btn" data-v2-mod-backup="${mid}" ${backupDisabled ? 'disabled' : ''} ${backupTitle ? `title="${escape(backupTitle)}"` : ''}>备份</button>
        <button type="button" class="cloud-row-more" data-v2-mod-expand="${mid}" aria-expanded="${expanded}" aria-label="展开 Mod 详情" title="详情">···</button>
      </div></td>
    </tr>${expanded ? `<tr class="cloud-detail"><td colspan="8"><div class="cloud-detail-grid">
      <div class="cloud-detail-item"><span>Mod UUID</span><code>${escape(m.mod_uuid || '—')}</code></div>
      <div class="cloud-detail-item"><span>文件数 / 归档大小</span><code>${m.source_files_count || 0} 个文件 · ${m.archive_bytes > 0 ? size(m.archive_bytes) : '未归档'}</code></div>
      <div class="cloud-detail-item"><span>归档 SHA-256</span><code>${escape(m.archive_sha256 || '—')}</code></div>
      <div class="cloud-detail-item"><span>最近备份</span><code>${formatCloudTime(m.last_backup_at)}</code></div>
      ${m.current_published ? `<div class="cloud-detail-item"><span>云端当前资产</span><div><button type="button" class="cloud-row-btn" data-restore-current="${escape(m.mod_uuid)}" ${connected ? '' : 'disabled'}>恢复当前资产</button></div></div>` :
        m.version_ref && v2.game?.game_key ? `<div class="cloud-detail-item"><span>云端已提交版本</span><div><button type="button" class="cloud-row-btn" data-v2-restore="${escape(m.mod_uuid)}" data-v2-version="${escape(m.version_ref)}" data-v2-game="${escape(v2.game.game_key)}" ${connected ? '' : 'disabled'}>恢复此版本</button></div></div>` : ''}
      ${m.error_code || m.error_reason ? `<div class="cloud-detail-item"><span>最近错误</span><code class="cloud-task-error">${escape([m.error_code, m.error_reason].filter(Boolean).join(': '))}</code></div>` : ''}
    </div></td></tr>` : ''}`;
  });
  $('v2-mods-body').innerHTML = rows.join('') || '<tr><td colspan="8" class="quiet">当前游戏暂无匹配的 Mod</td></tr>';
  const selectAll = $('v2-mod-select-all');
  if (selectAll) {
    selectAll.disabled = !connected || mods.length === 0;
    selectAll.checked = mods.length > 0 && mods.every(m => cloudView.selected.has(String(m.mod_id)));
  }
  $('v2-mod-page-info').textContent = `共 ${total} 个 Mod · 第 ${cloudView.modPage + 1} / ${pages} 页 · 已选 ${cloudView.selected.size} 个`;
  $('v2-mod-prev').disabled = cloudView.modPage <= 0;
  $('v2-mod-next').disabled = (cloudView.modPage + 1) >= pages;
  const selBtn = $('v2-backup-selected');
  const selCount = cloudView.selected.size;
  selBtn.hidden = selCount === 0;
  selBtn.disabled = backupDisabled || selCount === 0;
  selBtn.textContent = selCount > 0 ? `备份已选 (${selCount})` : '备份已选';
  selBtn.title = backupTitle;
}

function renderPipelineStrip(cur, sel) {
  const strip = $('v2-pipeline-strip');
  if (!sel) {
    strip.hidden = true;
    strip.innerHTML = '';
    return;
  }
  if (!cur) {
    const st = sel.state || '';
    const terminalText = st === 'COMPLETED' ? '当前批次已完成'
      : st === 'PARTIAL' ? '当前批次已结束（部分失败）'
      : st === 'FAILED' ? '当前批次已结束（失败）'
      : st === 'CANCELLED' ? '当前批次已取消'
      : '当前批次已结束';
    strip.hidden = false;
    strip.innerHTML = `<span class="cloud-pipeline-terminal">${escape(terminalText)}</span>`;
    return;
  }
  const taskState = cur.task_state || '';
  const rawStage = cur.display_stage || cur.current_phase || 'WAITING';
  const normStage = normalizePipelineStage(rawStage);
  const curIdx = v2StageOrder.findIndex(([key]) => key === normStage);
  const stageLabel = v2PipelineStageLabels[rawStage] || v2StageLabels[normStage] || normStage;
  const pills = v2StageOrder.map(([key, label], idx) => {
    let cls = 'cloud-stage-pill';
    if (curIdx >= 0 && idx < curIdx) cls += ' is-done';
    else if (idx === curIdx) {
      if (taskState === 'FAILED') cls += ' is-failed';
      else if (taskState === 'PAUSED') cls += ' is-paused';
      else cls += ' is-active';
    }
    return `<span class="${cls}">${label}</span>`;
  }).join('<span class="cloud-stage-arrow" aria-hidden="true">→</span>');
  const modName = escape(cur.mod_name || cur.mod_uuid || '—');
  let stateTag = '';
  if (taskState === 'PAUSED') {
    stateTag = `<span class="cloud-pipeline-state is-paused">· 已暂停（${escape(stageLabel)}）</span>`;
  } else if (taskState === 'FAILED') {
    stateTag = `<span class="cloud-pipeline-state is-failed">· 失败（${escape(stageLabel)}）</span>`;
  } else {
    stateTag = `<span class="cloud-pipeline-state is-running">· ${escape(stageLabel)}</span>`;
  }
  strip.hidden = false;
  strip.innerHTML = `<span class="cloud-pipeline-label">当前 Mod：<b>${modName}</b> ${stateTag}</span><span class="cloud-stage-pills">${pills}</span>`;
}

function renderV2TaskStatusCell(t) {
  const st = t.task_state || 'PENDING';
  const rawStage = t.display_stage || t.current_phase || '';
  let badgeState = st;
  let badgeText = '等待中';
  let showStage = false;
  if (st === 'PENDING' || st === 'WAITING') {
    badgeState = 'PENDING';
    badgeText = '等待中';
  } else if (st === 'COMPLETED' || st === 'SKIPPED') {
    badgeState = st;
    badgeText = '成功';
  } else if (st === 'PAUSED') {
    badgeState = 'PAUSED';
    badgeText = '已暂停';
    showStage = true;
  } else if (st === 'FAILED') {
    badgeState = 'FAILED';
    badgeText = '失败';
    showStage = true;
  } else if (st === 'CANCELLED') {
    badgeState = 'CANCELLED';
    badgeText = '已取消';
  } else {
    badgeState = 'RUNNING';
    badgeText = '执行中';
    showStage = true;
  }
  const stageLabel = showStage ? (v2PipelineStageLabels[rawStage] || v2PipelineStageLabels[st] || '') : '';
  const stageHtml = stageLabel ? `<span class="cloud-stage-sub">${escape(stageLabel)}</span>` : '';
  return `<div class="cloud-status-cell"><span class="badge cloud-badge" data-cloud-state="${escape(badgeState)}">${escape(badgeText)}</span>${stageHtml}</div>`;
}

function renderCloudTasks(v2, connected) {
  const game = v2.game || null;
  const globalActive = v2.active_global_batch || null;
  const slotBanner = $('v2-global-slot-banner');
  if (globalActive && game && Number(globalActive.local_game_id) !== Number(game.app_id)) {
    slotBanner.textContent = `另一游戏（${globalActive.game_name || 'App ' + globalActive.local_game_id}）正在执行备份，本游戏批次排队等待中。`;
    slotBanner.hidden = false;
  } else {
    slotBanner.hidden = true;
  }

  const activeBatches = Array.isArray(v2.active_batches)
    ? v2.active_batches.filter(b => v2NonFinalStates.has(b.state))
    : (v2.batches || []).filter(b => v2NonFinalStates.has(b.state));
  const sel = resolveActiveBatch(v2);
  cloudView.v2Batch = sel ? sel.batch_id : '';
  const batchSel = $('v2-batch-select');
  const badge = $('v2-batch-state');
  const sum = $('v2-batch-summary');

  if (activeBatches.length > 0 && sel) {
    batchSel.hidden = false;
    batchSel.innerHTML = activeBatches.map(b =>
      `<option value="${escape(b.batch_id)}">${escape(b.game_name || '')} · ${escape(v2BatchStateLabel(b))} (${b.completed ?? 0}/${b.total ?? 0})</option>`
    ).join('');
    batchSel.value = cloudView.v2Batch;
    badge.hidden = false;
    badge.dataset.cloudState = sel.state;
    badge.textContent = v2BatchStateLabel(sel);
    const total = Number(sel.total || 0);
    const done = Number(sel.completed || 0);
    const running = Number(sel.running || 0);
    const waiting = Number(sel.waiting || 0);
    const failed = Number(sel.failed || 0);
    const cancelled = Number(sel.cancelled || 0);
    const sealed = Number(sel.sealed_count ?? sel.archived_count ?? 0);
    const uploadedBytes = Number(sel.uploaded_bytes || 0);
    const totalBytes = Number(sel.total_bytes || 0);
    const etaPart = sel.eta_seconds != null ? `<span>预计剩余 <b>${formatCloudDuration(sel.eta_seconds)}</b></span>` : '';
    const cancelledPart = cancelled > 0 ? ` · 已取消 <b>${cancelled}</b>` : '';
    const shutdownHint = (sel.state === 'PAUSED' && sel.error_code === 'APP_SHUTDOWN')
      ? '<span class="cloud-shutdown-hint">应用关闭已自动暂停，可点击继续恢复</span>'
      : '';
    sum.innerHTML = `
      <progress max="${total || 1}" value="${done}"></progress>
      <span>总计 <b>${total}</b> · 已完成（已提交） <b>${done}</b> · 进行中 <b>${running}</b> · 等待 <b>${waiting}</b> · 失败 <b>${failed}</b>${cancelledPart} · 已打包归档 <b>${sealed}</b></span>
      <span>已上传 <b>${size(uploadedBytes)}</b> / ${size(totalBytes)}</span>
      <span>速度 <b>${formatCloudSpeed(v2.speed_bps || 0)}</b></span>
      <span>已耗时 <b>${formatCloudDuration(sel.elapsed_seconds)}</b></span>
      ${etaPart}
      ${shutdownHint}`;
    const st = sel.state || '';
    const isRunning = ['QUEUED', 'RUNNING', 'PAUSING'].includes(st);
    const isPaused = ['PAUSED', 'BLOCKED'].includes(st);
    $('v2-pause').hidden = !isRunning;
    $('v2-pause').disabled = st !== 'RUNNING';
    $('v2-resume').hidden = !isPaused;
    $('v2-resume').disabled = !connected;
    $('v2-cancel').hidden = !(isRunning || isPaused);
    $('v2-cancel').disabled = false;
    $('v2-retry-failed').hidden = true;
    $('v2-retry-failed').disabled = true;
  } else {
    batchSel.hidden = true;
    batchSel.innerHTML = '';
    badge.hidden = true;
    sum.textContent = '当前没有正在执行的备份任务';
    for (const id of ['v2-pause', 'v2-resume', 'v2-cancel', 'v2-retry-failed']) {
      $(id).hidden = true;
      $(id).disabled = true;
    }
  }
  renderPipelineStrip(sel ? (v2.current_task || null) : null, sel);

  cloudView.v2Page = v2.task_page || 0;
  const tasks = v2.tasks || [];
  $('v2-tasks-body').innerHTML = tasks.map(t => {
    const tid = String(t.task_id);
    const expanded = cloudView.expandedTasks.has(tid);
    const totalB = Number(t.archive_bytes || 0);
    const doneB = Number(t.confirmed_bytes || 0);
    const isDoneState = ['COMPLETED', 'SKIPPED'].includes(t.task_state);
    const pct = totalB > 0 ? Math.min(100, Math.round((doneB / totalB) * 100)) : (isDoneState ? 100 : 0);
    const progressText = totalB > 0
      ? `${size(doneB)} / ${size(totalB)} · ${pct}%`
      : (isDoneState ? `0 B / 0 B · 100%` : '—');
    const errText = [t.error_code, t.error_reason].filter(Boolean).join(': ');
    const errStageRaw = t.failed_stage || t.display_stage || t.current_phase || '';
    const errStageLabel = v2StageLabels[errStageRaw] || errStageRaw || '—';
    const sha = t.archive_sha256 || t.content_sha256 || '';
    return `<tr>
      <td><button type="button" class="cloud-name-btn" data-v2-task-expand="${tid}" aria-expanded="${expanded}">${cloudEllipsis(t.mod_name || t.mod_uuid)}</button></td>
      <td>${renderV2TaskStatusCell(t)}</td>
      <td><div class="cloud-progress-cell"><progress max="${totalB || 1}" value="${totalB > 0 ? Math.min(doneB, totalB) : (isDoneState ? 1 : 0)}"></progress><span class="cloud-progress-text">${escape(progressText)}</span></div></td>
      <td><div class="cloud-actions">
        ${t.task_state === 'FAILED' && sel ? `<button type="button" data-v2-retry-task="${tid}" data-v2-batch="${escape(sel.batch_id)}" ${connected ? '' : 'disabled'}>重试</button>` : ''}
        <button type="button" data-v2-task-expand="${tid}">${expanded ? '收起' : '详情'}</button>
      </div></td>
    </tr>${expanded ? `<tr class="cloud-detail"><td colspan="4"><div class="cloud-detail-grid">
      ${errText ? `<div class="cloud-detail-item"><span>失败原因</span><code class="cloud-task-error">${escape(errText)}</code></div>` : ''}
      ${errText || t.task_state === 'FAILED' ? `<div class="cloud-detail-item"><span>失败阶段</span><code>${escape(errStageLabel)}</code></div>` : ''}
      <div class="cloud-detail-item"><span>检查点 / 尝试次数</span><code>${escape(t.checkpoint || '无')} · 第 ${t.attempt_count || 0} 次</code></div>
      <div class="cloud-detail-item"><span>版本引用 (version_ref)</span><code>${escape(t.version_ref || '—')}</code></div>
      <div class="cloud-detail-item"><span>云端归档 ID (archive_drive_id)</span><code>${escape(t.archive_drive_id || '—')}</code></div>
      <div class="cloud-detail-item"><span>归档 SHA-256</span><code>${escape(sha || '—')}</code></div>
      <div class="cloud-detail-item"><span>文件数 / 源文件大小</span><code>${t.member_count || 0} 个文件 · ${size(t.source_bytes || 0)}</code></div>
    </div></td></tr>` : ''}`;
  }).join('') || `<tr><td colspan="4" class="quiet">${sel ? '暂无匹配的任务记录' : '当前没有正在执行的备份任务'}</td></tr>`;

  const taskTotal = Number(v2.task_total || 0);
  $('v2-task-page-info').textContent = `共 ${taskTotal} 个任务 · 第 ${cloudView.v2Page + 1} 页`;
  $('v2-task-prev').disabled = cloudView.v2Page <= 0;
  $('v2-task-next').disabled = (cloudView.v2Page + 1) * 60 >= taskTotal;
}

function renderCloudFailed(v2, connected) {
  const failed = v2.failed_tasks || [];
  $('v2-failed-summary').textContent = failed.length
    ? `当前游戏共有 ${failed.length} 项失败任务，支持断点续传或归档复用`
    : '当前游戏无失败项';
  const retryAllBtn = $('v2-failed-retry-all');
  if (retryAllBtn) {
    retryAllBtn.hidden = failed.length === 0;
    retryAllBtn.disabled = !connected || failed.length === 0;
  }
  $('v2-failed-body').innerHTML = failed.map(ft => {
    const errText = [ft.error_code, ft.error_reason].filter(Boolean).join(': ') || '未知错误';
    const metaText = `第 ${ft.attempt_count || 0} 次尝试${ft.checkpoint ? ' · 含检查点' : ''}`;
    const tags = [];
    if (ft.can_reuse_archive) tags.push('<span class="badge cloud-badge" data-cloud-state="backed_up">可复用归档</span>');
    if (ft.can_resume_upload) tags.push('<span class="badge cloud-badge" data-cloud-state="RUNNING">可断点续传</span>');
    return `<tr>
      <td>${cloudEllipsis(ft.mod_name || ft.mod_uuid)}</td>
      <td>${cloudBadge(ft.failed_stage, v2StageLabels)}</td>
      <td class="cloud-task-error">${escape(errText)}<br><small class="quiet">${escape(metaText)}</small></td>
      <td>${formatCloudTime(ft.failed_at)}</td>
      <td><div class="cloud-reuse-tags">${tags.join('') || '<span class="quiet">需重新归档</span>'}</div></td>
      <td><button type="button" data-v2-retry-task="${ft.task_id}" data-v2-batch="${escape(ft.batch_id)}" ${connected ? '' : 'disabled'}>单独重试</button></td>
    </tr>`;
  }).join('') || '<tr><td colspan="6" class="quiet">当前游戏没有失败的备份任务</td></tr>';
}

function renderRestoreFeedback(v2, connected) {
  const box = $('v2-restore-feedback');
  if (!box) return;
  const lr = v2.last_restore || null;
  if (lr) {
    cloudView.restorePendingUntil = 0;
    box.hidden = false;
    if (lr.ok) {
      box.className = 'cloud-banner cloud-banner-ok';
      const cnt = Number(lr.restored_count ?? 0);
      const failCnt = Number(lr.failed_count ?? 0);
      const dir = lr.target_dir || '';
      box.innerHTML = `<span>整批恢复完成：已恢复 <b>${cnt}</b> 个 Mod${failCnt > 0 ? `，失败 ${failCnt} 个` : ''}${dir ? ` · 目标目录：${escape(dir)}` : ''}</span>`;
    } else if (lr.code === 'RESTORE_CONFLICT') {
      box.className = 'cloud-banner cloud-banner-warn';
      const conflicts = Array.isArray(lr.conflicts) ? lr.conflicts : [];
      const bid = lr.batch_id || '';
      const gk = lr.game_key || v2.game?.game_key || '';
      const tdir = lr.target_dir || '';
      box.innerHTML = `<span>恢复冲突：检测到 <b>${conflicts.length}</b> 个已存在路径，未覆盖现有文件。</span>`
        + (bid && gk ? `<button type="button" data-v2-restore-batch="${escape(bid)}" data-v2-game="${escape(gk)}" data-v2-overwrite="1" data-v2-target-dir="${escape(tdir)}" ${connected ? '' : 'disabled'}>覆盖并重新恢复</button>` : '');
    } else {
      box.className = 'cloud-banner cloud-banner-error';
      box.innerHTML = `<span>恢复失败：${escape(lr.code || 'RESTORE_FAILED')}${lr.message ? ` · ${escape(lr.message)}` : ''}</span>`;
    }
    return;
  }
  if (cloudView.restorePendingUntil > Date.now()) {
    box.hidden = false;
    box.className = 'cloud-banner cloud-banner-info';
    box.innerHTML = '<span>正在执行整批恢复，请稍候…</span>';
    return;
  }
  box.hidden = true;
  box.innerHTML = '';
}

function renderCloudHistory(v2, connected) {
  const game = v2.game || null;
  const gameKey = game?.game_key || '';
  $('v2-history-btn').disabled = !connected || !gameKey;
  renderRestoreFeedback(v2, connected);

  const allHistory = Array.isArray(v2.history_batches)
    ? v2.history_batches
    : (v2.batches || []).filter(b => ['COMPLETED', 'PARTIAL', 'FAILED', 'CANCELLED'].includes(b.state));
  const statusFilter = cloudView.historyStatus || '';
  const typeFilter = cloudView.historyType || '';
  const batches = allHistory.filter(b => {
    if (statusFilter && b.state !== statusFilter) return false;
    const bType = b.batch_type || (b.scope === 'selected' ? 'selected' : 'full');
    if (typeFilter && bType !== typeFilter) return false;
    return true;
  });
  const container = $('v2-history-batches');
  if (batches.length === 0) {
    container.innerHTML = allHistory.length > 0
      ? '<p class="quiet">当前筛选条件下暂无匹配的备份历史记录。</p>'
      : '<p class="quiet">当前游戏暂无已完成的备份历史记录。</p>';
  } else {
    const treeHead = `<div class="cloud-history-tree-head">
      <span>归档树：<b>${escape(game?.name || '当前游戏')}</b> → 批次 → Mod → 版本 → <code>archive.zip</code></span>
      <span class="quiet">共 ${batches.length} 个历史批次${allHistory.length !== batches.length ? `（总计 ${allHistory.length}）` : ''}</span>
    </div>`;
    const batchCards = batches.map((b, i) => {
      const items = Array.isArray(b.items) ? b.items : [];
      const batchBytes = items.reduce((acc, it) => acc + Number(it.archive_bytes || 0), 0) || Number(b.uploaded_bytes || b.total_bytes || 0);
      const bType = b.batch_type || (b.scope === 'selected' ? 'selected' : 'full');
      const batchType = v2BatchTypeLabels[bType] || (b.scope === 'selected' ? '选中备份' : '完整备份');
      const bGameKey = b.game_key || gameKey;
      const canBatchRestore = connected && Boolean(bGameKey) && !items.some(it => it.current_managed)
        && (Number(b.completed || 0) > 0 || items.some(it => it.version_ref));
      const itemRows = items.map(it => {
        const itemKey = `${b.batch_id}:${it.task_id}`;
        const expanded = cloudView.expandedHistoryItems.has(itemKey);
        const verShort = it.current_managed ? '已迁移至当前资产' : it.version_ref ? `v/${String(it.version_ref).slice(0, 12)}` : '未生成版本';
        const errText = [it.error_code, it.error_message].filter(Boolean).join(': ');
        const canRestoreOne = connected && Boolean(bGameKey) && Boolean(it.version_ref);
        return `<tr>
          <td><button type="button" class="cloud-name-btn" data-v2-history-item-expand="${escape(itemKey)}" aria-expanded="${expanded}">${cloudEllipsis(it.mod_name || it.mod_uuid)}</button></td>
          <td><span class="cloud-archive-chip" title="${escape(it.version_ref || '')}">${escape(verShort)}</span><br><small class="quiet">${formatCloudTime(it.updated_at)}</small></td>
          <td><span class="cloud-archive-chip">archive.zip · ${it.archive_bytes > 0 ? size(it.archive_bytes) : '—'}</span></td>
          <td>${cloudBadge(it.task_state, v2StageLabels)}</td>
          <td><div class="cloud-actions">
            <button type="button" data-v2-restore="${escape(it.mod_uuid)}" data-v2-version="${escape(it.version_ref || '')}" data-v2-game="${escape(bGameKey)}" ${canRestoreOne ? '' : 'disabled'}>单 Mod 恢复</button>
            <button type="button" data-v2-history-item-expand="${escape(itemKey)}">${expanded ? '收起' : '详情'}</button>
          </div></td>
        </tr>${expanded ? `<tr class="cloud-detail"><td colspan="5"><div class="cloud-detail-grid">
          <div class="cloud-detail-item"><span>版本引用 (version_ref)</span><code>${escape(it.version_ref || '—')}</code></div>
          <div class="cloud-detail-item"><span>云端归档 ID (archive_drive_id)</span><code>${escape(it.archive_drive_id || '—')}</code></div>
          <div class="cloud-detail-item"><span>SHA-256</span><code>${escape(it.content_sha256 || '—')}</code></div>
          <div class="cloud-detail-item"><span>归档成员数 / 原始大小</span><code>${it.member_count || 0} 个文件 · ${size(it.source_bytes || 0)}</code></div>
          ${errText ? `<div class="cloud-detail-item"><span>失败信息</span><code class="cloud-task-error">${escape(errText)}</code></div>` : ''}
        </div></td></tr>` : ''}`;
      }).join('');
      return `
      <details class="cloud-history-card" data-v2-history-batch="${escape(b.batch_id)}"${i === 0 ? ' open' : ''}>
        <summary>
          <span class="cloud-history-summary-main">
            <b>${escape(batchType)}</b>
            <code class="quiet">${escape(b.batch_id.slice(0, 10))}</code>
            ${cloudBadge(b.state, v2BatchLabels)}
            <span>成功 ${b.completed ?? 0} / ${b.total ?? 0}${b.failed ? ` · 失败 ${b.failed}` : ''}</span>
            <span>归档 ${size(batchBytes)}</span>
            <span class="quiet">${formatCloudTime(b.finished_at || b.created_at)}</span>
          </span>
          <span class="cloud-history-summary-actions">
            <button type="button" class="cloud-restore-batch-btn" data-v2-restore-batch="${escape(b.batch_id)}" data-v2-game="${escape(bGameKey)}" ${canBatchRestore ? '' : 'disabled'}>整批恢复</button>
          </span>
        </summary>
        ${itemRows ? `<div class="cloud-table-scroll"><table class="cloud-history-items-table" aria-label="批次归档 Mod 列表"><thead><tr><th scope="col">Mod 名称</th><th scope="col">版本与时间</th><th scope="col">归档文件</th><th scope="col">状态</th><th scope="col">操作</th></tr></thead><tbody>${itemRows}</tbody></table></div>`
          : '<p class="quiet" style="margin:8px 0 0">该批次暂无 Mod 归档记录</p>'}
      </details>`;
    }).join('');
    container.innerHTML = treeHead + batchCards;
  }
  const history = v2.history || [];
  $('v2-history-list').innerHTML = history.map(h =>
    `<li><span>清单 ${escape(h.name || h.id)}</span><span class="quiet">${escape(h.created || '')}</span></li>`
  ).join('') || '<li class="quiet">点击「刷新历史」拉取 Google Drive 云端清单记录</li>';
}

$('cloud-nav').onclick = openCloud;
for (const key of ['disconnect', 'refresh', 'open-drive', 'open-recovery']) {
  $('cloud-' + key).onclick = () => cloudCommand(key);
}
$('cloud-connect').onclick = connectCloud;
$('cloud-cancel-connect').onclick = () => cloudView.connecting
  ? cloudCommand('cancel-connect', {oauth_id: cloudView.connectRequest})
  : cloudCommand('cancel');
$('cloud-import').onclick = importCloudClient;
$('cloud-theme').onchange = event => {
  const isLight = event.target.value === 'light';
  $('cloud-space').dataset.theme = isLight ? 'light' : 'dark';
  cloudCommand('theme', {light_theme: isLight});
};
$('cloud-error-retry').onclick = () => { showCloudError(''); refreshCloud(true); };

for (const name of ['overview', 'tasks', 'failed', 'history']) {
  $('cloud-tab-' + name).onclick = () => switchCloudTab(name);
}
if ($('v2-failed-refresh')) {
  $('v2-failed-refresh').onclick = () => refreshCloud(true);
}
if ($('v2-failed-retry-all')) {
  $('v2-failed-retry-all').onclick = async () => {
    const failed = cloudView.state?.v2?.failed_tasks || [];
    const batchIds = [...new Set(failed.map(ft => ft.batch_id).filter(Boolean))];
    for (const bid of batchIds) {
      await cloudCommand('v2-retry-failed', {batch_id: bid});
    }
  };
}
if ($('v2-history-status')) {
  $('v2-history-status').onchange = event => {
    cloudView.historyStatus = event.target.value;
    if (cloudView.state?.v2) renderCloudHistory(cloudView.state.v2, cloudView.state.connection === 'connected');
  };
}
if ($('v2-history-type')) {
  $('v2-history-type').onchange = event => {
    cloudView.historyType = event.target.value;
    if (cloudView.state?.v2) renderCloudHistory(cloudView.state.v2, cloudView.state.connection === 'connected');
  };
}

async function startV2Backup(mode, modIds = null) {
  const aid = cloudResolveAppId() || String(cloudView.state?.v2?.game?.app_id || '');
  if (!aid) return;
  const payload = {app_id: Number(aid), mode};
  if (modIds && modIds.length) payload.mod_ids = modIds.map(Number);
  if (!window.confirm('逐项迁移所选范围。只有云端校验和提交成功后，才会清理 SMM 托管的本体文件。')) return;
  const ok = await cloudCommand('migrate-current', payload);
  if (ok) {
    cloudView.selected.clear();
    await refreshCloud(true);
  }
}

$('v2-btn-full').onclick = () => startV2Backup('full');
$('v2-btn-incremental').onclick = () => startV2Backup('incremental');
$('v2-backup-selected').onclick = () => {
  if (cloudView.selected.size) startV2Backup('selected', [...cloudView.selected]);
};

for (const id of ['v2-mod-search', 'v2-mod-status', 'v2-mod-source']) {
  $(id).oninput = () => { cloudView.modPage = 0; refreshCloud(true); };
}
$('v2-mod-prev').onclick = () => { if (cloudView.modPage > 0) { --cloudView.modPage; refreshCloud(true); } };
$('v2-mod-next').onclick = () => { ++cloudView.modPage; refreshCloud(true); };
$('v2-mod-select-all').onchange = event => {
  const mods = cloudView.state?.v2?.game_mods || [];
  for (const m of mods) {
    const mid = String(m.mod_id);
    if (event.target.checked) cloudView.selected.add(mid);
    else cloudView.selected.delete(mid);
  }
  if (cloudView.state?.v2) renderCloudMods(cloudView.state.v2, cloudView.state.connection === 'connected');
};

$('v2-batch-select').onchange = event => {
  cloudView.v2Batch = event.target.value;
  cloudView.v2Page = 0;
  cloudCommand('v2-select-batch', {batch_id: cloudView.v2Batch});
};
$('v2-task-filter').onchange = event => { cloudView.v2Filter = event.target.value; cloudView.v2Page = 0; refreshCloud(true); };
$('v2-task-prev').onclick = () => { if (cloudView.v2Page > 0) { --cloudView.v2Page; refreshCloud(true); } };
$('v2-task-next').onclick = () => { ++cloudView.v2Page; refreshCloud(true); };
$('v2-pause').onclick = () => cloudView.v2Batch && cloudCommand('v2-pause', {batch_id: cloudView.v2Batch});
$('v2-resume').onclick = () => cloudView.v2Batch && cloudCommand('v2-resume', {batch_id: cloudView.v2Batch});
$('v2-cancel').onclick = () => cloudView.v2Batch && cloudCommand('v2-cancel', {batch_id: cloudView.v2Batch});
$('v2-retry-failed').onclick = () => cloudView.v2Batch && cloudCommand('v2-retry-failed', {batch_id: cloudView.v2Batch});
$('v2-history-btn').onclick = () => {
  const gameKey = cloudView.state?.v2?.game?.game_key
    || cloudView.state?.v2?.active_batch?.game_key
    || cloudView.state?.v2?.history_batches?.[0]?.game_key;
  if (gameKey) cloudCommand('v2-history', {game_key: gameKey});
};

$('cloud-space').addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  const {
    v2ModExpand, v2ModBackup, v2TaskExpand, v2RetryTask, v2Batch, restoreCurrent,
    v2Restore, v2Version, v2Game, v2RestoreBatch, v2Overwrite, v2TargetDir, v2HistoryItemExpand
  } = button.dataset;
  if (restoreCurrent) {
    void cloudCommand('restore-current', {mod_uuid: restoreCurrent});
    return;
  }
  if (v2ModExpand && cloudView.state?.v2) {
    if (cloudView.expandedMods.has(v2ModExpand)) cloudView.expandedMods.delete(v2ModExpand);
    else cloudView.expandedMods.add(v2ModExpand);
    renderCloudMods(cloudView.state.v2, cloudView.state.connection === 'connected');
  }
  if (v2ModBackup) startV2Backup('selected', [Number(v2ModBackup)]);
  if (v2TaskExpand && cloudView.state?.v2) {
    if (cloudView.expandedTasks.has(v2TaskExpand)) cloudView.expandedTasks.delete(v2TaskExpand);
    else cloudView.expandedTasks.add(v2TaskExpand);
    renderCloudTasks(cloudView.state.v2, cloudView.state.connection === 'connected');
  }
  if (v2HistoryItemExpand && cloudView.state?.v2) {
    if (cloudView.expandedHistoryItems.has(v2HistoryItemExpand)) cloudView.expandedHistoryItems.delete(v2HistoryItemExpand);
    else cloudView.expandedHistoryItems.add(v2HistoryItemExpand);
    renderCloudHistory(cloudView.state.v2, cloudView.state.connection === 'connected');
  }
  if (v2RetryTask && v2Batch) cloudCommand('v2-retry-task', {batch_id: v2Batch, task_id: Number(v2RetryTask)});
  if (v2Restore && v2Version && v2Game) {
    cloudView.restorePendingUntil = Date.now() + 10000;
    cloudCommand('v2-restore', {game_key: v2Game, mod_uuid: v2Restore, version_ref: v2Version});
  }
  if (v2RestoreBatch && v2Game) {
    event.preventDefault();
    event.stopPropagation();
    cloudView.restorePendingUntil = Date.now() + 15000;
    const args = {batch_id: v2RestoreBatch, game_key: v2Game};
    if (v2Overwrite === '1') args.overwrite = true;
    if (v2TargetDir) args.target_dir = v2TargetDir;
    cloudCommand('v2-restore-batch', args);
  }
});

$('v2-mods-body').addEventListener('change', event => {
  const mid = event.target.dataset.v2ModSelect;
  if (!mid || !cloudView.state?.v2) return;
  if (event.target.checked) cloudView.selected.add(mid);
  else cloudView.selected.delete(mid);
  renderCloudMods(cloudView.state.v2, cloudView.state.connection === 'connected');
});

const prevCloudGameChange = $('game').onchange;
$('game').onchange = (...args) => {
  if (typeof prevCloudGameChange === 'function') prevCloudGameChange.apply($('game'), args);
  const val = $('game').value;
  cloudView.appId = (val && val !== '__other__' && /^-?\d+$/.test(val)) ? val : '';
  cloudView.selected.clear();
  cloudView.expandedMods.clear();
  cloudView.expandedTasks.clear();
  cloudView.expandedHistoryItems.clear();
  cloudView.modPage = 0;
  cloudView.v2Batch = '';
  cloudView.v2Page = 0;
  cloudView.signature = '';
  if (S.space === 'cloud') refreshCloud(true);
};
