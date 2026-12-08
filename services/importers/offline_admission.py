"""Admission for selected browser snapshots; materialization remains ImportWorker-owned."""
import hashlib
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, unquote

from bs4 import BeautifulSoup
from services.offline.manual_import import UnsupportedOfflineFormat, detect_source_format
from services.offline.mhtml import (
    MAX_HTML_BYTES,
    MAX_OFFLINE_RESOURCES,
    MAX_OFFLINE_RESOURCE_BYTES,
    READ_CHUNK_BYTES,
    OfflineSizeLimit,
    extract_mhtml,
    require_page_size,
)


class OfflinePageRejection(ValueError):
    """An expected preview rejection, with a machine-readable candidate state."""

    def __init__(self, state, message, *, can_supply_url=False):
        super().__init__(message)
        self.state = state
        self.page_format = None
        self.can_supply_url = can_supply_url


def input_files(resources, source, *, mhtml):
    require_page_size(source.stat().st_size, mhtml=mhtml)
    from services.offline.html_rewriter import companion_files_dir
    companion=companion_files_dir(source) if not mhtml else None
    files=[source]
    if companion:
        for path in companion.rglob('*'):
            resources.validate(path)
            if path.is_file():
                files.append(path)
                if len(files)>MAX_OFFLINE_RESOURCES:
                    raise OfflineSizeLimit('页面资源超过 4096 个文件')
    if sum(p.stat().st_size for p in files)>MAX_OFFLINE_RESOURCE_BYTES:
        raise OfflineSizeLimit('页面资源超过 256 MiB')
    digest=hashlib.sha256()
    total=0
    for path in sorted(files):
        digest.update(str(path).encode())
        size=0
        with path.open('rb') as stream:
            while block := stream.read(READ_CHUNK_BYTES):
                size+=len(block)
                total+=len(block)
                if path==source:
                    require_page_size(size,mhtml=mhtml)
                if total>MAX_OFFLINE_RESOURCE_BYTES:
                    raise OfflineSizeLimit('页面资源超过 256 MiB')
                digest.update(block)
    return companion,digest.hexdigest()


def page_candidates(resources,source):
    from services.offline.nexus_html_parser import parse_nexus_offline_html
    if detect_source_format(source)=='html':return parse_nexus_offline_html(source)
    html,_,_=extract_mhtml(source)
    return _html_candidates(resources,html)


def _html_candidates(resources,html):
    from services.offline.nexus_html_parser import parse_nexus_offline_html
    temp=resources.path('cache/temp');temp.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='nexus_metadata_',dir=temp) as root:
        index=Path(root)/'index.html';index.write_text(html,encoding='utf8')
        return parse_nexus_offline_html(index)


def resolve_directory_nexus_identity(resources, folder):
    """Fill missing Nexus identity from offline pages already inside a Mod directory.

    Reuses :func:`page_candidates` / MHTML extraction. Returns ``None`` when no
    usable Nexus identity is found. Raises when multiple pages disagree.
    """
    from services.importers.directory_batch import discover_offline_pages
    from services.importers.nexus_registration_identity import nexus_identity

    root=resources.validate(folder)
    if not root.is_dir():
        return None
    found=[]
    for path in discover_offline_pages(root):
        resources.validate(path)
        try:
            candidates=page_candidates(resources,path)
        except Exception:
            continue
        url=str(getattr(candidates,'source_url','') or '').strip()
        ext=str(getattr(candidates,'external_id','') or '').strip()
        if not url or not ext:
            continue
        try:
            key=nexus_identity(url)
        except ValueError:
            continue
        if key[1]!=ext:
            continue
        found.append({'path':path,'url':f'https://www.nexusmods.com/{key[0]}/mods/{key[1]}' if key[0] else f'https://www.nexusmods.com/mods/{key[1]}',
                      'external_id':key[1],'title':str(getattr(candidates,'title','') or '').strip(),'key':key})
    if not found:
        return None
    unique={item['key'] for item in found}
    if len(unique)>1:
        raise ValueError('资源目录中发现多个冲突的 Nexus 身份，请手动指定来源链接或附加唯一的离线网页')
    return found[0]


def inspect_page(resources,value,game,*,source_url=''):
    page_format=None
    try:
        source=resources.validate(value)
        if not resources.input_allowed(source) or not source.is_file():
            raise OfflinePageRejection('file_unavailable','请选择已授权且仍然存在的离线网页')
        page_format=detect_source_format(source)
        return _inspect_page(resources,source,game,page_format,source_url)
    except OfflinePageRejection as exc:
        exc.page_format=page_format.upper() if page_format else None
        raise
    except (UnsupportedOfflineFormat, OfflineSizeLimit, OSError) as exc:
        state=('size_limit' if isinstance(exc,OfflineSizeLimit) else
               'unsupported_format' if isinstance(exc,UnsupportedOfflineFormat) else 'file_unavailable')
        rejected=OfflinePageRejection(state,str(exc))
        rejected.page_format=page_format.upper() if page_format else None
        raise rejected from exc


