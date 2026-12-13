let settingsContext = null;
let settingsWritable = false;

function showSettingsTab(name) {
  document.querySelectorAll('[data-settings-tab]').forEach(button => {
    button.classList.toggle('is-active', button.dataset.settingsTab === name);
  });
  document.querySelectorAll('[data-settings-panel]').forEach(panel => {
    panel.hidden = panel.dataset.settingsPanel !== name;
  });
}

function paintMetadataStatus(data) {
  const node = $('metadata-sync-status');
  if (node) {
    node.classList.remove('sync-warn');
    if (!data || !data.connected) {
      node.textContent = '';
    } else if (data.state === 'error' || data.failed) {
      node.textContent = '· 云端同步异常';
      node.classList.add('sync-warn');
    } else if (data.paused || data.state === 'paused') {
      node.textContent = '· 云端同步已暂停';
    } else if (data.pending > 0) {
      node.textContent = '· 元数据同步中 (剩余 ' + data.pending + ' 项)';
    } else if (data.last_sync) {
      node.textContent = '· 云端已同步 ' + String(data.last_sync).slice(11, 16);
    } else {
      node.textContent = '· 云端待同步';
    }
  }
  if (!$('app-settings-dialog') || !$('app-settings-dialog').open) return;
  const account = $('settings-sync-account');
  if (account) account.textContent = data.connected ? (data.account || 'Google Drive') + ' · 已连接' : '未连接';
  const vault = $('settings-sync-vault');
  if (vault) vault.textContent = data.vault || 'SMM_Metadata_Vault';
  const structured = $('settings-sync-structured');
  if (structured) structured.textContent = (data.games || 0) + ' 游戏 · ' + (data.mods || 0) + ' Mod · ' + (data.profiles || 0) + ' 快照';
  const blobs = $('settings-sync-blob-count');
  if (blobs) blobs.textContent = String(data.blobs || 0);
  const last = $('settings-sync-last');
  if (last) last.textContent = data.last_sync ? String(data.last_sync).replace('T', ' ').slice(0, 16) + (data.state === 'syncing' ? ' · 增量同步中' : ' · 空闲') : '尚未同步';
  const total = Number(data.progress_total || 0);
  const done = Number(data.progress_done || 0);
  const pct = total ? Math.max(0, Math.min(100, Math.round(done / total * 100))) : (data.pending ? 0 : 100);
  const bar = $('settings-sync-bar');
  if (bar) bar.style.width = pct + '%';
  const progress = $('settings-sync-progress-text');
  if (progress) progress.textContent = '已完成 ' + done + '/' + total + ' · 待发送 ' + (data.pending || 0) + ' · 失败重试 ' + (data.failed || 0);
  const summary = formatVerify(data.verify, data.pending);
  const verify = $('settings-sync-verify');
  if (verify && verify.tagName !== 'BUTTON') {
    verify.textContent = summary || data.message || '尚未核对';
    verify.classList.toggle('is-complete', summary.indexOf('核对通过：') === 0);
  }
  const logLines = (data.log || []).map(line => String(line));
  if (summary && !logLines.some(line => line.indexOf(summary) !== -1)) logLines.push(summary);
  const log = $('settings-sync-log');
  if (log && log.tagName !== 'BUTTON') log.textContent = logLines.join('\n') || '同步日志会显示在这里。';
  const pause = $('settings-sync-pause');
  if (pause) {
    pause.dataset.paused = data.paused ? '1' : '0';
    pause.textContent = data.paused ? '继续同步' : '暂停同步';
  }
  const developer = $('settings-sync-developer');
  if (developer) developer.textContent = data.connected
    ? '状态 ' + (data.state || 'idle') + (data.message ? ' · ' + data.message : '')
    : '未连接 Google Drive。编辑仍只写本地数据库。';
  if (data.flags) {
    $('settings-sync-metadata').checked = !!data.flags.metadata;
    $('settings-sync-blobs').checked = !!data.flags.blobs;
    $('settings-sync-tombstone').checked = !!data.flags.tombstone;
  }
  const locked = !settingsWritable || !data.connected;
  ['settings-sync-verify-btn', 'settings-sync-now', 'settings-sync-pull', 'settings-sync-refresh', 'settings-sync-pause'].forEach(id => {
    if ($(id)) $(id).disabled = locked;
  });
}

async function refreshMetadataStatus() {
  if (!bridge || S.readOnly) return;
  try {
    paintMetadataStatus(await rpc('metadata-sync'));
  } catch (error) {
    /* The footer stays quiet when the status read is unavailable. */
  }
}

