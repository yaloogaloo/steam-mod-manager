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
  const logSig = JSON.stringify(logs);
  if (logSig !== archiveLogSignature) {
    archiveLogSignature = logSig;
    const box = $('archive-log');
    const stick = box.scrollTop + box.clientHeight >= box.scrollHeight - 28;
    box.innerHTML = logs.map(row => `<div class="${row.level === 'ERROR' ? 'archive-log-error' : ''}"><span>${escape(row.at)}</span> <b>[${escape(row.level)}]</b> ${escape(row.message)}</div>`).join('');
    if (stick) box.scrollTop = box.scrollHeight;
  }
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

$('custom-nav').onclick = () => showSpace('custom');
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
      return;
    }
    archivePage = 0;
    archiveTableSignature = '';
    archiveLogSignature = '';
    await rpc('archive-start', archiveFields(), true);
    archiveRunning = true;
    $('archive-start').textContent = '停止任务';
    refreshArchive(false);
  } catch (error) {
    $('archive-progress').textContent = error.message;
  }
};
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
