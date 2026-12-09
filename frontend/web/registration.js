/* Unified Add-Mod wizard: inputMode is UI authority; hidden kind/format sync to existing RPCs. */
'use strict';

let contentArchivePaths = [];
let registrationDraft = null;
let registrationContext = null;
let registrationBusy = false;
let registrationTarget = null;
let wizardInputMode = 'folder'; // folder | zip | batch | url | offline | workshop

const WIZARD_MODE_HELP = {
  folder: '选择单个 Mod 文件夹。',
  zip: '选择一个或多个 Mod 压缩包（ZIP / 7z / RAR 等）。',
  batch: '选择包含多个 Mod 子目录的父目录；每个子目录将单独注册。',
  url: '填写来源 URL 或平台 ID，先登记身份；本体可稍后补齐。',
  offline: '选择已保存的 Nexus 离线网页，解析后批量注册。',
  workshop: '扫描本地 Workshop 目录并按原生流程同步已有本体。',
};

const WIZARD_PICK_LABEL = {
  folder: '选择 Mod 文件夹',
  zip: '选择 Mod 压缩包',
  batch: '选择批量父目录',
};

function wizardKindFromMode(mode) {
  if (mode === 'url' || mode === 'offline' || mode === 'workshop') return mode;
  return 'local';
}

function wizardFormatFromMode(mode) {
  if (mode === 'zip') return 'zip';
  if (mode === 'batch') return 'batch';
  return 'folder';
}

function modeFromLegacy(kind, format) {
  if (kind === 'url' || kind === 'offline' || kind === 'workshop') return kind;
  if (format === 'zip') return 'zip';
  if (format === 'batch') return 'batch';
  return 'folder';
}

function setRegistrationStage(stage) {
  // Back-compat: older callers used "preview" for the confirm surface.
  if (stage === 'preview') stage = 'confirm';
  if (!['input', 'review', 'confirm'].includes(stage)) stage = 'input';
  $('registration-dialog').dataset.stage = stage;
  const isOfflineOrWorkshop = wizardInputMode === 'offline' || wizardInputMode === 'workshop';
  $('registration-step-input').hidden = stage !== 'input';
  $('registration-step-review').hidden = stage !== 'review' || isOfflineOrWorkshop;
  $('registration-step-confirm').hidden = stage !== 'confirm' || isOfflineOrWorkshop;
  $('registration-back').hidden = stage === 'input' || isOfflineOrWorkshop || !!registrationTarget;
  if (registrationTarget) {
    // Content-add uses a single confirmation on the input stage.
    $('registration-next').hidden = false;
    $('registration-next').textContent = '确认补齐并识别';
    $('registration-confirm').hidden = true;
    $('import-start').hidden = true;
  } else if (isOfflineOrWorkshop) {
    $('registration-next').hidden = true;
    $('registration-confirm').hidden = true;
  } else if (stage === 'input') {
    $('registration-next').hidden = false;
    $('registration-next').textContent = '下一步：填写信息';
    $('registration-confirm').hidden = true;
  } else if (stage === 'review') {
    $('registration-next').hidden = false;
    $('registration-next').textContent = '下一步：确认预览';
    $('registration-confirm').hidden = true;
  } else {
    $('registration-next').hidden = true;
  }
  for (const el of document.querySelectorAll('#registration-steps-classic [data-registration-step]')) {
    el.setAttribute('aria-current', el.dataset.registrationStep === stage ? 'step' : 'false');
  }
}

function syncModeButtons() {
  for (const button of document.querySelectorAll('#registration-mode-group [data-reg-mode]')) {
    const active = button.dataset.regMode === wizardInputMode;
    button.classList.toggle('is-active', active);
    button.setAttribute('aria-pressed', String(active));
  }
}

function syncPickButton() {
  const pick = $('import-pick');
  if (!pick) return;
  pick.textContent = WIZARD_PICK_LABEL[wizardInputMode] || WIZARD_PICK_LABEL.folder;
}

function syncHiddenPipeline() {
  const kind = wizardKindFromMode(wizardInputMode);
  $('registration-kind').value = kind;
  if (kind === 'local') $('import-kind').value = wizardFormatFromMode(wizardInputMode);
}

