const cloudView = {
  selected: new Set(), expanded: new Set(), tab: 'assets', page: 0, taskPage: 0,
  state: null, signature: '', loading: false, refreshing: false, libraryRevision: 0,
  importing: false, connecting: false, connectRequest: '', clientRevision: 0
};
const cloudLabels = {
  disconnected: '未连接', connecting: '检查连接…', authorizing: '等待浏览器授权…',
  connected: '已连接', expired: '须重新授权', readonly: '只读模式',
  complete: '已备份', partial: '部分备份', pending: '未备份', remote: '云端独有',
  queued: '已排队', uploading: '上传中', downloading: '下载中', done: '已完成',
  paused: '已暂停', failed: '失败'
};

async function cloudCommand(action, args = {}) {
  try {
    await rpc('cloud-command', {action, ...args}, true);
    $('cloud-message').textContent = '';
    cloudView.signature = '';
    await refreshCloud();
  } catch (error) {
    $('cloud-message').textContent = error.message;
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
  $('cloud-worker-status').textContent = '';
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
    await refreshCloud();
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
  $('cloud-worker-status').textContent = '';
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
    await refreshCloud();
  }
}

async function openCloud() {
  showSpace('cloud');
  if (!S.readOnly && !cloudView.loading) {
    cloudView.loading = true;
    try {
      await rpc('cloud-command', {action: 'scan'}, true);
    } catch (error) {
      $('cloud-message').textContent = error.message;
    } finally {
      cloudView.loading = false;
    }
  }
  await refreshCloud();
}

async function refreshCloud() {
  if (!bridge || S.space !== 'cloud' || cloudView.refreshing) return;
  cloudView.refreshing = true;
  const clientRevision = cloudView.clientRevision;
  try {
    const state = await rpc('cloud-state', {
      search: $('cloud-search').value, source: $('cloud-source').value,
      app_id: $('cloud-game').value, cloud: $('cloud-status').value,
      page: cloudView.page, task_page: cloudView.taskPage
    }, false, {timeout: 10000});
    if (S.space !== 'cloud' || clientRevision !== cloudView.clientRevision) return;
    cloudView.state = state;
    const signature = JSON.stringify(state);
    if (signature !== cloudView.signature) {
      cloudView.signature = signature;
      renderCloud(state);
    }
  } catch (error) {
    $('cloud-message').textContent = error.message;
  } finally {
    cloudView.refreshing = false;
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
    $('cloud-message').textContent = error.message;
  }
}

function cloudOptions(id, values, placeholder) {
  const select = $(id), previous = select.value;
  select.replaceChildren(new Option(placeholder, ''), ...values.map(([value, name]) => new Option(name, value)));
  select.value = [...select.options].some(x => x.value === previous) ? previous : '';
}

function cloudBadge(state) {
  return `<span class="badge cloud-badge" data-cloud-state="${escape(state)}">${escape(cloudLabels[state] || state)}</span>`;
}

function cloudName(value) {
  return `<span class="cloud-ellipsis" title="${escape(value)}">${escape(value)}</span>`;
}

