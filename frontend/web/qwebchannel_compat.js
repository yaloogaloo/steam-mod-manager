(function () {
  if (window.QWebChannel && window.qt && window.qt.webChannelTransport) return;
  if (!window.chrome || !window.chrome.webview) return;
  const listeners = [];
  window.__smmIpc = { events: 0, lastSeq: -1, orderOk: true };
  function send(message) {
    window.chrome.webview.postMessage(JSON.stringify(message));
  }
  window.chrome.webview.addEventListener('message', function (event) {
    const raw = typeof event.data === 'string' ? event.data : JSON.stringify(event.data);
    let message;
    try { message = JSON.parse(raw); } catch (error) { return; }
    window.__smmIpc.events += 1;
    if (typeof message.seq === 'number') {
      if (message.seq <= window.__smmIpc.lastSeq) window.__smmIpc.orderOk = false;
      window.__smmIpc.lastSeq = message.seq;
    }
    if (message.type === 'evt' && message.name === 'bridge.response') {
      listeners.forEach(function (fn) { fn(message.payload); });
    } else if (message.type === 'evt' && message.name === 'bridge.disconnected') {
      window.dispatchEvent(new Event('smm-bridge-disconnected'));
    }
  });
  const library = {
    request: function (requestId, operation, argumentsJson) {
      send({ v: 1, type: 'req', id: requestId, cmd: 'request', params: { request_id: requestId, operation: operation, arguments: argumentsJson } });
    },
    command: function (requestId, action, argumentsJson) {
      send({ v: 1, type: 'req', id: requestId, cmd: 'command', params: { request_id: requestId, action: action, arguments: argumentsJson } });
    },
    acknowledge: function (requestId) {
      send({ v: 1, type: 'req', id: requestId + ':ack', cmd: 'acknowledge', params: { request_id: requestId } });
    },
    remember_session: function (game, space) {
      send({ v: 1, type: 'req', id: 'session', cmd: 'remember_session', params: { game: game, space: space } });
    },
    remember_registration: function (game, choices) {
      send({ v: 1, type: 'req', id: 'registration', cmd: 'remember_registration', params: { game: game, choices: choices } });
    },
    response: { connect: function (fn) { listeners.push(fn); } }
  };
  window.qt = { webChannelTransport: { send: function () {}, onmessage: null } };
  window.QWebChannel = function (_transport, init) {
    if (window.__smmBridgeReady) return;
    window.__smmBridgeReady = true;
    init({ objects: { library: library } });
  };
})();