function applyModePanels() {
  const mode = wizardInputMode;
  const local = mode === 'folder' || mode === 'zip' || mode === 'batch';
  $('wizard-content-local').hidden = !local || !!registrationTarget;
  $('wizard-content-url').hidden = mode !== 'url' || !!registrationTarget;
  $('registration-offline-fields').hidden = mode !== 'offline' || !!registrationTarget;
  $('workshop-fields').hidden = mode !== 'workshop' || !!registrationTarget;
  $('registration-content-fields').hidden = !registrationTarget;
  $('wizard-mode-card').hidden = !!registrationTarget;
  if ($('registration-mode-help')) {
    $('registration-mode-help').textContent = WIZARD_MODE_HELP[mode] || '';
  }
  syncPickButton();
  // Review field visibility
  const urlMode = mode === 'url';
  $('wizard-platform-label').hidden = urlMode;
  $('wizard-url-platform-label').hidden = !urlMode;
  $('wizard-title-label').hidden = urlMode || mode === 'batch';
  $('wizard-reg-name-label').hidden = !urlMode;
  $('wizard-reg-url-label').hidden = !urlMode;
  updateLocalPlatform();
}

function setWizardInputMode(mode, { clearSource = true } = {}) {
  const allowed = new Set(['folder', 'zip', 'batch', 'url', 'offline', 'workshop']);
  if (!allowed.has(mode)) mode = 'folder';
  // Disable unavailable modes based on current option flags.
  const kindSelect = $('registration-kind');
  if (mode === 'workshop' && kindSelect.querySelector('[value=workshop]')?.disabled) mode = 'folder';
  if ((mode === 'folder' || mode === 'zip' || mode === 'batch') && kindSelect.querySelector('[value=local]')?.disabled) {
    mode = 'url';
  }
  if (mode === 'batch' && $('local-platform').value === 'Steam') mode = 'folder';
  const previous = wizardInputMode;
  wizardInputMode = mode;
  syncHiddenPipeline();
  syncModeButtons();
  if (clearSource && previous !== mode) {
    localArchivePaths = [];
    if ($('import-source')) $('import-source').value = '';
    invalidateRegistration();
  }
  if (mode === 'offline' && typeof resetOfflineGame === 'function') resetOfflineGame();
  if (mode === 'workshop' && typeof resetWorkshopGame === 'function') resetWorkshopGame();
  applyModePanels();
  $('import-source').required = wizardKindFromMode(mode) === 'local' && !registrationTarget;
  $('import-title').required = false;
  if ($('registration-dialog').dataset.stage === 'input') setRegistrationStage('input');
}

function updateRegistrationFields() {
  // Bridge for callers that mutate registration-kind directly (tests / offline result).
  const kind = $('registration-kind').value;
  const format = $('import-kind').value || 'folder';
  wizardInputMode = modeFromLegacy(kind, format);
  registrationDraft = null;
  $('registration-confirm').hidden = true;
  syncModeButtons();
  applyModePanels();
  if (kind === 'offline' && typeof resetOfflineGame === 'function') resetOfflineGame();
  if (kind === 'workshop' && typeof resetWorkshopGame === 'function') resetWorkshopGame();
  $('import-source').required = kind === 'local' && !registrationTarget;
  $('import-title').required = false;
  updateLocalPlatform();
  if (['offline', 'workshop'].includes(kind)) setRegistrationStage('input');
}

function syncBelongingGameField(target = null) {
  const other = $('game').value === '__other__';
  const belongingWrap = $('wizard-belonging');
  if (belongingWrap) belongingWrap.hidden = !other || !!target;
  const legacyField = $('belonging-game-field');
  if (legacyField) legacyField.hidden = true;
  $('belonging-game').required = other && !target;
  if (!other || target) {
    $('belonging-game').value = '';
    return;
  }
  if (typeof fillOtherBelongingSelect === 'function') {
    fillOtherBelongingSelect($('other-belonging-select')?.value || $('belonging-game').value);
  } else {
    const names = [...new Set(S.assets.map(a => a.game_name).filter(Boolean))].sort((a, b) => a.localeCompare(b, 'zh'));
    $('belonging-game-list').replaceChildren(...names.map(n => {
      const o = document.createElement('option');
      o.value = n;
      return o;
    }));
  }
}

