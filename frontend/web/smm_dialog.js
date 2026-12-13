(function () {
  const SMM = window.SMM = window.SMM || {};

  function dialog() {
    return document.getElementById('smm-confirm-dialog');
  }

  SMM.Dialog = {
    confirm(options) {
      const opts = typeof options === 'string' ? {message: options} : (options || {});
      const node = dialog();
      if (!node || typeof node.showModal !== 'function') return Promise.resolve(false);
      const title = node.querySelector('[data-smm-dialog-title]');
      const body = node.querySelector('[data-smm-dialog-body]');
      const ok = node.querySelector('[data-smm-dialog-confirm]');
      const cancel = node.querySelector('[data-smm-dialog-cancel]');
      title.textContent = opts.title || '请确认';
      body.textContent = opts.message || '';
      ok.textContent = opts.confirmText || '确认';
      cancel.textContent = opts.cancelText || '取消';
      ok.classList.toggle('danger', opts.tone === 'danger');
      return new Promise(resolve => {
        let settled = false;
        const finish = value => {
          if (settled) return;
          settled = true;
          if (node.open) node.close();
          resolve(value);
        };
        ok.onclick = () => finish(true);
        cancel.onclick = () => finish(false);
        node.oncancel = event => {
          event.preventDefault();
          finish(false);
        };
        node.showModal();
      });
    }
  };

  SMM.Toast = {
    show(message, kind, options) {
      const text = String(message || '').trim();
      const opts = options || {};
      if (!text) {
        if (opts.key) {
          document.querySelector(`#smm-toast-host [data-toast-key="${opts.key}"]`)?.remove();
        }
        return;
      }
      let host = document.getElementById('smm-toast-host');
      if (!host) {
        host = document.createElement('div');
        host.id = 'smm-toast-host';
        host.setAttribute('aria-live', 'polite');
        document.body.appendChild(host);
      }
      let item = opts.key ? host.querySelector(`[data-toast-key="${opts.key}"]`) : null;
      if (!item) {
        item = document.createElement('div');
        if (opts.key) item.dataset.toastKey = opts.key;
        host.appendChild(item);
      }
      item.className = 'smm-toast' + (kind ? ' is-' + kind : '');
      item.setAttribute('role', kind === 'error' ? 'alert' : 'status');
      item.textContent = text;
      window.clearTimeout(item._smmTimer);
      item._smmTimer = window.setTimeout(() => item.remove(), 4200);
    }
  };
})();
