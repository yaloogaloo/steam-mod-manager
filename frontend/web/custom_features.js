let archivePage = 0;
let archiveRunning = false;
let archiveOpened = '';
let archiveNeedForm = false;
let archivePulling = false;
let archiveEpoch = 0;
let archiveLogSignature = '';
let archiveTableSignature = '';
const archiveKind = {new:'新增', update:'更新', skip:'未变化', error:'—', stopped:'—'};
const archiveStatus = {success:'成功', skipped:'已跳过', failed:'失败', stopped:'已停止'};

function archiveStatusCell(row) {
  const label = archiveStatus[row.status] || row.status || '';
  if (row.status === 'failed' && row.message) {
    return `${escape(label)}<div class="archive-fail-reason" title="${escape(row.message)}">${escape(row.message)}</div>`;
  }
  return escape(label);
}

function archiveProgressSummary(text) {
  const raw = String(text || '');
  const line = raw.split(/\r?\n/).find(item => item.trim()) || '';
  return {compact: line, full: raw};
}

function archiveFields() {
  return {
    game: $('game').value,
    source_dir: $('archive-source').value.trim(),
    output_dir: $('archive-output').value.trim(),
    tool_path: $('archive-tool').value.trim(),
    format: '7z',
    level: Number($('archive-level').value),
    open_output: $('archive-open').checked
  };
}

function applyArchiveForm(settings) {
  $('archive-source').value = settings.source_dir || '';
  $('archive-output').value = settings.output_dir || '';
  $('archive-tool').value = settings.tool_path || '';
  $('archive-level').value = Number.isFinite(Number(settings.level)) ? settings.level : 9;
  $('archive-open').checked = !!settings.open_output;
  $('archive-format').value = '7z';
}

function archiveLogState(state, stats) {
  if (state.running) return 'running';
  if (Number(stats.failed) > 0) return 'failed';
  const progress = String(state.progress || '');
  if ((state.logs || []).length || Number(stats.compressed) > 0 || Number(stats.skipped) > 0 || /完成|跳过|失败|成功/.test(progress)) {
    return 'success';
  }
  return 'idle';
}

function archiveLogPlaceholder(panelState, progressText) {
  const stage = String(progressText || '').trim();
  if (panelState === 'running') {
    const message = stage || '任务已开始，正在等待日志';
    return `<div class="archive-log-placeholder archive-log-waiting"><span></span> <b>[INFO]</b> ${escape(message)}</div>`;
  }
  if (panelState === 'failed') {
    return `<div class="archive-log-placeholder"><span></span> <b>[INFO]</b> ${escape(stage || '任务已结束，存在失败项。请查看上方压缩记录中的失败原因。')}</div>`;
  }
  if (panelState === 'success') {
    return `<div class="archive-log-placeholder"><span></span> <b>[INFO]</b> ${escape(stage || '任务已完成。')}</div>`;
  }
  return '<div class="archive-log-placeholder"><span></span> <b>[INFO]</b> 尚未执行任务。开始压缩后，进度与摘要会显示在这里。</div>';
}

function archiveLogLines(logs) {
  if (logs.length <= 120) return logs;
  const omitted = logs.length - 100;
  return logs.slice(0, 20).concat(
    [{at: '', level: 'INFO', message: `… 省略中间 ${omitted} 条日志 …`}],
    logs.slice(-80),
  );
}

function archiveLogMarkup(state, stats, logs) {
  const panelState = archiveLogState(state, stats);
  const progress = archiveProgressSummary(state.progress).compact;
  if (logs.length) {
    return archiveLogLines(logs).map(row => `<div class="${row.level === 'ERROR' ? 'archive-log-error' : ''}"><span>${escape(row.at)}</span> <b>[${escape(row.level)}]</b> ${escape(row.message)}</div>`).join('');
  }
  return archiveLogPlaceholder(panelState, progress);
}

function syncArchiveSettingsScrollHint() {
  const body = document.querySelector('#custom-space .custom-settings-body');
  const hint = document.getElementById('archive-settings-scroll-hint');
  if (!body || !hint) return;
  const overflow = body.scrollHeight > body.clientHeight + 4;
  const atBottom = body.scrollTop + body.clientHeight >= body.scrollHeight - 6;
  hint.hidden = !overflow || atBottom;
}