function openRegistration(target = null) {
  if (S.readOnly || registrationBusy) return;
  registrationTarget = target;
  registrationDraft = null;
  registrationContext = { game: $('game').value, snapshot: S.snapshot, epoch: S.epoch };
  for (const id of ['registration-url', 'registration-name', 'local-url', 'import-source', 'import-title', 'import-workshop', 'belonging-game']) {
    if ($(id)) $(id).value = '';
  }
  localArchivePaths = [];
  contentArchivePaths = [];
  if ($('content-package-list')) $('content-package-list').textContent = '';
  if ($('registration-content-source')) $('registration-content-source').value = '';
  if ($('local-cover')) $('local-cover').value = '';
  if ($('local-offline')) $('local-offline').value = '';
  if ($('other-selected-list')) {
    $('other-selected-list').hidden = true;
    $('other-selected-list').textContent = '';
  }

  const allowed = S.registrationSources?.[$('game').value] || [];
  const platformMap = { Steam: 'steam', Nexus: 'nexus', 'mod.io': 'modio', GitHub: 'github', Other: 'other' };
  for (const option of $('registration-platform').options) {
    option.disabled = !allowed.includes(platformMap[option.value]);
  }
  $('registration-platform').value = [...$('registration-platform').options].find(o => !o.disabled)?.value || 'Other';
  $('registration-platform').onchange();
  $('registration-kind').querySelector('[value=local]').disabled = !allowed.length;
  for (const option of $('local-platform').options) {
    option.disabled = !allowed.includes(platformMap[option.value]);
  }
  $('local-platform').value = [...$('local-platform').options].find(o => !o.disabled)?.value
    || ($('game').value === '__other__' ? 'Other' : 'Steam');
  $('registration-kind').querySelector('[value=workshop]').disabled =
    !allowed.includes('steam') || $('game').value === '__other__';

  // Disable mode buttons that map to unavailable kinds.
  for (const button of document.querySelectorAll('#registration-mode-group [data-reg-mode]')) {
    const mode = button.dataset.regMode;
    let disabled = false;
    if (mode === 'workshop') disabled = $('registration-kind').querySelector('[value=workshop]').disabled;
    if (mode === 'folder' || mode === 'zip' || mode === 'batch') {
      disabled = $('registration-kind').querySelector('[value=local]').disabled;
    }
    button.disabled = disabled;
  }

  $('registration-heading').textContent = target ? '为同一 Mod 补齐内容' : '添加 Mod';
  $('registration-game').hidden = false;
  $('registration-game').textContent = $('game').selectedOptions[0].text + (target ? ' · ' + target.name : '');
  $('registration-source-note').textContent = $('game').value === '__other__'
    ? '「其它」聚合小众游戏：请指定所属真实游戏；来源平台与游戏分组不是同一概念。'
    : '可手工登记各平台 URL / ID，无需 API Key；Workshop 扫描另按官方游戏身份校验。';
  $('registration-error').textContent = '';
  $('import-start').textContent = target ? '确认补齐并识别' : '预览注册';
  $('import-start').hidden = !target;

  syncBelongingGameField(target);
  if (!target) restoreRegistrationChoices();
  else setWizardInputMode('folder', { clearSource: false });

  if ($('game').value === '__other__' && typeof openOtherRegistration === 'function') {
    openOtherRegistration(target);
  } else if (typeof closeOtherRegistrationMode === 'function') {
    closeOtherRegistrationMode();
  }

  setRegistrationStage('input');
  applyModePanels();
  $('registration-dialog').showModal();
  refreshAcquisition();
}

$('library-add').onclick = $('acquisition-add').onclick = () => openRegistration();

for (const button of document.querySelectorAll('#registration-mode-group [data-reg-mode]')) {
  button.onclick = () => {
    if (registrationBusy || registrationTarget) return;
    setWizardInputMode(button.dataset.regMode);
    rememberRegistrationChoices();
  };
}

$('registration-kind').onchange = () => {
  updateRegistrationFields();
  rememberRegistrationChoices();
};

