import json

from .cloud_auth import CloudAuthRequired, CloudDependencyError, CloudError, SDK_UNAVAILABLE, credentials_for
from .google_drive import Drive


def open_drive(vault, *, cancelled=lambda: False, namespace='production'):
    try:
        from google.auth.exceptions import RefreshError, TransportError
        from google.auth.transport.requests import AuthorizedSession, Request

        credentials = credentials_for(vault)
    except ImportError:
        raise CloudDependencyError(SDK_UNAVAILABLE) from None

    class BoundedRequest(Request):
        def __call__(self, url, method='GET', body=None, headers=None, timeout=12, **kwargs):
            return super().__call__(url, method, body, headers, timeout=min(timeout or 12, 12), **kwargs)

    request = BoundedRequest()
    if not credentials.valid:
        try:
            credentials.refresh(request)
            vault.update('authorization', json.loads(credentials.to_json()))
        except RefreshError:
            raise CloudAuthRequired('Google Drive 需要重新授权。外部测试应用的刷新凭证可能在七天后到期。') from None
        except TransportError:
            raise CloudError('无法连接 Google 授权服务。') from None
    class PersistentSession(AuthorizedSession):
        def request(self, *args, **kwargs):
            token = credentials.token
            try:
                return super().request(*args, **kwargs)
            except RefreshError:
                raise CloudAuthRequired('Google Drive 需要重新授权。外部测试应用的刷新凭证可能在七天后到期。') from None
            finally:
                if credentials.token and credentials.token != token:
                    vault.update('authorization', json.loads(credentials.to_json()))

    session = PersistentSession(credentials, auth_request=request, max_refresh_attempts=1, refresh_timeout=12)
    return Drive(session, cancelled=cancelled, namespace=namespace)
