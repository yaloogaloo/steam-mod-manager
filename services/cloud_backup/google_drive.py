"""Drive v3 transport. Resumable-upload session URLs stay in the DPAPI vault."""

import hashlib
import json
import re
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .cloud_auth import CloudAuthRequired, CloudCancelled, CloudError


API = 'https://www.googleapis.com/drive/v3'
UPLOAD = 'https://www.googleapis.com/upload/drive/v3'
FOLDER = 'application/vnd.google-apps.folder'
FIELDS = 'id,name,mimeType,size,sha256Checksum,md5Checksum,parents,appProperties,trashed,createdTime'
CHUNK = 4 * 1024 * 1024
PROGRESS_SLICE = 256 * 1024


class _ReportingBody:
    """Yield an upload chunk in slices and report bytes as they are handed off."""

    def __init__(self, payload: bytes, base: int, progress) -> None:
        self._payload = payload
        self._base = int(base)
        self._progress = progress

    def __len__(self) -> int:
        return len(self._payload)

    def __iter__(self):
        payload = self._payload
        step = PROGRESS_SLICE
        sent = 0
        for start in range(0, len(payload), step):
            piece = payload[start:start + step]
            sent += len(piece)
            self._progress(self._base + sent)
            yield piece


class RetryUpload(CloudError):
    def __init__(self, message, *, code='NETWORK_UNAVAILABLE', retry_after=0):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class DriveQuota(CloudError):
    pass


def _retry_after(value):
    if not value:
        return 0
    try:
        seconds = int(value) if value.isascii() and value.isdecimal() else parsedate_to_datetime(value).timestamp() - time.time()
        return max(0, min(3600, seconds))
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def check_cancel(cancelled):
    if cancelled():
        raise CloudCancelled('已暂停云端任务。')


def hashes(path, cancelled=lambda: False):
    sha = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    size = 0
    with Path(path).open('rb') as stream:
        while block := stream.read(CHUNK):
            check_cancel(cancelled)
            sha.update(block)
            md5.update(block)
            size += len(block)
    return size, sha.hexdigest(), md5.hexdigest()


def verify_remote(row, props, parent, md5):
    if (not row.get('id') or row.get('trashed') or parent not in row.get('parents', ())
            or row.get('appProperties') != props or str(row.get('size')) != props['size']):
        raise CloudError('云端文件的大小、目录或资产元数据核验失败。')
    if row.get('sha256Checksum'):
        valid = row['sha256Checksum'].lower() == props['sha256']
    else:
        valid = bool(md5) and row.get('md5Checksum', '').lower() == md5
    if not valid:
        raise CloudError('云端文件摘要与本地文件 不一致。')
    return row


def _literal(text):
    return "'" + text.replace('\\', '\\\\').replace("'", "\\'") + "'"