$('registration-platform').onchange = () => {
  const platform = $('registration-platform').value;
  $('registration-url-label').textContent = platform === 'Steam'
    ? 'Workshop ID / 来源链接'
    : platform === 'Other' ? '来源链接（可选，支持任意网站 URL）' : '来源 URL / ID';
  $('registration-url').placeholder = ({
    Steam: 'Workshop ID 或 Steam 创意工坊链接',
    Nexus: 'https://www.nexusmods.com/游戏/mods/123',
    'mod.io': 'https://mod.io/g/游戏/m/标识',
    GitHub: 'https://github.com/owner/repository',
    Other: 'https://example.com/mod/123（可留空，仅登记名称）',
  })[platform];
  if ($('registration-name')) {
    $('registration-name').placeholder = platform === 'Other'
      ? '填写 Mod 显示名称（无链接时必填）'
      : '留空则按来源规则命名';
  }
  invalidateRegistration();
};

$('registration-close').onclick = () => {
  if (!registrationBusy) $('registration-dialog').close();
};
$('registration-cancel').onclick = () => {
  if (!registrationBusy) $('registration-dialog').close();
};
$('registration-dialog').addEventListener('cancel', e => {
  if (registrationBusy) e.preventDefault();
});
setInterval(() => {
  for (const id of ['library-add', 'acquisition-add']) $(id).disabled = S.readOnly || registrationBusy;
}, 350);

async function registrationOperation(action, args) {
  if (registrationBusy) return;
  registrationBusy = true;
  $('content-cancel').hidden = action !== 'content-add';
  $('import-start').disabled = $('registration-confirm').disabled = $('registration-next').disabled = true;
  $('registration-error').textContent = '正在执行，请等待…';
  const context = registrationContext;
  try {
    const result = await rpc(action, { ...context, ...args }, true);
    if (context.game === $('game').value && context.epoch === S.epoch) {
      $('registration-error').textContent = result.message;
      if (action === 'content-open') {
        $('game-caption').textContent = result.message;
        return result;
      }
      const previousIds = new Set(S.assets.map(a => String(a.internal_id || '')));
      S.pinnedNewIds = registrationNewIds(previousIds, result);
      await load();
      if (context.game !== $('game').value || S.epoch !== context.epoch + 1) return result;
      const asset = S.assets.find(a => a.internal_id === result.internal_id);
      if (asset) {
        showSpace('library');
        if (previousIds.has(String(result.internal_id || ''))) await inspect(asset);
      }
      $('registration-dialog').close();
      $('acquisition-message').textContent = result.message;
      $('game-caption').textContent = result.message;
    }
    return result;
  } catch (error) {
    if (context.game === $('game').value) {
      $('registration-error').textContent = '操作失败：' + error.message;
      $('game-caption').textContent = '操作失败：' + error.message;
    }
  } finally {
    $('content-cancel').hidden = true;
    registrationBusy = false;
    for (const id of ['library-add', 'acquisition-add']) $(id).disabled = S.readOnly;
    $('import-start').disabled = $('registration-confirm').disabled = $('registration-next').disabled = false;
    await refreshAcquisition();
  }
}

function buildRegistrationArgs() {
  syncHiddenPipeline();
  const context = registrationContext;
  const belonging = ($('other-belonging-select')?.value || $('belonging-game').value || '').trim();
  if ($('other-belonging-select') && belonging) $('belonging-game').value = belonging;
  const kind = $('registration-kind').value;
  return {
    ...context,
    belonging_game: belonging,
    kind,
    platform: kind === 'local' ? $('local-platform').value : $('registration-platform').value,
    url: kind === 'local' ? $('local-url').value : $('registration-url').value,
    title: kind === 'local'
      ? ($('import-kind').value === 'batch' ? '' : $('import-title').value)
      : (kind === 'offline' ? '' : $('registration-name').value),
    source: kind === 'offline' ? $('registration-offline').value : $('import-source').value,
    format: $('import-kind').value,
    ...(kind === 'local' ? {
      cover_source: $('local-cover').value,
      offline_html_path: $('local-offline').value,
    } : {}),
    ...(kind === 'local' && $('import-kind').value === 'zip' && localArchivePaths.length
      ? { archive_paths: localArchivePaths }
      : {}),
    workshop_id: $('import-workshop').value,
  };
}

