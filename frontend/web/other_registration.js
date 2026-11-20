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
  $('local-platform').value = 'Other';
  if (typeof updateLocalPlatform === 'function') updateLocalPlatform();
  if (!target && typeof setWizardInputMode === 'function') {
    setWizardInputMode('folder', { clearSource: false });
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

async function createOtherBelongingGame() {
  const name = prompt('新建所属游戏名称：', '');
  if (name == null) return;
  const trimmed = name.trim();
  if (!trimmed) return;
  const result = await rpc('other-game-create', {
    ...registrationContext,
    name: trimmed,
  }, true);
  otherCustomGames = result.games || otherCustomGames;
  S.customGames = otherCustomGames.slice();
  fillOtherBelongingSelect(result.game?.name || trimmed);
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
    $('other-create-game').onclick = () => createOtherBelongingGame().catch(error => {
      $('registration-error').textContent = error.message;
    });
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