def _inspect_page(resources,source,game,page_format,source_url):
    mhtml=page_format=='mhtml'
    companion,digest=input_files(resources,source,mhtml=mhtml)
    from services.offline.nexus_html_parser import parse_nexus_offline_html
    from services.importers.nexus_registration_identity import check_game, nexus_identity
    assets={};cid={}
    try:
        if mhtml:
            html,assets,cid=extract_mhtml(source)
        else:
            with source.open('rb') as stream:
                raw=stream.read(MAX_HTML_BYTES+1)
            require_page_size(len(raw),mhtml=False)
            html=raw.decode('utf8',errors='replace')
    except OfflineSizeLimit:
        raise
    except ValueError as exc:
        raise OfflinePageRejection('parse_failed',str(exc)) from exc
    # Parsing never renders HTML. Only the selected page and its companion may be read.
    soup=BeautifulSoup(html,'html.parser')
    if not soup.find(True):
        raise OfflinePageRejection('parse_failed','文件为空或没有可解析的 HTML 文档')
    for node in soup.find_all(True):
        for attr in ('src','href','poster','srcset','data'):
            raw=str(node.get(attr) or '').strip()
            if not raw or raw in cid or raw.removeprefix('cid:') in cid:continue
            values=[part.strip().split()[0] for part in raw.split(',') if part.strip()] if attr=='srcset' and not raw.startswith('data:') else [raw]
            for value in values:
                parsed=urlsplit(value)
                if attr=='href' and node.name=='a' and not parsed.scheme and not value.startswith(('\\','file:')):continue
                if parsed.scheme.lower() in ('http','https','data','cid','mailto','javascript') or value.startswith(('#','//')):continue
                local=unquote(parsed.path).replace('\\','/')
                if mhtml:
                    if local in assets:continue
                    raise OfflinePageRejection('resource_rejected','MHTML 含未授权本地资源引用')
                candidate=Path(local[1:] if re.match(r'^/[A-Za-z]:/',local) else local)
                try:
                    candidate=resources.validate(candidate if candidate.is_absolute() else source.parent/candidate)
                    if companion is None or not candidate.is_relative_to(companion):
                        raise PermissionError
                except PermissionError as exc:
                    raise OfflinePageRejection('resource_rejected','HTML 资源引用不属于所选网页伴随目录') from exc
    # MHTML uses the original MIME extractor before the original Nexus metadata parser.
    if mhtml:
        candidates=_html_candidates(resources,html)
    else:candidates=parse_nexus_offline_html(source,html_text=html)
    resolved_url=candidates.source_url or ''
    if not resolved_url and candidates.external_id and candidates.title:
        if 'nexus' not in soup.get_text(' ',strip=True).lower() and 'nexusmods.com' not in html.lower():
            raise OfflinePageRejection('identity_unrecognized','页面无法识别为有效 Nexus 页面')
        if not source_url:
            raise OfflinePageRejection('identity_unrecognized','页面包含 Mod ID，但缺少完整 Nexus 来源链接；请补充后重新解析',can_supply_url=True)
        try:
            slug,identity=nexus_identity(source_url)
        except ValueError as exc:
            raise OfflinePageRejection('identity_unrecognized',str(exc),can_supply_url=True) from exc
        if not slug or identity!=candidates.external_id:
            raise OfflinePageRejection('identity_unrecognized','补充链接与页面中的 Mod ID 不一致',can_supply_url=True)
        resolved_url=source_url
    elif source_url and source_url!=resolved_url:
        raise OfflinePageRejection('identity_unrecognized','页面已有来源链接；不能用补充链接替换其身份')
    try:
        slug,identity=nexus_identity(resolved_url)
        if not slug or candidates.external_id!=identity:
            raise ValueError('Nexus 游戏或 Mod ID 不一致')
    except ValueError as exc:
        raise OfflinePageRejection('identity_unrecognized','不能确认可信 Nexus 游戏及 Mod 身份') from exc
    try:
        confirmation=check_game(resources.db,game,resolved_url)
    except ValueError as exc:
        raise OfflinePageRejection('game_conflict',str(exc)) from exc
    if not candidates.title or len(candidates.title)>200:
        raise OfflinePageRejection('identity_unrecognized','页面缺少可用的 Mod 名称')
    return {'source':str(source),'fingerprint':digest,'name':candidates.title,'url':f'https://www.nexusmods.com/{slug}/mods/{identity}',
            'external_id':identity,'supplied_url':source_url,'identity_confirmation':confirmation,'format':page_format.upper(),
            'description':bool(candidates.description),'resources':len(assets) if assets else sum(1 for p in companion.rglob('*') if p.is_file()) if companion else 0,
            'cover':bool(candidates.cover_asset_path) or any(Path(k).suffix.lower() in ('.png','.jpg','.jpeg','.webp') for k in assets)}