function validateInputStage() {
  const mode = wizardInputMode;
  if ($('game').value === '__other__' && !registrationTarget) {
    const belonging = ($('other-belonging-select')?.value || $('belonging-game').value || '').trim();
    if (!belonging) throw Error('在「其它」中注册时必须选择或新建所属游戏');
    $('belonging-game').value = belonging;
  }
  if (mode === 'folder' || mode === 'zip' || mode === 'batch') {
    if (!$('import-source').value.trim()) {
      throw Error(mode === 'zip' ? '请先选择 Mod 压缩包' : mode === 'batch' ? '请先选择批量父目录' : '请先选择 Mod 文件夹');
    }
  }
  if (mode === 'url') {
    // URL/name collected on review step; input step only selects mode.
  }
  if (mode === 'offline' || mode === 'workshop') {
    throw Error('当前方式请在本页完成解析或扫描，无需进入下一步');
  }
}

function validateReviewStage(args) {
  if (args.kind === 'url') {
    const platform = args.platform;
    const hasUrl = Boolean(String(args.url || '').trim());
    const hasTitle = Boolean(String(args.title || '').trim());
    if (platform === 'Other') {
      if (!hasUrl && !hasTitle) {
        throw Error('使用 Other 来源时，请至少填写 Mod 显示名称或来源链接');
      }
    } else if (!hasUrl) {
      throw Error('请填写来源 URL 或平台 ID');
    }
  }
  if (args.kind === 'local' && args.platform === 'Steam' && !String(args.workshop_id || '').trim() && !String(args.url || '').trim()) {
    // Steam local may rely on folder/workshop id; keep required flag behavior.
    if ($('import-workshop').required && !args.workshop_id) throw Error('Steam 来源需要填写 Workshop ID');
  }
}

const WIZARD_MODE_LABEL = {
  folder: 'Mod 文件夹',
  zip: 'Mod 压缩包',
  batch: '批量目录导入',
  url: '来源 URL 登记',
  offline: '离线网页解析',
  workshop: 'Workshop 同步',
};

function renderRegistrationPreview(preview, args, belonging) {
  const isOther = registrationContext.game === '__other__';
  const gameLabel = isOther
    ? (belonging + '（其它）')
    : $('game').selectedOptions[0].text;
  const root = String(S.archiveRoot || acquisitionData?.archive_root || '').replace(/[\\/]+$/, '');
  const archiveTarget = root
    ? (isOther && typeof otherGameFolderName === 'function'
      ? `${root}\\${otherGameFolderName(belonging)}`
      : root)
    : '当前未配置可写归档根目录';
  const actualUrl = String(preview.source_url || args.url || '').trim();
  const modeLabel = WIZARD_MODE_LABEL[wizardInputMode] || wizardInputMode;
  const platformLabel = preview.platform === 'Other'
    ? 'Other（其他网站 / 无特定平台）'
    : preview.platform;
  $('registration-preview').innerHTML = `<h3>确认注册与归档</h3><dl class="facts">`
    + `<dt>目标游戏</dt><dd>${escape(gameLabel)}</dd>`
    + `<dt>来源平台</dt><dd>${escape(platformLabel)} · ${escape(preview.external_id || '注册时分配本地身份')}</dd>`
    + `<dt>来源链接</dt><dd>${escape(actualUrl || '未填写（仅登记本地身份）')}</dd>`
    + `<dt>Mod 名称</dt><dd>${escape(preview.title || '由原来源规则自动命名')}</dd>`
    + `<dt>导入方式</dt><dd>${escape(modeLabel)}</dd>`
    + `<dt>资源状态</dt><dd>${preview.has_content ? '有本地内容' : '无本体 · 待补齐内容'}</dd>`
    + `<dt>目标归档路径</dt><dd>${escape(archiveTarget)}</dd>`
    + `<dt>封面</dt><dd>${escape(preview.attachments?.cover_source || '未选择；不会覆盖已有对象的用户封面')}</dd>`
    + `<dt>附加离线网页</dt><dd>${escape(preview.attachments?.offline_html_path || '未选择')}</dd>`
    + `<dt>重复检查</dt><dd>${preview.duplicate ? '已有对象：仅关联，不覆盖' : '未发现重复对象'}</dd></dl>`
    + `<p>${escape(preview.operation)}</p>`
    + (preview.identity_confirmation?.required
      ? `<p role="alert">${escape(preview.identity_confirmation.message)} 目标：${escape($('registration-game').textContent)}</p>`
      : '')
    + `<p class="quiet">${escape(preview.metadata_note)}</p>`
    + `<div class="registration-description">${escape(preview.description || '未获取来源描述；不会伪造元数据。')}</div>`
    + (preview.batch_candidates?.length
      ? `<h3>发现 ${preview.batch_candidates.length} 个子目录</h3><div class="org-list">${preview.batch_candidates.slice(0, 100).map(p => `<p>${escape(p.name)}</p>`).join('')}${preview.batch_candidates.length > 100 ? '<p>其余项目将在原 Worker 中继续处理，任务列表提供逐项结果。</p>' : ''}</div>`
      : '');
  $('registration-confirm').hidden = false;
  $('registration-confirm').textContent = preview.duplicate
    ? '查看已有 Mod'
    : preview.identity_confirmation?.required
      ? '确认来源归属并注册'
      : '确认注册';
}

