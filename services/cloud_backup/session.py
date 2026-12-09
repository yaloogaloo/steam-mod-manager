import json

from .cloud_auth import CloudAuthRequired, CloudDependencyError, CloudError, SDK_UNAVAILABLE, credentials_for
from .google_drive import Drive


def drive_proxy_kwargs():
    """Follow SMM's explicit proxy setting, including the OAuth token exchange."""
    from services.proxy_resolver import MODE_AUTO, MODE_DIRECT, MODE_MANUAL, resolve_proxy

    route = resolve_proxy()
    if route.mode == MODE_DIRECT:
        return {'proxies': {'http': '', 'https': '', 'all': ''}}
    if route.mode in (MODE_MANUAL, MODE_AUTO) and route.url:
        return {'proxies': {'http': route.url, 'https': route.url, 'all': route.url}}
    return {}


def _is_proxy_transport_error(exc):
    """Detect whether a google.auth TransportError was caused by a proxy error."""
    try:
        from requests.exceptions import ProxyError
    except ImportError:
        ProxyError = ()
    stack = [exc]
    seen = set()
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if ProxyError and isinstance(current, ProxyError):
            return True
        if 'proxyerror' in type(current).__name__.casefold():
            return True
        if 'proxyerror' in str(current).casefold():
            return True
        if isinstance(current, BaseException):
            stack.append(current.__cause__)
            stack.append(current.__context__)
            for arg in current.args:
                if isinstance(arg, BaseException):
                    stack.append(arg)
    return False


def _cap_timeout(timeout, limit=12.0):
    """Cap scalar or (connect, read) tuple/list timeouts without raising TypeError."""
    cap = float(limit)
    if timeout is None:
        return cap
    if isinstance(timeout, (tuple, list)):
        def _one(val):
            if val is None:
                return cap
            try:
                num = float(val)
                return min(num, cap) if num > 0 else cap
            except (TypeError, ValueError):
                return cap

        connect = _one(timeout[0]) if len(timeout) >= 1 else cap
        read = _one(timeout[1]) if len(timeout) >= 2 else cap
        return (connect, read)
    try:
        num = float(timeout)
        return min(num, cap) if num > 0 else cap
    except (TypeError, ValueError):
        return cap


def _build_bounded_request(base_cls, limit=12.0):
    class BoundedRequest(base_cls):
        def __call__(self, url, method='GET', body=None, headers=None, timeout=12, **kwargs):
            for key, value in drive_proxy_kwargs().items():
                kwargs.setdefault(key, value)
            return super().__call__(
                url, method, body, headers, timeout=_cap_timeout(timeout, limit), **kwargs
            )

    return BoundedRequest


def open_drive(vault, *, cancelled=lambda: False, namespace='production'):
    try:
        from google.auth.exceptions import RefreshError, TransportError
        from google.auth.transport.requests import AuthorizedSession, Request

        credentials = credentials_for(vault)
    except ImportError:
        raise CloudDependencyError(SDK_UNAVAILABLE) from None

    BoundedRequest = _build_bounded_request(Request, limit=12.0)
    request = BoundedRequest()
    if not credentials.valid:
        try:
            credentials.refresh(request)
            vault.update('authorization', json.loads(credentials.to_json()))
        except RefreshError:
            raise CloudAuthRequired('Google Drive 需要重新授权。外部测试应用的刷新凭证可能在七天后到期。') from None
        except TransportError as exc:
            if _is_proxy_transport_error(exc):
                raise CloudError('无法连接本地代理服务，请检查代理软件是否已启动以及代理端口配置。') from None
            raise CloudError('无法连接 Google 授权服务。') from None
    class PersistentSession(AuthorizedSession):
        def request(self, *args, **kwargs):
            token = credentials.token
            for key, value in drive_proxy_kwargs().items():
                kwargs.setdefault(key, value)
            try:
                return super().request(*args, **kwargs)
            except RefreshError:
                raise CloudAuthRequired('Google Drive 需要重新授权。外部测试应用的刷新凭证可能在七天后到期。') from None
            finally:
                if credentials.token and credentials.token != token:
                    vault.update('authorization', json.loads(credentials.to_json()))

    session = PersistentSession(credentials, auth_request=request, max_refresh_attempts=1, refresh_timeout=12)
    return Drive(session, cancelled=cancelled, namespace=namespace)