class Drive:
    def __init__(self, session, *, cancelled=lambda: False, namespace='production', timeout=(5, 18)):
        self.session = session
        self.cancelled = cancelled
        self.namespace = namespace
        self.folders = {}
        self.respect_retry_after = False
        self.timeout = timeout

    def abort(self):
        try:
            session = self.session
            if session is not None:
                session.close()
        except Exception:
            pass

    def request(self, method, url, *, allowed=(), retry=True, **kwargs):
        from requests import RequestException
        from requests.exceptions import ProxyError

        for attempt in range(3 if retry else 1):
            check_cancel(self.cancelled)
            try:
                response = self.session.request(
                    method, url, timeout=kwargs.pop('timeout', self.timeout), allow_redirects=False, **kwargs)
            except ProxyError:
                check_cancel(self.cancelled)
                raise RetryUpload('Python Runtime 无法通过当前代理连接 Google Drive。',
                                  code='PROXY_UNAVAILABLE') from None
            except (RequestException, OSError):
                if self.cancelled():
                    raise CloudCancelled('已暂停云端任务。') from None
                if not retry or attempt == 2:
                    raise RetryUpload('Google Drive 网络连接中断或超时。') from None
            else:
                code = response.status_code
                if 200 <= code < 300 or code in allowed:
                    return response
                try:
                    reasons = {item.get('reason') for item in response.json()['error'].get('errors', ())}
                except (ValueError, TypeError, KeyError, AttributeError):
                    reasons = set()
                retry_after = _retry_after(response.headers.get('Retry-After')) if self.respect_retry_after else 0
                response.close()
                if code == 401:
                    raise CloudAuthRequired('Google Drive 授权已失效，请重新连接。')
                if code == 403 and 'storageQuotaExceeded' in reasons:
                    raise DriveQuota('Google Drive 存储空间不足。')
                if self.respect_retry_after and code == 403 and 'dailyLimitExceeded' in reasons:
                    raise DriveQuota('Google Drive 当日配额已用尽。')
                throttled = code == 429 or bool(reasons & {'rateLimitExceeded', 'userRateLimitExceeded'})
                if not (throttled or 500 <= code < 600):
                    raise CloudError(f'Google Drive 请求失败（HTTP {code}）。')
                if not retry or attempt == 2 or retry_after > attempt + 1:
                    raise RetryUpload(
                        f'Google Drive 暂时无法处理请求（HTTP {code}）。',
                        code='RATE_LIMITED' if throttled else 'NETWORK_UNAVAILABLE',
                        retry_after=retry_after,
                    )
            for _ in range(4 * (attempt + 1)):
                check_cancel(self.cancelled)
                time.sleep(0.25)
        raise CloudError('Google Drive 请求失败。')

    @staticmethod
    def body(response):
        try:
            value = response.json()
            if not isinstance(value, dict):
                raise ValueError
            return value
        except ValueError:
            raise CloudError('Google Drive 返回了无效的数据。') from None

    def about(self):
        return self.body(self.request('GET', API + '/about', params={
            'fields': 'user(displayName,emailAddress,permissionId),storageQuota(usage,limit,usageInDrive)'}))

    def file(self, file_id):
        with self.request('GET', API + '/files/' + quote(file_id, safe=''),
                          params={'fields': FIELDS}, allowed=(404,)) as response:
            return None if response.status_code == 404 else self.body(response)

    def rename_file(self, file_id: str, new_name: str) -> dict[str, Any]:
        return self.body(self.request(
            'PATCH',
            API + '/files/' + quote(file_id, safe=''),
            params={'fields': 'id,name,parents,appProperties'},
            json={'name': new_name},
        ))

    def delete_file(self, file_id: str) -> None:
        with self.request('DELETE', API + '/files/' + quote(file_id, safe=''), allowed=(404,)):
            pass
        if file_id in self.folders.values():
            self.folders = {key: value for key, value in self.folders.items() if value != file_id}

    def replace_json(self, file_id, contents, properties):
        """Replace the bytes and their integrity metadata in one Drive update."""
        boundary = 'smm-' + uuid4().hex
        part = ('--' + boundary + '\r\n').encode()
        body = (part + b'Content-Type: application/json; charset=UTF-8\r\n\r\n'
                + json.dumps({'appProperties': properties}).encode('utf-8') + b'\r\n'
                + part + b'Content-Type: application/json\r\n\r\n'
                + contents + b'\r\n--' + boundary.encode() + b'--\r\n')
        with self.request(
            'PATCH', UPLOAD + '/files/' + quote(file_id, safe=''),
            params={'uploadType': 'multipart', 'fields': FIELDS},
            headers={'Content-Type': 'multipart/related; boundary=' + boundary},
            data=body, retry=False,
        ) as response:
            return self.body(response)

    def download_resumable(self, file_id, partial, props):
        """Resume a private partial file and verify the complete response before use."""
        from requests import RequestException

        partial = Path(partial)
        expected = int(props['size'])
        size = partial.stat().st_size if partial.exists() else 0
        if size > expected:
            partial.unlink()
            size = 0
        try:
            if size < expected:
                headers = {'Range': f'bytes={size}-'} if size else {}
                with self.request('GET', API + '/files/' + quote(file_id, safe=''), stream=True,
                                  params={'alt': 'media'}, headers=headers) as response:
                    if response.status_code == 206:
                        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',
                                             response.headers.get('Content-Range', ''))
                        if not match or tuple(map(int, match.groups())) != (size, expected - 1, expected):
                            raise CloudError('Google Drive 返回了不匹配的续传范围。')
                    else:
                        size = 0
                    with partial.open('ab' if size else 'wb') as output:
                        for block in response.iter_content(CHUNK):
                            check_cancel(self.cancelled)
                            size += len(block)
                            if size > expected:
                                raise CloudError('云端下载超过已登记的大小。')
                            output.write(block)
        except (RequestException, OSError) as exc:
            check_cancel(self.cancelled)
            raise RetryUpload('Google Drive 下载中断，可继续下载。') from exc
        if size != expected:
            raise RetryUpload('Google Drive 下载未完成，可继续下载。')
        if hashes(partial, self.cancelled)[:2] != (expected, props['sha256']):
            partial.unlink(missing_ok=True)
            raise CloudError('下载文件的 SHA-256 校验失败。')

    def list_files(self, expression):
        token = None
        while True:
            params = {'q': 'trashed = false and (' + expression + ')', 'spaces': 'drive',
                      'pageSize': 1000, 'fields': 'nextPageToken,incompleteSearch,files(' + FIELDS + ')'}
            if token:
                params['pageToken'] = token
            page = self.body(self.request('GET', API + '/files', params=params))
            if page.get('incompleteSearch'):
                raise CloudError('Google Drive 搜索结果不完整，请重试。')
            yield from page.get('files', ())
            token = page.get('nextPageToken')
            if not token:
                break

    @staticmethod
    def property_query(key, value):
        return 'appProperties has { key=' + _literal(key) + ' and value=' + _literal(value) + ' }'

    def folder(self, parent, key, name):
        marker = f'smm:{self.namespace}:{key}'
        cache_key = (parent, marker)
        if cache_key in self.folders:
            return self.folders[cache_key]
        rows = list(self.list_files(f'{_literal(parent)} in parents and mimeType = {_literal(FOLDER)} and '
                                    + self.property_query('folder', marker)))
        if len(rows) > 1:
            raise CloudError('发现多个带相同 SMM 标记的云端目录，请检查云端目录。')
        if rows:
            row = rows[0]
        else:
            row = self.body(self.request('POST', API + '/files', retry=False, params={'fields': FIELDS}, json={
                'name': name, 'mimeType': FOLDER, 'parents': [parent], 'appProperties': {'folder': marker}}))
        self.folders[cache_key] = row['id']
        return row['id']

    def root(self):
        return self.folder('root', 'root', 'SMM' if self.namespace == 'production' else 'SMM-' + self.namespace)

    def children(self, parents):
        parents = list(parents)
        for index in range(0, len(parents), 30):
            group = parents[index:index + 30]
            yield from self.list_files(' or '.join(f'{_literal(parent)} in parents' for parent in group))

    def reserve_id(self):
        result = self.body(self.request('GET', API + '/files/generateIds', params={'count': 1, 'space': 'drive'}))
        return result['ids'][0]

    @staticmethod
    def validate_session(url):
        parsed = urlsplit(url or '')
        if (parsed.scheme != 'https' or parsed.netloc not in {'www.googleapis.com', 'upload.googleapis.com'}
                or parsed.path != '/upload/drive/v3/files' or not parsed.query or parsed.fragment):
            raise CloudError('Google Drive 返回了无效的续传会话。')
        return url

    @staticmethod
    def offset(response, size):
        value = response.headers.get('Range', '')
        if not value:
            return 0
        if value.startswith('bytes=0-') and value[8:].isascii() and value[8:].isdigit():
            offset = int(value[8:]) + 1
            if 0 < offset < size:
                return offset
        raise CloudError('Google Drive 返回了异常的续传偏移。')

    def upload(self, path, metadata, file_id, url, persist_url, progress):
        from requests import RequestException

        try:
            return self._upload_impl(path, metadata, file_id, url, persist_url, progress)
        except (RequestException, OSError):
            if self.cancelled():
                raise CloudCancelled('已暂停云端任务。') from None
            raise

    def _upload_impl(self, path, metadata, file_id, url, persist_url, progress):
        size = int(metadata['appProperties']['size'])
        if size <= 0:
            raise CloudError('空文件无法作为云端备份。')
        offset = 0
        if url:
            url = self.validate_session(url)
            with self.request('PUT', url, allowed=(308, 404, 410), data=b'',
                              headers={'Content-Range': f'bytes */{size}'}) as response:
                if response.status_code in (404, 410):
                    url = None
                    persist_url(None)
                elif response.status_code == 308:
                    offset = self.offset(response, size)
                else:
                    return self.body(response)
        if not url:
            with self.request('POST', UPLOAD + '/files', retry=False, allowed=(409,),
                              params={'uploadType': 'resumable', 'fields': FIELDS},
                              json=dict(metadata, id=file_id), headers={
                                  'X-Upload-Content-Type': metadata['mimeType'],
                                  'X-Upload-Content-Length': str(size)}) as response:
                if response.status_code == 409:
                    row = self.file(file_id)
                    if row:
                        return row
                    if self.respect_retry_after:
                        raise RetryUpload('Google Drive 尚未返回预留对象，请稍后对账。')
                    raise CloudError('云端预留文件 ID 冲突，请稍后重试。')
                url = self.validate_session(response.headers.get('Location'))
                persist_url(url)
        progress(offset)
        with Path(path).open('rb') as stream:
            while offset < size:
                check_cancel(self.cancelled)
                stream.seek(offset)
                block = stream.read(min(CHUNK, size - offset))
                if not block:
                    raise CloudError('上传期间本地资产发生变化。')
                with self.request('PUT', url, retry=False, allowed=(308, 404, 410),
                                  data=_ReportingBody(block, offset, progress), headers={
                    'Content-Type': metadata['mimeType'],
                    'Content-Range': f'bytes {offset}-{offset + len(block) - 1}/{size}',
                }) as response:
                    if response.status_code in (404, 410):
                        persist_url(None)
                        raise RetryUpload('续传会话已过期，重试时会创建新的会话。')
                    if response.status_code != 308:
                        progress(size)
                        return self.body(response)
                    confirmed = self.offset(response, size)
                    if not offset < confirmed <= offset + len(block):
                        raise CloudError('Google Drive 未确认本次上传分块，请重试。')
                    offset = confirmed
                    progress(offset)
        raise CloudError('Google Drive 未确认上传完成。')

    def download(self, file_id, path, props, progress=lambda size: None):
        from requests import RequestException

        expected = int(props['size'])
        digest = hashlib.sha256()
        size = 0
        try:
            with self.request('GET', API + '/files/' + quote(file_id, safe=''),
                              stream=True, params={'alt': 'media'}) as response, Path(path).open('xb') as output:
                for data in response.iter_content(CHUNK):
                    check_cancel(self.cancelled)
                    size += len(data)
                    if size > expected:
                        raise CloudError('云端下载超过已登记的大小。')
                    output.write(data)
                    digest.update(data)
                    progress(size)
        except (RequestException, OSError):
            if self.cancelled():
                raise CloudCancelled('已暂停云端任务。') from None
            if self.respect_retry_after:
                raise RetryUpload('Google Drive 下载中断，请重试。') from None
            raise CloudError('Google Drive 下载中断，请重试。') from None
        if size != expected or digest.hexdigest() != props['sha256']:
            raise CloudError('下载文件的大小或 SHA-256 校验失败。')