async function runRegistrationPreview() {
  registrationDraft = null;
  $('registration-confirm').hidden = true;
  const context = registrationContext;
  const args = buildRegistrationArgs();
  validateReviewStage(args);
  registrationBusy = true;
  $('registration-next').disabled = $('import-start').disabled = true;
  $('registration-error').textContent = '正在读取输入并核对重复对象…';
  try {
    if (context.game === '__other__' && !args.belonging_game) {
      throw Error('在「其它」中注册时必须填写所属游戏名称');
    }
    const preview = await rpc('registration-preview', args);
    if (context.game !== $('game').value || context.epoch !== S.epoch) {
      throw Error('游戏已变化，请重新打开添加流程');
    }
    registrationDraft = { preview, args };
    setRegistrationStage('confirm');
    renderRegistrationPreview(preview, args, args.belonging_game);
    $('registration-error').textContent = '';
  } catch (error) {
    $('registration-error').textContent = '预览失败：' + error.message;
    $('acquisition-message').textContent = '操作失败：' + error.message;
  } finally {
    $('content-cancel').hidden = true;
    registrationBusy = false;
    for (const id of ['library-add', 'acquisition-add']) $(id).disabled = S.readOnly;
    $('registration-next').disabled = $('import-start').disabled = false;
  }
}

$('registration-next').onclick = async () => {
  if (registrationBusy || S.readOnly) return;
  if (registrationTarget) {
    return registrationOperation('content-add', {
      token: registrationTarget.token,
      internal_id: registrationTarget.internal_id,
      source: $('registration-content-source').value,
      archive_paths: contentArchivePaths,
    });
  }
  const stage = $('registration-dialog').dataset.stage || 'input';
  try {
    if (stage === 'input') {
      validateInputStage();
      applyModePanels();
      if ($('game').value === '__other__' && typeof fillOtherBelongingSelect === 'function') {
        fillOtherBelongingSelect($('other-belonging-select')?.value || '');
      } else if (acquisitionData?.archive_root) {
        $('wizard-archive-note').textContent = '默认归档到：' + acquisitionData.archive_root;
      } else {
        $('wizard-archive-note').textContent = '当前为只读或未配置归档根目录；确认前请检查应用设置。';
      }
      setRegistrationStage('review');
      $('registration-error').textContent = '';
      return;
    }
    if (stage === 'review') {
      await runRegistrationPreview();
    }
  } catch (error) {
    $('registration-error').textContent = error.message;
  }
};

$('registration-back').onclick = () => {
  if (registrationBusy) return;
  const stage = $('registration-dialog').dataset.stage || 'input';
  invalidateRegistration();
  if (stage === 'confirm') setRegistrationStage('review');
  else {
    setRegistrationStage('input');
    if (typeof restoreOtherInputStage === 'function') restoreOtherInputStage();
  }
};

$('import-form').onsubmit = async event => {
  event.preventDefault();
  if (registrationBusy || S.readOnly) return;
  if ($('registration-kind').value === 'workshop') return scanWorkshop();
  if ($('registration-kind').value === 'offline') return parseOfflinePages();
  if (registrationTarget) {
    return registrationOperation('content-add', {
      token: registrationTarget.token,
      internal_id: registrationTarget.internal_id,
      source: $('registration-content-source').value,
      archive_paths: contentArchivePaths,
    });
  }
  // Prefer explicit next-button flow; keep submit as preview shortcut from review/confirm.
  const stage = $('registration-dialog').dataset.stage || 'input';
  if (stage === 'input') return $('registration-next').onclick();
  if (stage === 'review') return runRegistrationPreview();
};

