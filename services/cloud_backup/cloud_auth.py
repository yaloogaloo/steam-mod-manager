"""Desktop Google authorization and Windows per-user credential storage."""

import ctypes
import hmac
import json
import os
import tempfile
import time
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socket import create_connection
from urllib.parse import parse_qs, urlsplit


SCOPE = 'https://www.googleapis.com/auth/drive.file'
AUTH = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN = 'https://oauth2.googleapis.com/token'
SDK_UNAVAILABLE = '缺少或无法加载 Google 授权依赖。请使用启动 SMM 的 Python 运行 python -m pip install -r requirements.txt，再重试连接。'
CLIENT_JSON_LIMIT = 64 * 1024


class CloudError(RuntimeError):
    pass


class CloudCancelled(CloudError):
    pass


class CloudAuthRequired(CloudError):
    pass


class CloudDependencyError(CloudError):
    pass


class RestoreConflict(CloudError):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.c_void_p)]


def _protect(content, decrypt=False):
    if os.name != 'nt':
        raise CloudError('云端凭证需要 Windows DPAPI。')
    buffer = ctypes.create_string_buffer(content)
    source = _Blob(len(content), ctypes.cast(buffer, ctypes.c_void_p))
    target = _Blob()
    library = ctypes.WinDLL('crypt32', use_last_error=True)
    operation = library.CryptUnprotectData if decrypt else library.CryptProtectData
    operation.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise CloudError('无法使用当前 Windows 用户的 DPAPI 访问云端凭证。')
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        free = ctypes.WinDLL('kernel32').LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(target.data)


class CredentialVault:
    def __init__(self, directory):
        self.path = Path(directory) / 'smm-drive-private' / 'credentials.dpapi'

    def load(self):
        try:
            value = json.loads(_protect(self.path.read_bytes(), decrypt=True))
            if not isinstance(value, dict):
                raise ValueError
            return value
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            raise CloudError('无法读取加密的云端凭证存储。') from None

    def save(self, value):
        from services.mutation_context import assert_mutation_allowed

        assert_mutation_allowed(self.path)
        encrypted = _protect(json.dumps(value).encode('utf-8'))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, filename = tempfile.mkstemp(dir=self.path.parent, suffix='.tmp')
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(filename, self.path)
        finally:
            Path(filename).unlink(missing_ok=True)

    def set_client(self, path, *, on_saving=None):
        client = read_client(path)
        current = self.load()
        if current.get('client') == client:
            return False
        if on_saving is not None:
            on_saving()
        try:
            self.save({'client': client})
        except (OSError, RuntimeError):
            raise CloudError('无法安全写入 OAuth 客户端配置。请检查 SMM 数据目录权限及 Windows DPAPI。') from None
        return True

    def disconnect(self):
        current = self.load()
        self.save({key: value for key, value in current.items() if key != 'authorization'})

    def update(self, key, value):
        current = self.load()
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value
        self.save(current)


def read_client(path):
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(CLIENT_JSON_LIMIT + 1)
    except FileNotFoundError:
        raise CloudError('所选 OAuth 文件已不存在，请重新选择。') from None
    except PermissionError:
        raise CloudError('无法读取所选 OAuth 文件。请检查当前 Windows 用户的文件读取权限。') from None
    except OSError:
        raise CloudError('读取所选 OAuth 文件失败，请检查文件是否可用。') from None
    if len(raw) > CLIENT_JSON_LIMIT:
        raise CloudError('所选文件超过 OAuth 客户端 JSON 的大小限制。')
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise CloudError('所选文件不是有效的 JSON。请重新下载 Google Cloud 客户端文件。') from None
    if isinstance(data, dict) and 'web' in data:
        raise CloudError('所选文件是 Web Application OAuth 配置，请下载 SMM Desktop 的桌面应用配置。')
    client = data.get('installed') if isinstance(data, dict) else None
    if not isinstance(client, dict):
        raise CloudError('未找到 Desktop OAuth 的 installed 配置。请选择 Google Cloud 导出的桌面应用客户端。')
    client_id = client.get('client_id')
    suffix = '.apps.googleusercontent.com'
    secret = client.get('client_secret')
    if (not isinstance(client_id, str) or not client_id.endswith(suffix)
            or not client_id[:-len(suffix)] or any(c.isspace() for c in client_id)
            or not isinstance(secret, str) or not secret.strip()
            or client.get('auth_uri') not in (AUTH, 'https://accounts.google.com/o/oauth2/auth')
            or client.get('token_uri') != TOKEN):
        raise CloudError('Desktop OAuth 配置缺少有效客户端字段，或 Google 授权端点不匹配。')
    return {'installed': {'client_id': client['client_id'], 'client_secret': client['client_secret'],
                          'auth_uri': AUTH, 'token_uri': TOKEN}}