function renderCloudConnection(state) {
  const connected = state.connection === 'connected';
  const readOnly = state.connection === 'readonly';
  const busy = ['authorizing', 'connecting'].includes(state.connection);
  const accountStatus = state.connection === 'disconnected' && state.client
    ? 'OAuth 客户端已配置 · 尚未授权' : cloudLabels[state.connection] || '未连接';
  $('cloud-account').textContent = [accountStatus, state.user].filter(Boolean).join(' · ');
  $('cloud-connect').textContent = state.connection === 'expired' ? '重新授权' : '连接';
  $('cloud-connect').hidden = readOnly || connected || !state.client || busy;
  $('cloud-connect').disabled = cloudView.importing || cloudView.connecting;
  $('cloud-import').disabled = busy || cloudView.importing || cloudView.connecting;
  $('cloud-import').setAttribute('aria-busy', String(cloudView.importing));
  $('cloud-link-actions').hidden = readOnly;
  $('cloud-space').dataset.theme = state.settings?.light_theme ? 'light' : 'dark';
  $('cloud-theme').value = $('cloud-space').dataset.theme;
  $('cloud-cancel').hidden = cloudView.importing || (!cloudView.connecting && !busy && !state.activity);
  $('cloud-open-drive').hidden = !connected;
  $('cloud-disconnect').disabled = cloudView.importing || cloudView.connecting || (!connected && state.connection !== 'expired');
  $('cloud-refresh').disabled = !connected;
  $('cloud-usage').textContent = state.quota?.limit
    ? `${size(Number(state.quota.usage || 0))} / ${size(Number(state.quota.limit))}`
    : connected && Number(state.quota?.usage) >= 0 ? `已使用 ${size(Number(state.quota.usage))}` : '容量待连接';
  const progress = $('cloud-quota');
  progress.hidden = !state.quota?.limit;
  if (!progress.hidden) {
    progress.max = Number(state.quota.limit);
    progress.value = Number(state.quota.usage || 0);
  }
}

function renderCloud(state) {
  renderCloudConnection(state);
  const connected = state.connection === 'connected';
  $('cloud-local-total').textContent = state.local_count ?? '—';
  $('cloud-complete-total').textContent = state.complete ?? '—';
  $('cloud-pending-total').textContent = state.pending ?? '—';
  $('cloud-open-recovery').hidden = !state.restore_output;
  $('cloud-restore-output').textContent = state.restore_output || '';
  $('cloud-worker-status').textContent = cloudView.importing || cloudView.connecting || state.activity === 'client'
    ? '' : state.message || (state.activity ? '正在处理…' : '');
  $('cloud-diagnostic-result').textContent = state.diagnostic?.state === 'passed'
    ? Object.entries(state.diagnostic.hashes).map(([file, digest]) => file + ' · SHA-256 ' + digest).join('\n')
      + '\n数据库快照 · SHA-256 ' + state.diagnostic.snapshot_sha256
    : ({running: '正在用合成 Mod 验证上传、下载及隔离恢复…', failed: '诊断失败，请查看操作状态。'})[state.diagnostic?.state] || '';
  for (const button of document.querySelectorAll('[data-cloud-write]')) button.disabled = !connected;
  $('cloud-automatic').checked = !!state.settings?.automatic;
  $('cloud-metadata').checked = state.settings?.metadata !== false;
  cloudOptions('cloud-game', state.games || [], '全部游戏');
  cloudOptions('cloud-source', (state.sources || []).map(x => [x, x]), '全部来源');

  const plan = state.plan;
  $('cloud-plan').hidden = !plan;
  if (plan) {
    $('cloud-plan-summary').textContent =
      `${plan.mods} 个 Mod · ${plan.files} 个资源文件 · ${plan.existing} 个云端已有对象 · ${plan.missing} 项本地缺失`;
    $('cloud-plan-size').textContent =
      `待传输 ${size(plan.bytes)} · 可用 ${plan.available === null ? '无限额或未提供' : size(plan.available)}`;
    $('cloud-confirm').disabled = plan.available !== null && plan.bytes > plan.available;
  }
  renderCloudAssets(state, connected);
  renderCloudTasks(state);
  $('cloud-database-list').innerHTML = (state.database || []).map(row =>
    `<li>${cloudName(row.created || row.name)} <span>${size(row.size)}</span>
      <button data-cloud-download="${escape(row.id)}" ${connected ? '' : 'disabled'}>下载并预检</button></li>`
  ).join('') || '<li class="quiet">暂无云端数据库快照</li>';
}

