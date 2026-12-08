"""Fault-injection coverage for the correlated OAuth import lifecycle."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import socket
import subprocess
from threading import RLock
from types import SimpleNamespace

import pytest

from desktop.smm_runtime.pipe_session import PipeSession
from desktop.smm_runtime.protocol import decode_body, decode_header, encode
from frontend import host_ops
from frontend.cloud_backup import cloud_command


@contextmanager
def _connected():
    host, backend = socket.socketpair()
    with host, backend, host.makefile('rwb', buffering=0) as wire, backend.makefile('rwb', buffering=0) as stream:
        session = PipeSession(stream, lambda _: None)
        session.start()
        try:
            yield session, host, wire
        finally:
            try:
                host.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            session.close()


def _read(wire):
    return decode_body(wire.read(decode_header(wire.read(4))))


def _reply(wire, request_id, path):
    wire.write(encode({'v': 1, 'type': 'host_res', 'id': request_id, 'result': {'path': path}}))


@pytest.mark.parametrize('fault', ['eof', 'partial-header', 'invalid-frame'])
def test_pipe_end_wakes_all_waiters_before_the_picker_timeout(fault):
    with _connected() as (session, host, wire), ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(session.host_call, 'dialog.file', {}, 5) for _ in range(2)]
        assert _read(wire)['id'] != _read(wire)['id']
        if fault == 'partial-header':
            wire.write(b'\x04\x00')
        elif fault == 'invalid-frame':
            wire.write(b'\x00\x00\x00\x00')
        host.shutdown(socket.SHUT_RDWR)
        for future in futures:
            with pytest.raises(ConnectionError):
                future.result(1)
        assert not session._host_wait


def test_late_reply_is_discarded_and_cannot_settle_a_different_request():
    with _connected() as (session, _, wire), ThreadPoolExecutor(1) as workers:
        prior = workers.submit(session.host_call, 'dialog.file', {}, 0.05)
        old = _read(wire)['id']
        with pytest.raises(TimeoutError):
            prior.result(1)
        current = workers.submit(session.host_call, 'dialog.file', {}, 2)
        new = _read(wire)['id']
        assert new != old
        _reply(wire, old, 'old')
        _reply(wire, new, 'new')
        assert current.result(1) == {'path': 'new'}
        assert not session._host_wait


def test_bridge_ignores_same_request_and_rejects_parallel_import(monkeypatch):
    backend = []
    picker_calls = []
    bridge = SimpleNamespace(_lock=RLock(), _oauth_import=None,
                             cloud=SimpleNamespace(start=lambda _, args: backend.append(args)))
    monkeypatch.setattr(host_ops, 'get', lambda: SimpleNamespace(
        pick_open_file=lambda *args: picker_calls.append(args) or 'synthetic.json'))
    first, duplicates = [], []
    args = {'action': 'client'}

    def call(request_id, target):
        cloud_command(bridge, args, lambda **outcome: target.append(outcome), request_id=request_id)

    call('oauth-first', first)
    call('oauth-first', duplicates)
    assert duplicates == []
    call('oauth-parallel', duplicates)
    assert duplicates[0]['code'] == 'import_busy' and len(picker_calls) == 1
    assert [entry.get('progress') for entry in first] == ['selecting', 'validating']
    backend[0]['complete'](result={'status': 'imported'})
    backend[0]['complete'](error='stale')
    assert first[-1] == {'result': {'status': 'imported'}} and len(first) == 3
    call('oauth-retry', first)
    backend[0]['complete'](error='stale')
    assert bridge._oauth_import == 'oauth-retry'
    backend[1]['complete'](error='controlled failure')
    assert bridge._oauth_import is None and first[-1]['error'] == 'controlled failure'


def test_browser_request_lifecycle_without_a_native_host():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is required for the browser request contract probe')
    web = Path(__file__).resolve().parents[1] / 'frontend' / 'web'
    script = r"""
const assert = require('node:assert/strict'), fs = require('node:fs'), vm = require('node:vm');
const [app, cloud] = process.argv.slice(1).map(path => fs.readFileSync(path, 'utf8'));
const nodes = {}, messages = [];
const sandbox = vm.createContext({
  window: new EventTarget(), performance, setTimeout, clearTimeout, Event,
  $: id => nodes[id] ??= {dataset: {}, textContent: ''},
  renderCloudConnection: () => {}, refreshCloud: async () => {}, messages,
});
vm.runInContext(app.slice(app.indexOf('let bridge, serial'), app.indexOf('function size(')), sandbox);
vm.runInContext(cloud.slice(0, cloud.indexOf('async function openCloud(')), sandbox);
vm.runInContext(`
bridge = {
  command(id, action) { messages.push({id, action}); },
  acknowledge() { throw new Error('late ack transport failure'); }
};
(async () => {
  const first = importCloudClient();
  await importCloudClient();
  if (messages.length !== 1) throw new Error('duplicate reached host');
  const old = messages[0].id;
  receiveBridgeResponse(JSON.stringify({request: old, progress: 'saving'}));
  if (!cloudView.importing || $('cloud-client-status').dataset.phase !== 'saving')
    throw new Error('progress settled terminal or failed to render');
  receiveBridgeResponse(JSON.stringify({request: old, result: {status: 'cancelled'}}));
  await first;
  if (cloudView.importing || $('cloud-client-status').textContent) throw new Error('cancel stayed pending');
  const second = importCloudClient();
  const active = messages[1].id;
  receiveBridgeResponse(JSON.stringify({request: old, error: 'stale'}));
  if (!cloudView.importing) throw new Error('late reply settled new request');
  receiveBridgeResponse(JSON.stringify({request: active, result: {status: 'imported', client: true}}));
  await second;
  if ($('cloud-client-status').dataset.state !== 'success') throw new Error('success missing');
  const earlyTimeout = rpc('cloud-command', {}, true, {timeout: 10});
  await earlyTimeout.then(() => { throw new Error('unexpected resolution'); }, error => {
    if (error.code !== 'request_timeout') throw error;
  });
  const interrupted = importCloudClient();
  window.dispatchEvent(new Event('smm-bridge-disconnected'));
  await interrupted;
  if (cloudView.importing || requests.size || $('cloud-client-status').dataset.state !== 'error')
    throw new Error('disconnect left work pending');
})()
`, sandbox).then(() => assert.equal(messages.length, 4)).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
"""
    result = subprocess.run([node, '-e', script, str(web / 'app.js'), str(web / 'cloud_backup.js')],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