async function openAppSettings(tab) {
  settingsContext = {game: $('game').value, snapshot: S.snapshot};
  const data = await rpc('app-settings');
  $('settings-library').value = data.library;
  $('settings-proxy-mode').value = data.proxy_mode;
  $('settings-proxy-url').value = data.proxy_url;
  $('settings-cookie').value = '';
  $('settings-clear-cookie').checked = false;
  $('settings-credentials').textContent = data.has_cookie ? '已保存 Steam Cookie；留空保留现有值。' : '未配置 Steam Cookie；公开来源不要求填写。';
  settingsWritable = !!data.writable;
  $('settings-save').disabled = !settingsWritable;
  $('settings-error').textContent = '';
  showSettingsTab(tab || 'general');
  $('app-settings-dialog').showModal();
  await refreshMetadataStatus();
}

$('app-settings').onclick = async () => {
  try {
    await openAppSettings('general');
  } catch (error) {
    $('results').hidden = false;
    $('results').textContent = error.message;
  }
};
$('metadata-sync-status').onclick = async () => {
  try {
    await openAppSettings('cloud');
  } catch (error) {
    $('results').hidden = false;
    $('results').textContent = error.message;
  }
};
document.querySelectorAll('[data-settings-tab]').forEach(button => {
  button.onclick = () => showSettingsTab(button.dataset.settingsTab);
});
$('app-settings-close').onclick = () => $('app-settings-dialog').close();
function formatVerify(verify, livePending) {
  if (!verify || !verify.finished_at) return '';
  const queued = Number(verify.pending_unsent || 0);
  const pending = Math.max(queued, Number(livePending || 0));
  const missingDocs = Number(verify.missing_count || 0);
  const missingBlobs = Number(verify.hash_missing_count || 0);
  if (missingDocs === 0 && missingBlobs === 0) {
    if (pending <= 0) {
      return '核对通过：全库结构化元数据与 ' + Number(verify.blob_count || 0) + ' 个 Blob 完整无缺失';
    }
    return '已上云数据完整（零缺失）· 另有 ' + pending + ' 项校准任务正在同步中';
  }
  const loss = '核对未通过：已上云项缺失 ' + missingDocs + '，Blob 缺失 ' + missingBlobs;
  return pending > 0 ? loss + ' · 另有 ' + pending + ' 项待发送（未计入缺失）' : loss;
}
function writeSyncLog(text) {
  const log = $('settings-sync-log');
  if (log && log.tagName !== 'BUTTON') log.textContent = text;
}
async function queueMetadata(op) {
  writeSyncLog('正在排队…');
  const data = await rpc('metadata-sync', {op}, true);
  paintMetadataStatus(data);
}
$('settings-sync-verify-btn').onclick = () => queueMetadata('verify').catch(error => {
  writeSyncLog(error.message);
});
$('settings-sync-now').onclick = () => queueMetadata('sync').catch(error => {
  writeSyncLog(error.message);
});
$('settings-sync-pull').onclick = () => queueMetadata('pull').catch(error => {
  writeSyncLog(error.message);
});
$('settings-sync-pause').onclick = () => {
  const op = $('settings-sync-pause').dataset.paused === '1' ? 'resume' : 'pause';
  queueMetadata(op).catch(error => writeSyncLog(error.message));
};
$('settings-sync-refresh').onclick = () => queueMetadata('log').catch(error => {
  writeSyncLog(error.message);
});
['settings-sync-metadata', 'settings-sync-blobs', 'settings-sync-tombstone'].forEach(id => {
  $(id).onchange = async () => {
    try {
      const data = await rpc('metadata-sync', {
        op: 'flags',
        flags: {
          metadata: $('settings-sync-metadata').checked,
          blobs: $('settings-sync-blobs').checked,
          tombstone: $('settings-sync-tombstone').checked,
        },
      }, true);
      paintMetadataStatus(data);
    } catch (error) {
      $('settings-error').textContent = error.message;
    }
  };
});
$('app-settings-form').onsubmit = async event => {
  event.preventDefault();
  $('settings-save').disabled = true;
  try {
    const args = {...settingsContext, proxy_mode: $('settings-proxy-mode').value, proxy_url: $('settings-proxy-url').value};
    if ($('settings-clear-cookie').checked) args.steam_cookie = '';
    else if ($('settings-cookie').value) args.steam_cookie = $('settings-cookie').value;
    const data = await rpc('settings-save', args, true);
    $('settings-error').textContent = data.message;
    $('settings-cookie').value = '';
  } catch (error) {
    $('settings-error').textContent = '保存失败：' + error.message;
  } finally {
    $('settings-save').disabled = S.readOnly;
  }
};