function renderCloudAssets(state, connected) {
  cloudView.page = state.page || 0;
  const rows = (state.rows || []).map(row => {
    const canUpload = connected && (row.directory || (row.files || []).some(file => !file.missing));
    const detail = cloudView.expanded.has(row.id);
    const files = (row.files || []).map(file => `<li>${cloudName(file.name)}
        <span>${file.missing ? '本地缺失' : size(file.size)}</span></li>`).join('');
    const versions = (row.versions || []).map(v => `<li>${cloudName(v.created || v.name)}
        <button data-cloud-download="${escape(v.id)}" ${connected ? '' : 'disabled'}>恢复此版本</button></li>`).join('');
    return `<tr>
      <td><input type="checkbox" aria-label="选中 ${escape(row.name)}" data-cloud-select="${escape(row.id)}"
        ${cloudView.selected.has(row.id) ? 'checked' : ''} ${canUpload ? '' : 'disabled'}></td>
      <td>${cloudName(row.name)}</td><td>${cloudName(row.game || '未关联游戏')}</td>
      <td>${escape(row.source || '—')}</td><td>${row.count ?? '—'}</td><td>${row.directory ? '目录' : size(row.bytes)}</td>
      <td>${row.cloud === 'remote' ? '本地缺失' : row.missing ? '部分缺失' :
        row.count ? '已保管' : '无本地资源'}</td><td>${cloudBadge(row.cloud)}</td>
      <td><div class="cloud-actions">
        <button data-cloud-expand="${escape(row.id)}" aria-expanded="${detail}">${detail ? '收起' : '详情'}</button>
        ${canUpload ? `<button data-cloud-upload="${escape(row.id)}">备份</button>` : ''}
      </div></td>
    </tr>${detail ? `<tr class="cloud-detail"><td colspan="9"><div>
      <section><strong>本地文件</strong><ul>${files}${row.directory ? '<li>散装目录</li>' : ''}${!row.directory && !files ? '<li>无本地资源</li>' : ''}</ul></section>
      <section><strong>云端恢复点</strong><ul>${versions || '<li>尚无恢复点</li>'}</ul></section>
    </div></td></tr>` : ''}`;
  });
  $('cloud-assets-body').innerHTML = rows.join('') || '<tr><td colspan="9" class="quiet">没有匹配的备份资产</td></tr>';
  const total = state.total || 0;
  $('cloud-asset-page').textContent = `${total} 个结果 · 已选 ${cloudView.selected.size} 个`;
  $('cloud-prev').disabled = !cloudView.page;
  $('cloud-next').disabled = (cloudView.page + 1) * 60 >= total;
  $('cloud-backup-selected').disabled = !connected || !cloudView.selected.size;
  $('cloud-backup-game').disabled = !connected || !$('cloud-game').value;
}

function renderCloudTasks(state) {
  cloudView.taskPage = state.task_page || 0;
  $('cloud-tasks-body').innerHTML = (state.tasks || []).map(task => {
    const active = ['uploading', 'downloading', 'queued'].includes(task.status);
    const retry = ['paused', 'failed'].includes(task.status);
    return `<tr><td>${cloudName(task.name)}</td><td>${task.direction === 'download' ? '下载' : '上传'}</td>
      <td>${size(task.size)}</td><td><progress max="${task.size || 1}" value="${task.progress || 0}"></progress>
        <small>${size(task.progress || 0)} / ${size(task.size)}</small></td>
      <td>${cloudBadge(task.status)}${task.error ? `<div class="cloud-task-error">${escape(task.error)}</div>` : ''}</td>
      <td>${active || retry ? `<button data-cloud-task="${escape(task.asset_key)}" data-task-action="${active ? 'pause' : 'retry'}">
        ${active ? '暂停' : task.status === 'paused' ? '继续' : '重试'}</button>` : ''}
      ${task.can_isolate ? `<button data-cloud-isolate="${escape(task.file_id)}">隔离恢复</button>` : ''}</td></tr>`;
  }).join('') || '<tr><td colspan="6" class="quiet">暂无上传或下载任务</td></tr>';
  $('cloud-task-prev').disabled = !cloudView.taskPage;
  $('cloud-task-next').disabled = (cloudView.taskPage + 1) * 60 >= (state.task_total || 0);
}