$('registration-confirm').onclick = () => {
  if (!registrationDraft || registrationBusy) return;
  const { preview, args } = registrationDraft;
  registrationOperation(
    args.kind === 'local'
      ? (args.format === 'zip' ? 'import-zip' : 'import-folder')
      : 'registration-save',
    args.kind === 'local'
      ? {
        source: args.source,
        title: args.title,
        batch_directory: args.format === 'batch',
        workshop_id: args.workshop_id,
        platform: args.platform,
        url: args.url,
        archive_paths: args.archive_paths,
        cover_source: args.cover_source,
        offline_html_path: args.offline_html_path,
        belonging_game: args.belonging_game,
        mod_version: args.mod_version,
        type_id: args.type_id,
        registration_draft: preview.draft,
        confirm_nexus_identity: true,
      }
      : {
        draft: preview.draft,
        title: preview.title,
        belonging_game: args.belonging_game,
        confirm_nexus_identity: true,
      },
  );
};

async function registrationAssetAction(action) {
  const asset = S.current;
  if (!asset) return;
  if (action === 'content-add') return openRegistration(asset);
  registrationContext = { game: $('game').value, snapshot: S.snapshot, epoch: S.epoch };
  return registrationOperation(action, { token: asset.token, internal_id: asset.internal_id });
}

const cloudDropGrid = $('grid');
cloudDropGrid.addEventListener('dragover', event => {
  if (!S.readOnly && window.chrome?.webview && event.target.closest('.card') &&
      Array.from(event.dataTransfer.types).includes('Files')) {
    event.preventDefault();
    event.dataTransfer.dropEffect = 'copy';
  }
});
cloudDropGrid.addEventListener('drop', event => {
  const target = event.target.closest('.card');
  if (S.readOnly || !window.chrome?.webview || !target || !event.dataTransfer.files.length) return;
  event.preventDefault();
  const [file] = event.dataTransfer.files;
  const asset = S.assets.find(row => row.token === target.dataset.token);
  if (!asset || event.dataTransfer.files.length !== 1 || !/\.zip$/i.test(file.name)) {
    $('game-caption').textContent = '请选择一个 ZIP 文件来替换当前 Mod 的云端资产';
    return;
  }
  if (registrationBusy || !window.confirm(`替换当前 Mod 的云端资产？\n${asset.name} ← ${file.name}`)) return;
  registrationContext = { game: $('game').value, snapshot: S.snapshot, epoch: S.epoch };
  window.__smmZipDrop = file;
  void registrationOperation('cloud-replace-zip', { token: asset.token, internal_id: asset.internal_id, dropFile: true });
});

$('import-form').addEventListener('input', () => {
  if (($('registration-dialog').dataset.stage || '') === 'confirm') {
    registrationDraft = null;
    $('registration-confirm').hidden = true;
  }
});

for (const [id, action] of [['content-pick-folder', 'pick-import-folder'], ['content-pick-zip', 'pick-import-zip']]) {
  $(id).onclick = async () => {
    $(id).disabled = true;
    try {
      const result = await rpc(action, { ...registrationContext, multiple: action === 'pick-import-zip', completion: true }, true);
      if (!result.cancelled) {
        contentArchivePaths = action === 'pick-import-zip' ? result.sources : [];
        $('registration-content-source').value = result.source;
        $('content-package-list').textContent = contentArchivePaths.length
          ? `${contentArchivePaths.length} 个包：${contentArchivePaths.map(p => p.split(/[\\/]/).pop()).join('、')}`
          : '已选择单个目录';
      }
    } catch (error) {
      $('registration-error').textContent = error.message;
    } finally {
      $(id).disabled = false;
    }
  };
}