function renderArchive(state) {
  const stats = state.stats || {total: 0, compressed: 0, skipped: 0, failed: 0};
  $('archive-total').textContent = stats.total;
  $('archive-compressed').textContent = stats.compressed;
  $('archive-skipped').textContent = stats.skipped;
  $('archive-failed').textContent = stats.failed;
  const progress = archiveProgressSummary(state.progress);
  $('archive-progress').textContent = progress.compact;
  $('archive-progress').title = progress.full && progress.full !== progress.compact ? progress.full : '';
  archiveRunning = !!state.running;
  const busy = archiveRunning;
  $('archive-start').textContent = busy ? '停止任务' : '开始压缩';
  $('archive-start').disabled = !!S.readOnly && !busy;
  for (const id of ['archive-source', 'archive-output', 'archive-tool', 'archive-level', 'archive-open', 'archive-save', 'archive-source-pick', 'archive-output-pick', 'archive-tool-pick']) {
    $(id).disabled = busy || !!S.readOnly;
  }
  const records = document.querySelector('#custom-space .custom-records');
  if (records) records.classList.toggle('is-empty', !Number(stats.total) && !busy);
  const logPanel = document.querySelector('#custom-space .custom-log-panel');
  const panelState = archiveLogState(state, stats);
  if (logPanel) logPanel.dataset.state = panelState;
  const rows = state.items || [];
  const tableSig = JSON.stringify(rows);
  if (tableSig !== archiveTableSignature) {
    archiveTableSignature = tableSig;
    $('archive-rows').innerHTML = rows.map(row => `<tr><td>${escape(row.at)}</td><td title="${escape(row.name)}">${escape(row.name)}</td><td>${archiveStatusCell(row)}</td><td>${escape(archiveKind[row.kind] || '—')}</td><td>${row.size == null ? '' : escape(size(row.size))}</td><td>${row.can_open ? `<button type="button" data-archive-open="${Number(row.id)}">打开</button>` : ''}</td></tr>`).join('') || '<tr><td colspan="6">尚无压缩记录</td></tr>';
  }
  $('archive-page').textContent = stats.total ? `${(state.page || 0) + 1} / ${state.pages || 1}` : '';
  $('archive-prev').disabled = !(state.page > 0);
  $('archive-next').disabled = !stats.total || (state.page || 0) + 1 >= (state.pages || 1);
  const logs = state.logs || [];
  const logSig = JSON.stringify({
    logs,
    running: !!state.running,
    progress: progress.compact,
    panel: panelState,
  });
  if (logSig !== archiveLogSignature) {
    archiveLogSignature = logSig;
    const box = $('archive-log');
    const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 28;
    box.innerHTML = archiveLogMarkup(state, stats, logs);
    if (stick || panelState === 'running') box.scrollTop = box.scrollHeight;
  }
  syncArchiveSettingsScrollHint();
  if (state.open_token && state.open_token !== archiveOpened) {
    archiveOpened = state.open_token;
    rpc('archive-reveal', {game: $('game').value, token: state.open_token}, true).catch(() => {});
  }
}

async function refreshArchive(loadForm) {
  if (loadForm) archiveNeedForm = true;
  if (!bridge || !$('game').value) return;
  const epoch = ++archiveEpoch;
  const game = $('game').value;
  try {
    const state = await rpc('archive-state', {game, page: archivePage});
    if (epoch !== archiveEpoch || game !== $('game').value) return;
    if (archiveNeedForm && state.settings) {
      applyArchiveForm(state.settings);
      archiveNeedForm = false;
    }
    renderArchive(state);
  } catch (error) {
    if (epoch === archiveEpoch && S.space === 'custom') $('archive-progress').textContent = error.message;
  }
}

async function pickArchive(action, input) {
  try {
    const result = await rpc(action, {game: $('game').value}, true);
    if (!result.cancelled && result.path) input.value = result.path;
  } catch (error) {
    $('archive-progress').textContent = error.message;
  }
}

$('custom-nav').onclick = () => {
  showSpace('custom');
  if ($('archive-log') && !$('archive-log').innerHTML.trim()) {
    const panel = document.querySelector('#custom-space .custom-log-panel');
    if (panel) panel.dataset.state = 'idle';
    $('archive-log').innerHTML = archiveLogPlaceholder('idle', '');
  }
  refreshArchive(true);
  syncArchiveSettingsScrollHint();
};
$('archive-source-pick').onclick = () => pickArchive('archive-pick-source', $('archive-source'));
$('archive-output-pick').onclick = () => pickArchive('archive-pick-output', $('archive-output'));
$('archive-tool-pick').onclick = () => pickArchive('archive-pick-tool', $('archive-tool'));
$('archive-refresh').onclick = () => refreshArchive(false);
$('archive-prev').onclick = () => { archivePage = Math.max(0, archivePage - 1); archiveTableSignature = ''; refreshArchive(false); };
$('archive-next').onclick = () => { archivePage += 1; archiveTableSignature = ''; refreshArchive(false); };
$('archive-save').onclick = async () => {
  try {
    const result = await rpc('archive-save', archiveFields(), true);
    $('archive-progress').textContent = result.message || '已保存当前游戏的默认设置';
  } catch (error) {
    $('archive-progress').textContent = error.message;
  }
};
$('archive-start').onclick = async () => {
  try {
    if (archiveRunning) {
      await rpc('archive-stop', {game: $('game').value}, true);
      refreshArchive(false);
      return;
    }
    archivePage = 0;
    archiveTableSignature = '';
    archiveLogSignature = '';
    await rpc('archive-start', archiveFields(), true);
    archiveRunning = true;
    $('archive-start').textContent = '停止任务';
    const logPanel = document.querySelector('#custom-space .custom-log-panel');
    if (logPanel) logPanel.dataset.state = 'running';
    if (!$('archive-progress').textContent.trim()) {
      $('archive-progress').textContent = '任务已开始，正在等待日志';
    }
    $('archive-log').innerHTML = archiveLogPlaceholder('running', $('archive-progress').textContent);
    refreshArchive(false);
  } catch (error) {
    $('archive-progress').textContent = error.message;
  }
};
const archiveSettingsBody = document.querySelector('#custom-space .custom-settings-body');
if (archiveSettingsBody) {
  archiveSettingsBody.addEventListener('scroll', syncArchiveSettingsScrollHint, {passive: true});
  window.addEventListener('resize', syncArchiveSettingsScrollHint);
}
$('archive-rows').onclick = event => {
  const button = event.target.closest('[data-archive-open]');
  if (!button) return;
  rpc('archive-open', {game: $('game').value, item_id: Number(button.dataset.archiveOpen)}, true).catch(error => {
    $('archive-progress').textContent = error.message;
  });
};
const previousGameChange = $('game').onchange;
$('game').onchange = () => {
  previousGameChange();
  archivePage = 0;
  archiveTableSignature = '';
  if (S.space === 'custom') refreshArchive(true);
};
setInterval(() => {
  if (!bridge || archivePulling) return;
  if (S.space !== 'custom' && !archiveRunning) return;
  archivePulling = true;
  refreshArchive(false).finally(() => { archivePulling = false; });
}, 400);