$('cloud-nav').onclick = openCloud;
for (const key of ['disconnect', 'refresh', 'open-drive', 'open-recovery', 'diagnostic']) {
  $('cloud-' + key).onclick = () => cloudCommand(key);
}
$('cloud-connect').onclick = connectCloud;
$('cloud-cancel').onclick = () => cloudView.connecting
  ? cloudCommand('cancel-connect', {oauth_id: cloudView.connectRequest})
  : cloudCommand('cancel');
$('cloud-import').onclick = importCloudClient;
for (const key of ['search', 'game', 'source', 'status']) {
  $('cloud-' + key).oninput = () => { cloudView.page = 0; refreshCloud(); };
}
for (const name of ['assets', 'tasks', 'policy']) {
  $('cloud-tab-' + name).onclick = () => {
    cloudView.tab = name;
    for (const tab of ['assets', 'tasks', 'policy']) {
      $('cloud-tab-' + tab).classList.toggle('active', tab === name);
      $('cloud-view-' + tab).hidden = tab !== name;
    }
  };
}
$('cloud-backup-selected').onclick = () => cloudCommand('prepare', {scope: 'selection', ids: [...cloudView.selected]});
$('cloud-backup-game').onclick = () => cloudCommand('prepare', {scope: 'game', app_id: $('cloud-game').value});
$('cloud-backup-all').onclick = () => cloudCommand('prepare', {scope: 'all'});
$('cloud-backup-metadata').onclick = () => cloudCommand('prepare', {scope: 'metadata'});
$('cloud-backup-database').onclick = () => cloudCommand('prepare', {scope: 'database'});
$('cloud-confirm').onclick = () => cloudCommand('confirm', {token: cloudView.state?.plan?.token});
$('cloud-discard').onclick = () => cloudCommand('discard');
$('cloud-automatic').onchange = event => cloudCommand('policy', {automatic: event.target.checked});
$('cloud-metadata').onchange = event => cloudCommand('policy', {metadata: event.target.checked});
$('cloud-theme').onchange = event => cloudCommand('theme', {light_theme: event.target.value === 'light'});
$('cloud-prev').onclick = () => { --cloudView.page; refreshCloud(); };
$('cloud-next').onclick = () => { ++cloudView.page; refreshCloud(); };
$('cloud-task-prev').onclick = () => { --cloudView.taskPage; refreshCloud(); };
$('cloud-task-next').onclick = () => { ++cloudView.taskPage; refreshCloud(); };
$('cloud-space').addEventListener('click', event => {
  const button = event.target.closest('button');
  if (!button) return;
  const {cloudExpand, cloudUpload, cloudDownload, cloudIsolate, cloudTask, taskAction} = button.dataset;
  if (cloudExpand && cloudView.state) {
    if (cloudView.expanded.has(cloudExpand)) cloudView.expanded.delete(cloudExpand);
    else cloudView.expanded.add(cloudExpand);
    renderCloudAssets(cloudView.state, cloudView.state.connection === 'connected');
  }
  if (cloudUpload) cloudCommand('prepare', {scope: 'selection', ids: [cloudUpload]});
  if (cloudDownload) cloudCommand('download', {id: cloudDownload});
  if (cloudIsolate) cloudCommand('download', {id: cloudIsolate, isolated: true});
  if (cloudTask) cloudCommand(taskAction, {task: cloudTask});
});
$('cloud-assets-body').addEventListener('change', event => {
  const id = event.target.dataset.cloudSelect;
  if (!id || !cloudView.state) return;
  if (event.target.checked) cloudView.selected.add(id);
  else cloudView.selected.delete(id);
  const total = cloudView.state.total || 0;
  $('cloud-asset-page').textContent = `${total} 个结果 · 已选 ${cloudView.selected.size} 个`;
  $('cloud-backup-selected').disabled = cloudView.state.connection !== 'connected' || !cloudView.selected.size;
});
setInterval(refreshCloud, 1000);