function updateLocalPlatform() {
  const steam = $('local-platform').value === 'Steam';
  const batchOpt = $('import-kind').querySelector('[value=batch]');
  if (batchOpt) batchOpt.disabled = steam;
  if (steam && $('import-kind').value === 'batch') {
    $('import-kind').value = 'folder';
    if (wizardInputMode === 'batch') wizardInputMode = 'folder';
  }
  const batch = wizardInputMode === 'batch' || $('import-kind').value === 'batch';
  $('wizard-title-label').hidden = batch || wizardInputMode === 'url';
  $('import-title').required = false;
  $('wizard-workshop-label').hidden = !steam || wizardInputMode === 'url';
  $('import-workshop').required = $('registration-kind').value === 'local' && steam;
  $('local-url-label').hidden = steam || batch || wizardInputMode === 'url';
  $('local-attachments').hidden = batch || wizardInputMode === 'url';
  $('local-offline-label').hidden = $('local-platform').value !== 'Nexus';
  // Mode button for batch when Steam
  const batchBtn = document.querySelector('#registration-mode-group [data-reg-mode="batch"]');
  if (batchBtn) batchBtn.disabled = steam || $('registration-kind').querySelector('[value=local]')?.disabled;
  if (batch) {
    $('local-cover').value = '';
    $('local-offline').value = '';
  } else if ($('local-platform').value !== 'Nexus') {
    $('local-offline').value = '';
  }
  syncModeButtons();
  syncPickButton();
}
$('local-platform').onchange = () => {
  updateLocalPlatform();
  rememberRegistrationChoices();
  invalidateRegistration();
};

function invalidateRegistration() {
  registrationDraft = null;
  $('registration-confirm').hidden = true;
}

$('local-attachments').addEventListener('click', async e => {
  const pick = e.target.closest('[data-local-attachment]');
  const clear = e.target.closest('[data-clear-attachment]');
  if (clear) {
    $('local-' + clear.dataset.clearAttachment).value = '';
    invalidateRegistration();
    return;
  }
  if (!pick) return;
  pick.disabled = true;
  invalidateRegistration();
  try {
    const result = await rpc('pick-import-' + pick.dataset.localAttachment, registrationContext, true);
    if (!result.cancelled) $('local-' + pick.dataset.localAttachment).value = result.source;
  } catch (error) {
    $('registration-error').textContent = error.message;
  } finally {
    pick.disabled = false;
  }
});

$('content-cancel').onclick = async () => {
  try {
    const result = await rpc('content-cancel', {
      ...registrationContext,
      token: registrationTarget.token,
      internal_id: registrationTarget.internal_id,
    }, true);
    $('registration-error').textContent = result.message;
  } catch (error) {
    $('registration-error').textContent = error.message;
  }
};

$('registration-content-source').oninput = () => {
  contentArchivePaths = [];
  $('content-package-list').textContent = '使用手动路径；多包请重新选择';
};

function registrationChoices() {
  return {
    kind: $('registration-kind').value,
    platform: $('registration-kind').value === 'offline' ? 'Nexus' : $('registration-platform').value,
    localPlatform: $('local-platform').value,
    importKind: $('import-kind').value,
    inputMode: wizardInputMode,
  };
}

function restoreRegistrationChoices() {
  const saved = S.registrationPreferences?.[$('game').value] || {};
  const restore = (id, value) => {
    const option = [...$(id).options].find(o => o.value === value && !o.disabled);
    if (option) $(id).value = option.value;
  };
  restore('registration-platform', saved.platform);
  $('registration-platform').onchange();
  restore('local-platform', saved.localPlatform);
  const mode = saved.inputMode || modeFromLegacy(
    saved.kind === 'offline' && $('registration-platform').querySelector('[value=Nexus]')?.disabled ? 'url' : (saved.kind || 'local'),
    saved.importKind || 'folder',
  );
  setWizardInputMode(mode, { clearSource: false });
}

function rememberRegistrationChoices() {
  if (registrationTarget || registrationBusy || S.readOnly) return;
  const game = $('game').value;
  const choices = registrationChoices();
  S.registrationPreferences ||= {};
  S.registrationPreferences[game] = choices;
  if (typeof bridge?.remember_registration === 'function') {
    bridge.remember_registration(game, JSON.stringify(choices));
  }
}

for (const id of ['registration-kind', 'registration-platform', 'local-platform', 'import-kind']) {
  $(id).addEventListener('change', rememberRegistrationChoices);
}

// Keep acquisition pick handler, but ensure label stays in sync when import-kind changes externally.
$('import-kind').addEventListener('change', () => {
  wizardInputMode = modeFromLegacy($('registration-kind').value, $('import-kind').value);
  syncModeButtons();
  syncPickButton();
  applyModePanels();
});