def compensate(worker, before, url):
    """Only this item's newly allocated, UUID-proven entity may be removed."""
    r=worker.resources;db=r.db
    from services.path_lifecycle import resolve_managed_folder
    for row in db._conn.execute('SELECT mod_id,internal_id,source_url FROM mods').fetchall():
        if row[0] in before or row[2]!=url or row[0]!=getattr(worker,'_offline_created_pk',None):continue
        path=resolve_managed_folder(row[1],library_root=r.path('mod'),db=db).path
        if path:
            path=r.validate(path)
            if not path.is_relative_to(r.path('mod')):raise PermissionError('失败资源无法证明归属')
            target=r.path('cache/offline_failed')/row[1]
            target.parent.mkdir(parents=True,exist_ok=True)
            if target.exists():raise RuntimeError('失败资源已存在，保留记录等待恢复')
            path.rename(target)
        if not db.delete_mod_record(row[0]):raise RuntimeError('新增记录补偿失败，保留待恢复记录')


def import_scoped_batch(worker, paths):
    from services.importers.importer_base import ImportResult
    from services.importers.duplicate_check import find_duplicate_mod
    from services.importers.offline_html_batch import make_empty_mod_stub
    r=worker.resources;db=r.db;game=int(worker.params['game_id']);expected=worker.params.get('offline_expected',{})
    temp=r.path('cache/temp');temp.mkdir(parents=True,exist_ok=True)
    for index,path in enumerate(paths):
        worker._emit_progress(f'正在注册 {index+1}/{len(paths)} · {path.name}')
        item={'id':path.name,'name':path.name,'file':path.name,'source':str(path),'state':'failed','message':'未完成'}
        worker._offline_created_pk=None
        before={row[0] for row in db._conn.execute('SELECT mod_id FROM mods')};page=None
        try:
            page=inspect_page(r,path,game,source_url=expected.get(str(path),{}).get('supplied_url',''))
            if not expected.get(str(path)) or page['fingerprint']!=expected[str(path)]['fingerprint'] or page['url']!=expected[str(path)]['url']:
                raise ValueError('页面或来源身份已变化，请重新预览此项')
            from services.importers.nexus_registration_identity import require_confirmation
            require_confirmation(page['identity_confirmation'],expected[str(path)].get('confirmed_identity'))
            duplicate=find_duplicate_mod(db,platform='Nexus',external_id=page['external_id'],source_url=page['url'],app_id=game)
            if duplicate:
                item.update(state='skipped',message='已存在；未覆盖资源或用户字段',internal_id=db.get_mod_backup_row(duplicate.mod_id)['internal_id'])
            else:
                stub=make_empty_mod_stub(ident=path.stem,temp_root=temp)
                previous_url=worker.params.get('nexus_url','');worker.params['nexus_url']=page['url']
                try:result=worker._import_one_folder(stub,title=page['name'],cover_source='',offline_html=str(path),batch=False)
                finally:
                    worker.params['nexus_url']=previous_url
                    if stub.exists() and not any(stub.iterdir()):stub.rmdir();stub.parent.rmdir()
                if result.is_duplicate:
                    row=db.get_mod_backup_row(result.mod_id)
                    item.update(state='skipped',message='已由其他操作注册，未覆盖资源',internal_id=row['internal_id'])
                else:
                    if not result.success:raise RuntimeError(result.error or '注册失败')
                    row=db.get_mod_backup_row(result.mod_id);managed=r.validate(row['last_known_path'])
                    from services.offline.paths import resolve_offline_page
                    offline=resolve_offline_page(managed)
                    if not offline or not Path(offline).is_file():raise RuntimeError('离线页面未归档')
                    from services.info_asset_runtime import load_usable_live_manifest
                    if load_usable_live_manifest(offline) is None:raise RuntimeError('离线 manifest/CAS 不完整')
                    from services.content_status_eval import persist_evaluated_content_status
                    status=persist_evaluated_content_status(result.mod_id,managed,db=db,notify_projection=False)
                    item.update(state='success',message='身份、离线页面及资源已归档 · '+status,internal_id=row['internal_id'])
            item.update(name=page['name'],url=page['url'])
        except Exception as exc:
            db._conn.rollback()
            try:
                if page:compensate(worker,before,page['url'])
                item['message']=str(exc)
            except Exception as recovery:item['message']=f'{exc}；补偿未完成：{recovery}'
        worker.batch_items.append(item);worker.item_finished.emit(dict(item))
    success=sum(i['state']=='success' for i in worker.batch_items);skipped=sum(i['state']=='skipped' for i in worker.batch_items)
    return ImportResult(success=bool(success or skipped),platform='Nexus',imported_count=success,skipped_count=skipped,
                        failed_count=len(worker.batch_items)-success-skipped,error=f'成功 {success} · 跳过 {skipped} · 失败 {len(worker.batch_items)-success-skipped}')
