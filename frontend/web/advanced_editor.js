const advancedEditorControlIds = {
  platform: 'edit-platform', source_url: 'edit-source-url',
  custom_deploy_path: 'edit-custom-path', game_version: 'edit-game-version',
};

function updateEditorSourceHelp() {
  const help = $('edit-source-help');
  const isOther = $('edit-platform').value === 'other';
  help.hidden = !isOther;
  help.textContent = !isOther ? '' : $('edit-source-url').value.trim()
    ? '此 Mod 关联其他网站的来源链接。'
    : '链接可留空。纯本地文件可使用此来源。';
}

function updateEditorDeploySummary() {
  $('edit-deploy-summary').textContent = $('edit-custom-path').value ? '自定义目录' : '使用游戏部署策略';
  $('edit-custom-path').title = $('edit-custom-path').value;
}

function loadAdvancedEditor() {
  const advanced = S.details.advanced || {};
  const platform = String(advanced.platform || '').toLowerCase().replace('mod.io', 'modio');
  const allowed = S.registrationSources?.[editingAsset.game] || [];
  const otherLabel = $('local-platform').querySelector('option[value="Other"]').textContent;
  const labels = {steam: 'Steam', nexus: 'Nexus Mods', github: 'GitHub', modio: 'mod.io', other: otherLabel};
  const platforms = [...new Set([platform, ...allowed])];
  $('edit-platform').replaceChildren(...platforms.map(value => new Option(labels[value] || value || '未设置', value)));
  $('edit-platform').value = platform;
  const badge = $('edit-platform-badge');
  if (badge) {
    badge.textContent = labels[platform] || platform || '';
    badge.hidden = !badge.textContent;
  }
  $('edit-source-url').value = advanced.source_url || '';
  $('edit-custom-path').value = advanced.custom_deploy_path || '';
  $('edit-game-version-label').hidden = !advanced.witcher3;
  $('edit-game-version').value = advanced.game_version || 'next_gen';
  $('edit-advanced').open = false;
  editingAsset.advanced = Object.fromEntries(Object.entries(advancedEditorControlIds)
    .filter(([key]) => key !== 'game_version' || advanced.witcher3)
    .map(([key, id]) => [key, $(id).value]));
  updateEditorSourceHelp();
  updateEditorDeploySummary();
}

function advancedEditorValues() {
  const fields = {};
  for (const [key, baseline] of Object.entries(editingAsset.advanced)) {
    const value = $(advancedEditorControlIds[key]).value;
    if (value !== baseline) fields[key] = value;
  }
  return fields;
}

$('edit-platform').addEventListener('change', updateEditorSourceHelp);
$('edit-source-url').addEventListener('input', updateEditorSourceHelp);
$('edit-custom-pick').onclick = async () => {
  const target = editingAsset;
  if (!target || S.busy || target.picking) return;
  target.picking = true;
  showEditorError();
  updateEditorState();
  try {
    const {game, snapshot, asset} = target;
    const result = await rpc('custom-deploy-pick', {game, snapshot, token: asset.token, internal_id: asset.internal_id}, true);
    if (editingAsset === target && !result.cancelled) $('edit-custom-path').value = result.path;
  } catch (error) {
    if (editingAsset === target) showEditorError(error.message);
  } finally {
    if (editingAsset === target && $('editor').open) {
      target.picking = false;
      updateEditorDeploySummary();
      updateEditorState();
      $('edit-custom-pick').focus({preventScroll: true});
    }
  }
};
$('edit-custom-clear').onclick = () => {
  $('edit-custom-path').value = '';
  updateEditorDeploySummary();
  updateEditorState();
  $('edit-custom-pick').focus({preventScroll: true});
};
