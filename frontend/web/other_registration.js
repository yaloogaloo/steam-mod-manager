/* 「其它」分组：仅叠加所属游戏约束，复用通用注册向导。 */
'use strict';

let otherCustomGames = [];

function isOtherRegistration() {
  return $('game').value === '__other__';
}

function otherArchiveRoot() {
  return String(S.archiveRoot || acquisitionData?.archive_root || '').replace(/[\\/]+$/, '');
}

function otherGameFolderName(name) {
  return String(name || '').trim().replace(/[<>:"/\\|?*]+/g, '_').replace(/\s+/g, ' ').trim() || '未命名游戏';
}

function fillOtherBelongingSelect(selectedName = '') {
  const select = $('other-belonging-select');
  if (!select) return;
  const names = [...new Set([
    ...otherCustomGames.map(g => g.name),
    ...(S.customGames || []).map(g => g.name),
    ...S.assets.map(a => a.game_name).filter(Boolean),
  ])].sort((a, b) => a.localeCompare(b, 'zh'));
  select.replaceChildren(new Option('请选择所属游戏', ''));
  for (const name of names) select.append(new Option(name, name));
  if (selectedName && [...select.options].some(o => o.value === selectedName)) {
    select.value = selectedName;
  }
  $('belonging-game').value = select.value || '';
  if ($('wizard-archive-note') && otherArchiveRoot()) {
    const game = select.value;
    $('wizard-archive-note').textContent = game
      ? `默认归档到：${otherArchiveRoot()}\\${otherGameFolderName(game)}`
      : `归档根目录：${otherArchiveRoot()}（请先选择所属游戏）`;
  }
}

function loadOtherCustomGames() {
  otherCustomGames = (S.customGames || []).slice();
  fillOtherBelongingSelect($('other-belonging-select')?.value || '');
}

function openOtherRegistration(target = null) {
  $('registration-dialog').dataset.mode = 'other';
  $('registration-heading').textContent = target ? '为同一 Mod 补齐内容' : '添加 Mod（其它）';
  if ($('registration-subtitle')) {
    $('registration-subtitle').hidden = !!target;
    $('registration-subtitle').textContent = '「其它」分组：先指定所属真实游戏，再选择导入方式。';
  }
  $('registration-game').hidden = true;
  if ($('wizard-belonging')) $('wizard-belonging').hidden = !!target;
  if ($('belonging-game-field')) $('belonging-game-field').hidden = true;
  closeOtherCreateInline({ restoreFocus: false });
  const saved = S.registrationPreferences?.['__other__'] || {};
  if (!saved.localPlatform) {
    $('local-platform').value = 'Other';
    if (typeof updateLocalPlatform === 'function') updateLocalPlatform();
  }
  loadOtherCustomGames();
  refreshAcquisition().then(() => {
    S.archiveRoot = acquisitionData?.archive_root || S.archiveRoot || '';
    fillOtherBelongingSelect($('other-belonging-select')?.value || '');
  }).catch(() => fillOtherBelongingSelect($('other-belonging-select')?.value || ''));
}

function closeOtherRegistrationMode() {
  if (!$('registration-dialog')) return;
  $('registration-dialog').dataset.mode = '';
  if ($('registration-subtitle')) $('registration-subtitle').hidden = true;
  if ($('registration-game')) $('registration-game').hidden = false;
  if ($('wizard-belonging')) $('wizard-belonging').hidden = true;
}

function restoreOtherInputStage() {
  if (!isOtherRegistration() || registrationTarget) return;
  if ($('wizard-belonging')) $('wizard-belonging').hidden = false;
}

function setOtherCreateError(message = '') {
  const err = $('other-create-error');
  if (!err) return;
  err.textContent = message;
  err.hidden = !message;
}

function openOtherCreateInline() {
  const panel = $('other-create-inline');
  if (!panel) return;
  panel.hidden = false;
  setOtherCreateError('');
  const input = $('other-create-name');
  if (input) {
    input.value = '';
    input.focus();
  }
}

function closeOtherCreateInline({ restoreFocus = true } = {}) {
  const panel = $('other-create-inline');
  if (!panel) return;
  panel.hidden = true;
  setOtherCreateError('');
  if ($('other-create-name')) $('other-create-name').value = '';
  if (restoreFocus && $('other-create-game') && !$('other-create-game').hidden) {
    $('other-create-game').focus();
  }
}

function normalizeOtherGameKey(name) {
  return String(name || '').trim().replace(/\s+/g, ' ').toLowerCase();
}

function existingOtherGameNames() {
  return [
    ...otherCustomGames.map(g => g.name),
    ...(S.customGames || []).map(g => g.name),
    ...S.assets.map(a => a.game_name).filter(Boolean),
  ];
}

async function submitOtherCreateInline() {
  const input = $('other-create-name');
  const submitBtn = $('other-create-submit');
  const cancelBtn = $('other-create-cancel');
  if (!input || !submitBtn) return;
  const trimmed = input.value.trim().replace(/\s+/g, ' ');
  if (!trimmed) {
    setOtherCreateError('请输入所属游戏名称');
    input.focus();
    return;
  }
  if (trimmed.length > 200 || /[\x00-\x1f]/.test(trimmed)) {
    setOtherCreateError('游戏名称最多 200 个字符，且不能包含控制字符');
    input.focus();
    return;
  }
  const key = normalizeOtherGameKey(trimmed);
  const clash = existingOtherGameNames().find(n => normalizeOtherGameKey(n) === key);
  if (clash) {
    setOtherCreateError(`已存在同名所属游戏「${clash}」，请直接选择或换一个名称`);
    input.focus();
    return;
  }
  submitBtn.disabled = true;
  if (cancelBtn) cancelBtn.disabled = true;
  setOtherCreateError('');
  try {
    const result = await rpc('other-game-create', {
      ...registrationContext,
      name: trimmed,
    }, true);
    otherCustomGames = result.games || otherCustomGames;
    S.customGames = otherCustomGames.slice();
    fillOtherBelongingSelect(result.game?.name || trimmed);
    if (typeof invalidateRegistration === 'function') invalidateRegistration();
    $('registration-error').textContent = '';
    closeOtherCreateInline({ restoreFocus: false });
    if ($('other-belonging-select')) $('other-belonging-select').focus();
  } catch (error) {
    setOtherCreateError(error.message || '新建游戏失败');
    input.focus();
  } finally {
    submitBtn.disabled = false;
    if (cancelBtn) cancelBtn.disabled = false;
  }
}

async function manageOtherBelongingGames() {
  loadOtherCustomGames();
  const list = $('other-game-manage-list');
  if (!list) return;
  list.innerHTML = otherCustomGames.map(g => (
    `<div class="other-manage-row" data-app-id="${escape(String(g.app_id))}">`
    + `<input value="${escape(g.name)}" maxlength="200" aria-label="游戏名称">`
    + `<button type="button" data-other-rename>保存</button></div>`
  )).join('') || '<p class="quiet">尚无自定义游戏。请先新建。</p>';
  $('other-game-manage-dialog').showModal();
}

(function initOtherRegistration() {
  if (!$('other-belonging-select')) return;
  $('other-belonging-select').onchange = () => {
    $('belonging-game').value = $('other-belonging-select').value.trim();
    fillOtherBelongingSelect($('other-belonging-select').value);
    if (typeof invalidateRegistration === 'function') invalidateRegistration();
  };
  if ($('other-create-game')) {
    $('other-create-game').onclick = () => {
      const panel = $('other-create-inline');
      if (panel && !panel.hidden) closeOtherCreateInline({ restoreFocus: false });
      else openOtherCreateInline();
    };
  }
  if ($('other-create-cancel')) {
    $('other-create-cancel').onclick = () => closeOtherCreateInline({ restoreFocus: true });
  }
  if ($('other-create-submit')) {
    $('other-create-submit').onclick = () => submitOtherCreateInline();
  }
  if ($('other-create-name')) {
    $('other-create-name').addEventListener('keydown', event => {
      if (event.key === 'Enter') {
        event.preventDefault();
        event.stopPropagation();
        submitOtherCreateInline();
      } else if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        closeOtherCreateInline({ restoreFocus: true });
      }
    });
    $('other-create-name').addEventListener('input', () => setOtherCreateError(''));
  }
  if ($('other-manage-games')) {
    $('other-manage-games').onclick = () => manageOtherBelongingGames().catch(error => {
      $('registration-error').textContent = error.message;
    });
  }
  if ($('other-game-manage-close')) {
    $('other-game-manage-close').onclick = () => $('other-game-manage-dialog').close();
  }
  if ($('other-game-manage-list')) {
    $('other-game-manage-list').onclick = async event => {
      const button = event.target.closest('[data-other-rename]');
      if (!button) return;
      const row = button.closest('.other-manage-row');
      const input = row.querySelector('input');
      button.disabled = true;
      try {
        const result = await rpc('other-game-rename', {
          ...registrationContext,
          app_id: Number(row.dataset.appId),
          name: input.value.trim(),
        }, true);
        otherCustomGames = result.games || otherCustomGames;
        S.customGames = otherCustomGames.slice();
        fillOtherBelongingSelect($('other-belonging-select').value);
        $('registration-error').textContent = result.message || '已保存游戏名称';
      } catch (error) {
        $('registration-error').textContent = error.message;
      } finally {
        button.disabled = false;
      }
    };
  }
  $('registration-dialog').addEventListener('close', () => closeOtherRegistrationMode());
})();