def authorize(vault, open_browser, cancelled=lambda: False, timeout=180, *,
              callback_received=lambda: None, on_phase=lambda _phase: None):
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise CloudDependencyError(SDK_UNAVAILABLE) from None

    client = vault.load().get('client')
    if client is None:
        raise CloudError('请先导入 Google OAuth 桌面客户端 JSON。')
    flow = InstalledAppFlow.from_client_config(client, [SCOPE], autogenerate_code_verifier=True)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            self.request.settimeout(2)
            super().setup()

        def do_GET(self):
            parsed = urlsplit(self.path)
            values = parse_qs(parsed.query)
            states = values.get('state', [])
            if parsed.path != '/' or self.headers.get('Host') != host:
                self.send_error(400)
                return
            if len(states) != 1 or not states[0].isascii() or not hmac.compare_digest(states[0], state):
                result['state_rejected'] = True
                self.send_error(400)
                return
            on_phase('oauth-callback-received')
            on_phase('oauth-state-validated')
            codes = values.get('code', [])
            if len(codes) == 1 and 'error' not in values:
                result['code'] = codes[0]
            result['received'] = True
            message = ('授权响应已收到。请返回 SMM 查看连接结果。' if result.get('code')
                       else 'Google 未授予访问权限。请返回 SMM 重新连接。')
            data = message.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    class Loopback(HTTPServer):
        def handle_error(self, *args):
            pass

    try:
        server = Loopback(('127.0.0.1', 0), Callback)
    except OSError:
        raise CloudError('无法启动 SMM 本机授权监听。请检查安全软件或本机回环设置后重试。') from None
    with server:
        # Probe the TCP listener before launching the browser, without issuing an HTTP callback.
        try:
            with create_connection(server.server_address, timeout=1):
                pass
        except OSError:
            raise CloudError('SMM 本机授权监听不可访问，未打开授权页面。') from None
        if cancelled():
            raise CloudCancelled('已取消 Google Drive 授权。')
        server.timeout = 0.25
        host = f'127.0.0.1:{server.server_port}'
        flow.redirect_uri = f'http://{host}/'
        url, state = flow.authorization_url(access_type='offline', prompt='consent')
        on_phase('oauth-listener-started')
        launched = open_browser(url)
        if cancelled():
            raise CloudCancelled('已取消 Google Drive 授权。')
        if launched is False:
            raise CloudError('无法打开默认浏览器。')
        on_phase('oauth-browser-opened')
        deadline = time.monotonic() + timeout
        while not result.get('received') and time.monotonic() < deadline and not cancelled():
            server.handle_request()
    if cancelled():
        raise CloudCancelled('已取消 Google Drive 授权。')
    if not result.get('received'):
        if result.get('state_rejected'):
            raise CloudError('收到的 Google 回调未通过 state 校验，请重新连接。')
        raise CloudError('Google Drive 授权超时，请重新连接。')
    if not result.get('code'):
        raise CloudCancelled('Google Drive 授权被取消或拒绝。')
    callback_received()
    try:
        from .session import drive_proxy_kwargs

        flow.fetch_token(code=result['code'], timeout=15, **drive_proxy_kwargs())
        credentials = flow.credentials
        if not credentials.refresh_token or (credentials.granted_scopes and SCOPE not in credentials.granted_scopes):
            raise ValueError
        protected_info = json.loads(credentials.to_json())
    except Exception:
        raise CloudError('Google 未返回可续期的 Drive 授权，请检查 OAuth 客户端和测试用户设置。') from None
    if cancelled():
        raise CloudCancelled('已取消 Google Drive 授权。')
    on_phase('oauth-token-exchanged')
    try:
        vault.update('authorization', protected_info)
    except (CloudError, OSError):
        raise CloudError('已收到授权，但无法安全保存凭证。请检查 SMM 数据目录权限后重新连接。') from None
    on_phase('oauth-token-saved')


def credentials_for(vault):
    from google.oauth2.credentials import Credentials

    info = vault.load().get('authorization')
    if not info:
        raise CloudAuthRequired('请先连接 Google Drive。')
    return Credentials.from_authorized_user_info(info, [SCOPE])
