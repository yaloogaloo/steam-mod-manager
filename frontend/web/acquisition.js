let acquisitionData=null, acquisitionSubmitting=false, acquisitionSyncLock=false, acquisitionSyncGame='', acquisitionSignature=null,localArchivePaths=[];
const acquisitionViews=new Map();
let acquisitionFilter='running', acquisitionChangeKind='all', acquisitionQuery='', acquisitionSawRunning=false, acquisitionCountRefresh=false, acquisitionDoneSeen=0;
const acquisitionPages=new Map();
function showSpace(space) {
  if(space!=='deployment'&&typeof closeDeploymentInspector==='function')closeDeploymentInspector(false);
  if(space!=='deployment'&&typeof closeOrderMenus==='function')closeOrderMenus();
  if($('library-filter-menu').matches(':popover-open'))$('library-filter-menu').hidePopover();
  S.space=space;
  if(window.AppStore && space==='library' && AppStore.stale.has('library') && !S.busy){
    AppStore.takeStale('library');
    load();
  } else if(window.AppStore && space!=='library') AppStore.takeStale(space);
  if(bridge?.remember_session&&S.snapshot)bridge.remember_session($('game').value,space);
  for(const selector of ['.browse-tabs','.querybar','.workspace'])document.querySelector(selector).hidden=space!=='library';
  $('collection-tools').hidden=space!=='library'||S.browse!=='collections';
  $('acquisition-space').hidden=space!=='acquire';
  $('deployment-space').hidden=space!=='deployment';
  $('cloud-space').hidden=space!=='cloud';
  const spaceTitle={acquire:'获取与同步',deployment:'部署工作台',library:'资产库',cloud:'云端备份'};
  document.querySelector('h1').textContent=spaceTitle[space]||'资产库';
  document.querySelector('.breadcrumb').innerHTML=space==='cloud'
    ? '云端备份'
    : '工作台 <span>/</span> '+(spaceTitle[space]||'资产库');
  const eyebrow=document.querySelector('.eyebrow');
  if(eyebrow) eyebrow.textContent='';
  $('library-add').hidden=space!=='library';
  document.querySelector('.rail-note').textContent=({acquire:'从本地 Workshop 同步内容，或从已有资源登记 Mod。',deployment:'查看当前部署、调整顺序并比较成员快照。',library:'按游戏整理 Mod，查看资源与部署状态。'})[space]||'';
  $('library-nav').classList.toggle('active',space==='library');
  $('deployment-nav').classList.toggle('active',space==='deployment');
  $('acquisition-nav').classList.toggle('active',space==='acquire');
  $('cloud-nav').classList.toggle('active',space==='cloud');
  if(space==='acquire'){$('summary').textContent='';refreshAcquisition();}
  else if(space==='deployment')refreshDeployment();
  else if(space==='cloud')$('summary').textContent='';
  else $('summary').textContent=`${S.assets.length} 个 Mod · ${S.assets.filter(a=>a.deployed).length} 已部署`;
}
$('acquisition-nav').onclick=()=>showSpace('acquire');
$('library-nav').onclick=()=>{const fromCloud=S.space==='cloud';showSpace('library');$('search').focus();if(fromCloud) refreshCloudLibrary();};
function refreshActiveSpace(){if(S.space==='cloud'){openCloud();return;}load().then(()=>{if(S.space==='deployment')refreshDeployment();else if(S.space==='acquire')refreshAcquisition();});}
$('refresh').onclick=refreshActiveSpace;
const WORKSHOP_UNCONFIGURED='未配置创意工坊目录（可使用手动注册或配置来源目录）';
function parseSyncSummary(message){
  const text=String(message||'');
  const pick=pattern=>{const match=text.match(pattern);return match?match[1]:'';};
  return {
    scanned:pick(/共扫描\s+(\d+)/),
    skipped:pick(/快速跳过\s+(\d+)/),
    delta:pick(/新增\/更新\s+(\d+)/),
    elapsed:pick(/耗时\s+([\d.]+)s/),
  };
}
function workshopTaskRunning(tasks){
  return (tasks||[]).some(job=>job.state==='running'&&(job.action==='workshop-sync'||job.action==='workshop-sync-all'));
}
function acquisitionRunPhase(data){
  if(data&&data.game!=null&&String(data.game)!==''&&String(data.game)!==currentAppId()) return 'idle';
  const lockHere=(acquisitionSubmitting||acquisitionSyncLock)&&acquisitionSyncGame===currentAppId();
  const live=!!(data&&data.live);
  const running=lockHere||workshopTaskRunning(data&&data.tasks)||live;
  const stats=(data&&data.live&&data.live.stats)||{};
  const items=(data&&data.live&&data.live.items)||[];
  const ready=Number(stats.subscribed)>0||items.length>0||stats.queue==='同步中';
  if(!running) return 'idle';
  if(data&&data.live&&data.live.paused) return ready?'paused':'scanning';
  return ready?'syncing':'scanning';
}
function currentAppId(){
  if(window.AppStore && AppStore.currentAppId) return String(AppStore.currentAppId);
  return String($('game').value||'');
}
function currentAcquisition(){
  const view=ownAcquisition(acquisitionData);
  return view;
}
function ownAcquisition(data){
  if(!data) return null;
  const id=currentAppId();
  const owner=String(data.game||'');
  if(owner && owner!==id) return null;
  const tasks=(data.tasks||[]).filter(job=>!job.game||String(job.game)===(owner||id));
  return Object.assign({}, data, {tasks, game:owner||data.game||id});
}
function saveAcquisitionView(data, forceSnapshot){
  if(!data||data.game==null||String(data.game)==='') return;
  const id=String(data.game);
  const tasks=(data.tasks||[]).filter(job=>!job.game||String(job.game)===id);
  const view=Object.assign({}, data, {tasks, game:id});
  const prev=acquisitionViews.get(id)||{};
  const useNow=!!forceSnapshot||id===currentAppId();
  acquisitionViews.set(id, {
    data:view,
    query:useNow?acquisitionQuery:(prev.query||''),
    changeKind:useNow?acquisitionChangeKind:(prev.changeKind||'all'),
    filter:useNow?acquisitionFilter:(prev.filter||'running'),
  });
}
function restoreAcquisitionView(appId){
  const saved=acquisitionViews.get(String(appId||''));
  acquisitionSignature='';
  if(!saved||String(saved.data.game)!==String(appId)){
    acquisitionData=null;
    acquisitionQuery='';
    acquisitionChangeKind='all';
    acquisitionFilter='running';
    if($('acq-queue-search')) $('acq-queue-search').value='';
    selectAcquisitionFilter('running');
    clearAcquisitionSurface();
    return;
  }
  acquisitionData=saved.data;
  acquisitionQuery=saved.query||'';
  acquisitionChangeKind=saved.changeKind||'all';
  acquisitionFilter=saved.filter||'running';
  if($('acq-queue-search')) $('acq-queue-search').value=acquisitionQuery;
  selectAcquisitionFilter(acquisitionFilter);
  paintSyncStart(acquisitionData);
  renderAcquisitionTasks(acquisitionData, acquisitionRunPhase(acquisitionData));
}
function paintSyncStart(data){
  const button=$('sync-start');
  if(!button)return;
  const form=$('sync-form');
  if(!data){
    button.hidden=true;
    const pause=$('sync-pause');
    const cancel=$('sync-cancel');
    if(pause)pause.hidden=true;
    if(cancel)cancel.hidden=true;
    paintSyncFill(null);
    if(form) form.classList.remove('is-syncing');
    return;
  }
  const workshop=!!data.workshop_enabled;
  if(form) form.dataset.workshop=workshop?'1':'0';
  const live=data.live;
  const lockHere=(acquisitionSubmitting||acquisitionSyncLock)&&acquisitionSyncGame===String($('game').value);
  const running=lockHere||workshopTaskRunning(data.tasks)||!!live;
  const paused=!!(live&&live.paused);
  const checkpoint=data&&data.checkpoint;
  const interrupted=!live&&!!(checkpoint&&(checkpoint.state==='interrupted'||checkpoint.state==='paused'));
  button.hidden=running||!workshop;
  button.disabled=running||!(data.sync_allowed&&workshop);
  button.setAttribute('aria-disabled',button.disabled?'true':'false');
  const label=button.querySelector('span');
  if(label)label.textContent='⚡ 立即增量同步';
  const pause=$('sync-pause');
  const cancel=$('sync-cancel');
  if(pause){
    pause.hidden=!(running||interrupted);
    pause.textContent=(paused||interrupted)?'继续同步':'⏸ 暂停同步';
    pause.dataset.mode=(paused||interrupted)?'resume':'pause';
  }
  if(cancel)cancel.hidden=!running;
  if(form) form.classList.toggle('is-syncing', !!running);
  paintSyncFill(running?data:null);
}
function paintSyncFill(data){
  const fill=$('sync-progress-bar');
  if(!fill) return;
  const own=data?ownAcquisition(data):null;
  const running=!!(own&&(own.live||workshopTaskRunning(own.tasks)));
  fill.style.width=running?`${syncFillRatio(own)}%`:'0%';
}
function syncStatusLine(phase, stats, parsed){
  const paused=phase==='paused';
  const done=Number((stats&&stats.done)||0);
  const due=Number((stats&&stats.due)||0);
  const subscribedTotal=Number((stats&&stats.subscribed)||0);
  const finishedCount=done+Number((stats&&stats.skipped)||0);
  if(phase==='scanning') return '正在同步：已完成 0 / — 项...';
  if(phase==='syncing'||paused){
    const totalText=subscribedTotal>0?String(subscribedTotal):String(done+due);
    return `正在同步：已完成 ${finishedCount} / ${totalText} 项...`;
  }
  if(parsed&&parsed.elapsed) return `上次同步：耗时 ${parsed.elapsed}s · 跳过 ${parsed.skipped||0} 项 · 更新 ${parsed.delta||0} 项`;
  return '上次同步：—';
}
function waitingTotal(data){
  if(!data) return 0;
  if(data.live) return ((data.live.items)||[]).filter(row=>String(row.state||'')==='waiting').length;
  return waitingChanges(data).length;
}
function registeredSteamCount(){
  const app=currentAppId();
  return (S.assets||[]).filter(asset=>{
    if(String(asset.platform||'').toLowerCase()!=='steam') return false;
    if(asset.app_id!=null&&String(asset.app_id)!==''&&String(asset.app_id)!==app) return false;
    return true;
  }).length;
}
function syncLedger(data){
  const phase=data?acquisitionRunPhase(data):'idle';
  const stats=(data&&data.live&&data.live.stats)||{};
  const checkpoint=data&&data.checkpoint;
  const waiting=waitingTotal(data);
  const active=phase==='syncing'||phase==='paused';
  const due=active?Number(stats.due??0):0;
  const subscribed=Math.max(0, Number(stats.subscribed??checkpoint?.total??0), due+waiting);
  const skipped=Math.max(0, subscribed-due-waiting);
  const known=!!(data&&(data.live&&stats.subscribed!=null||checkpoint&&Number(checkpoint.total)>0));
  return {subscribed, skipped, due, waiting, registered:registeredSteamCount(), known, phase};
}
function subscribedHintText(ledger){
  const pending=ledger&&ledger.known?ledger.waiting:'—';
  const registered=ledger?ledger.registered:'—';
  return `库内已注册 ${registered} · 待下载 ${pending}`;
}
function pipelineStep(phase){
  if(phase==='scanning') return 'scan';
  if(phase==='syncing'||phase==='paused') return 'archive';
  return '';
}
function syncFillRatio(data){
  const job=(data&&data.tasks||[]).find(item=>item.state==='running');
  const stats=(data.live&&data.live.stats)||(job&&job.queue)||{};
  const total=Number(stats.subscribed||0);
  const finished=Number(stats.done||0)+Number(stats.skipped||0);
  if(total>0) return Math.max(0, Math.min(100, Math.round((finished/total)*100)));
  return Math.max(0, Math.min(100, Number(job&&job.percent)||0));
}
function clearAcquisitionSurface(){
  paintSyncStart(null);
  ['acq-kpi-subscribed','acq-kpi-skipped','acq-kpi-due','acq-kpi-queue'].forEach(id=>{const node=$(id);if(node)node.textContent='—';});
  const subscribedHint=$('acq-kpi-subscribed-hint');
  if(subscribedHint)subscribedHint.textContent='库内已注册 — · 待下载 —';
  const box=$('acquisition-tasks');
  if(box){box.innerHTML=acquisitionEmptyHtml();box.dataset.empty='true';}
  const phaseText=$('sync-foot-phase');
  const summaryText=$('sync-foot-summary');
  if(phaseText)phaseText.textContent='';
  if(summaryText)summaryText.textContent='上次同步：—';
  const note=$('acq-workshop-note');
  if(note)note.textContent='';
  const chip=$('acq-background');
  if(chip)chip.textContent='';
  const form=$('sync-form');
  if(form) delete form.dataset.workshop;
  const pipe=document.querySelector('#sync-form .acq-pipeline');
  if(pipe){pipe.classList.remove('is-running');pipe.dataset.step='';}
  paintWorkshopSource(null);
  const cover=$('acq-game-cover');
  const fallback=$('acq-game-fallback');
  if(cover){cover.hidden=true;cover.removeAttribute('src');}
  if(fallback)fallback.hidden=false;
}
function paintBackground(list){
  const node=$('acq-background');
  if(!node)return;
  const rows=(list||[]).filter(item=>String(item.game)!==String($('game').value));
  node.innerHTML=rows.map(item=>`<span>后台任务: ${escape(item.game_name||item.game)} ${item.paused?'已暂停':'正在同步'} (${item.done||0}/${item.total||0})</span> <button type="button" data-acq-game="${escape(item.game)}">点击切回</button>`).join('');
}
function paintWorkshopSource(data){
  const source=$('workshop-source');
  if(!source)return;
  const path=String((data&&data.workshop_path)||'').trim();
  source.textContent=path||(data&&data.workshop_notice)||WORKSHOP_UNCONFIGURED;
}
async function refreshAcquisition() {
  const appId=currentAppId();
  paintSyncStart(currentAcquisition());
  const context={game:appId,epoch:S.epoch};
  try {
    const payload=await rpc('acquisition',{game:appId});
    if(context.game!==currentAppId()||context.epoch!==S.epoch)return;
    if(String(payload.game)!==String(context.game)){
      paintWorkshopSource(null);
      return;
    }
    const data=ownAcquisition(payload);
    if(!data){
      paintWorkshopSource(payload);
      return;
    }
    acquisitionData=data;
    saveAcquisitionView(data);
    const archiveText=data.archive_root?'归档到 '+data.archive_root:'当前为只读，未配置可写资源环境';
    if($('import-root'))$('import-root').textContent=archiveText;
    const archiveNote=$('acq-archive-path');
    if(archiveNote)archiveNote.textContent=archiveText;
    if(S.space==='acquire')$('summary').textContent='';
    paintWorkshopSource(data);
    const title=$('acq-game-title');
    if(title)title.textContent=data.game_name||'当前游戏';
    const appBadge=$('acq-app-id');
    if(appBadge)appBadge.textContent=data.game?`AppID ${data.game}`:'';
    const cover=$('acq-game-cover');
    const fallback=$('acq-game-fallback');
    const note=$('acq-workshop-note');
    if(note){
      const notice=data.workshop_enabled?'':String(data.workshop_notice||'');
      note.textContent=notice && notice!==$('workshop-source').textContent ? notice : '';
    }
    paintBackground(data.background);
    if(cover) applyGameHeader({app_id:data.game, header_url:data.header_url, game_name:data.game_name});
    if($('import-start'))$('import-start').disabled=!data.import_allowed||acquisitionSubmitting;
    if($('import-pick'))$('import-pick').disabled=!data.import_allowed||acquisitionSubmitting;
    paintSyncStart(data);
    $('sync-note').textContent='';
    const ledger=syncLedger(data);
    const subscribedHint=$('acq-kpi-subscribed-hint');
    if(subscribedHint)subscribedHint.textContent=subscribedHintText(ledger);
    const syncJobs=(data.tasks||[]).filter(job=>job.action==='workshop-sync'||job.action==='workshop-sync-all');
    const lastSync=syncJobs[syncJobs.length-1];
    const parsed=parseSyncSummary(lastSync&&lastSync.message);
    const phaseText=$('sync-foot-phase');
    const summaryText=$('sync-foot-summary');
    const allTasks=data.tasks||[];
    const stats=(data.live&&data.live.stats)||{};
    const phase=acquisitionRunPhase(data);
    const active=phase==='scanning'||phase==='syncing'||phase==='paused';
    const setKpi=(id,value)=>{const node=$(id);if(node)node.textContent=value;};
    const dueLabel=$('acq-kpi-due-label');
    const dueHint=$('acq-kpi-due-hint');
    const queueHint=$('acq-kpi-queue-hint');
    if(phase==='scanning'){
      setKpi('acq-kpi-subscribed','--');
      setKpi('acq-kpi-skipped','--');
      setKpi('acq-kpi-due','--');
      setKpi('acq-kpi-queue','扫描中');
      if(dueLabel)dueLabel.textContent='本轮待同步';
      if(dueHint)dueHint.textContent='扫描检测中';
      if(queueHint)queueHint.textContent='比对云端与本地时间戳';
    } else if(phase==='syncing'||phase==='paused'){
      setKpi('acq-kpi-subscribed',ledger.known?ledger.subscribed:'--');
      setKpi('acq-kpi-skipped',ledger.known?ledger.skipped:'--');
      setKpi('acq-kpi-due',ledger.due);
      setKpi('acq-kpi-queue',phase==='paused'?'已暂停':'同步中');
      if(dueLabel)dueLabel.textContent='本轮待同步';
      if(dueHint)dueHint.textContent='正在写入归档';
      if(queueHint)queueHint.textContent='离开本页不会中断';
    } else {
      setKpi('acq-kpi-subscribed',ledger.known?ledger.subscribed:'—');
      setKpi('acq-kpi-skipped',ledger.known?ledger.skipped:'—');
      if(dueLabel)dueLabel.textContent='上次更新/新增';
      if(dueHint)dueHint.textContent='最近一轮';
      setKpi('acq-kpi-due',parsed.delta||'0');
      setKpi('acq-kpi-queue',data.checkpoint?.state==='interrupted'?'可续传':'空闲');
      if(queueHint)queueHint.textContent='离开本页不会中断';
    }
    const runningRows=(data.live&&data.live.items)||(lastSync&&lastSync.state==='running'&&lastSync.queue_items)||[];
    const interrupted=data.checkpoint&&(data.checkpoint.state==='interrupted'||data.checkpoint.state==='paused');
    const changes=roundChanges(data);
    const waitingIdle=data.live?[]:waitingChanges(data);
    const doneNow=(data.live&&data.live.completed_items||[]).length;
    if(doneNow!==acquisitionDoneSeen){
      acquisitionDoneSeen=doneNow;
      if(doneNow)refreshRegisteredCount();
    }
    const roundEnded=acquisitionSawRunning&&phase==='idle';
    if(roundEnded&&changes.length){
      acquisitionFilter='changes';
      acquisitionChangeKind='all';
      selectAcquisitionFilter('changes');
    }
    acquisitionSawRunning=active;
    if(roundEnded)refreshRegisteredCount();
    const setTab=(key,label,count)=>{const chip=document.querySelector(`[data-acq-filter="${key}"]`);if(chip)chip.textContent=`${label} (${count})`;};
    setTab('running','正在同步',runningRows.length||0);
    setTab('changes','本轮变更明细',changes.length);
    setTab('interrupted','已中断/可续传',(interrupted?(data.checkpoint.pending||[]).length:0)+waitingIdle.length);
    const due=Number(stats.due??runningRows.length??0);
    const done=Number(stats.done??changes.length??0);
    const subscribedTotal=Number(stats.subscribed||0);
    const paused=phase==='paused';
    const notice=data.workshop_enabled?'':(data.workshop_notice||'');
    if(phaseText){
      phaseText.textContent=phase==='scanning'
        ? '当前阶段: 正在扫描并比对订阅变更...'
        : (phase==='syncing'||paused)
          ? `当前阶段: ${paused?'已暂停':'正在写入本地归档'}`
          : notice;
    }
    if(summaryText) summaryText.textContent=syncStatusLine(phase, {subscribed:subscribedTotal, done, due, skipped:stats.skipped}, parsed);
    const pipe=document.querySelector('#sync-form .acq-pipeline');
    if(pipe){
      pipe.classList.toggle('is-running', phase!=='idle');
      pipe.dataset.step=pipelineStep(phase);
    }
    const signature=JSON.stringify([data.tasks,data.live,data.checkpoint,data.background,acquisitionFilter,acquisitionChangeKind,acquisitionQuery]);
    if(signature!==acquisitionSignature) renderAcquisitionTasks(data, phase);
  } catch(error){
    paintWorkshopSource(null);
    $('acquisition-message').textContent='读取任务失败：'+error.message;
  }
}
setInterval(()=>{if(S.space==='acquire')refreshAcquisition();},400);
function refreshRegisteredCount(){
  if(acquisitionCountRefresh||typeof rpc!=='function')return;
  acquisitionCountRefresh=true;
  rpc('library',{game:$('game').value}).then(result=>{
    if(result&&Array.isArray(result.assets)&&typeof mergeLibraryAssets==='function')mergeLibraryAssets(result.assets);
    acquisitionSignature='';
  }).catch(()=>{}).finally(()=>{acquisitionCountRefresh=false;if(S.space==='acquire')refreshAcquisition();});
}
async function submitAcquisition(action,args) {
  if(acquisitionSubmitting || S.readOnly)return;
  const context={game:$('game').value,snapshot:S.snapshot,epoch:S.epoch};
  const previousIds=new Set(S.assets.map(a=>String(a.internal_id||'')));
  acquisitionSubmitting=true;
  $('acquisition-message').textContent='任务执行中，请等待。离开此页不会取消任务。';
  refreshAcquisition();
  try {
    const result=await rpc(action,{...args,...context},true);
    if(context.game===$('game').value) {
      if(action==='pick-import-folder'||action==='pick-import-zip') {
        if(!result.cancelled){if(typeof invalidateRegistration==='function')invalidateRegistration();$('import-source').value=result.source;localArchivePaths=result.sources||[result.source];}
        $('acquisition-message').textContent=result.cancelled?'已取消目录选择，未执行导入':'已选择目录';
      } else {
        S.pinnedNewIds=registrationNewIds(previousIds,result);
        if(window.AppStore) AppStore.noteWrite('sync',{except:'acquire'});
        await refreshCommandView();
        $('acquisition-message').textContent=result.message;
      }
    }
  } catch(error) {
    if(context.game===$('game').value)$('acquisition-message').textContent='操作失败：'+error.message;
  } finally {
    acquisitionSubmitting=false;
    if(action==='workshop-sync'||action==='workshop-sync-all'||action==='workshop-sync-resume'){acquisitionSyncLock=false;acquisitionSyncGame='';}
    if(context.game!==$('game').value)$('acquisition-message').textContent='任务已结束，结果保留在原游戏的任务记录中。';
    refreshAcquisition();
  }
}
/* import-form submit is owned by registration.js (unified wizard). */
$('import-pick').onclick=()=>{
  const format=$('import-kind').value;
  const action=format==='zip'?'pick-import-zip':'pick-import-folder';
  submitAcquisition(action,{platform:$('local-platform').value,multiple:format==='zip'});
};
$('import-kind').onchange=()=>{
  localArchivePaths=[];
  $('import-source').value='';
  $('import-pick').textContent=$('import-kind').value==='zip'?'选择 Mod 压缩包':($('import-kind').value==='batch'?'选择批量父目录':'选择 Mod 文件夹');
  if(typeof updateLocalPlatform==='function')updateLocalPlatform();
  if(typeof syncPickButton==='function')syncPickButton();
};
$('import-source').oninput=()=>{localArchivePaths=[];};
$('sync-form').onsubmit=event=>{
  event.preventDefault();
  if($('sync-start').disabled||acquisitionSubmitting||acquisitionSyncLock)return;
  acquisitionSyncLock=true;
  acquisitionSyncGame=$('game').value;
  $('sync-start').disabled=true;
  $('sync-start').setAttribute('aria-disabled','true');
  submitAcquisition('workshop-sync-all',{});
};
async function controlSync(action,args){
  try{
    const result=await rpc(action,{game:$('game').value,snapshot:S.snapshot,epoch:S.epoch,...(args||{})},true);
    $('acquisition-message').textContent=result.message||'已更新同步队列';
  }catch(error){
    $('acquisition-message').textContent=error.message;
  }
  acquisitionSignature='';
  refreshAcquisition();
}
if($('sync-pause'))$('sync-pause').onclick=()=>{
  const resume=$('sync-pause').dataset.mode==='resume';
  if(resume&&!(acquisitionData&&acquisitionData.live)){
    if(acquisitionSubmitting||acquisitionSyncLock)return;
    acquisitionSyncLock=true;
    acquisitionSyncGame=$('game').value;
    submitAcquisition('workshop-sync-resume',{resume:true});
    return;
  }
  controlSync(resume?'workshop-sync-resume':'workshop-sync-pause');
};
if($('sync-cancel'))$('sync-cancel').onclick=()=>controlSync('workshop-sync-cancel');
if($('acq-change-filters'))$('acq-change-filters').onclick=event=>{
  const kind=event.target.closest('[data-change-kind]');
  if(!kind)return;
  event.preventDefault();
  acquisitionChangeKind=kind.dataset.changeKind||'all';
  acquisitionSignature='';
  if(acquisitionData){saveAcquisitionView(acquisitionData);renderAcquisitionTasks(acquisitionData, acquisitionRunPhase(acquisitionData));}
  else refreshAcquisition();
};
if($('acq-queue-search'))$('acq-queue-search').oninput=()=>{
  acquisitionQuery=$('acq-queue-search').value;
  acquisitionSignature='';
  if(acquisitionData){saveAcquisitionView(acquisitionData);renderAcquisitionTasks(acquisitionData, acquisitionRunPhase(acquisitionData));}
};
$('acquisition-tasks').onclick=async event=>{
  const kind=event.target.closest('[data-change-kind]');
  if(kind){
    event.preventDefault();
    acquisitionChangeKind=kind.dataset.changeKind||'all';
    acquisitionSignature='';
    refreshAcquisition();
    return;
  }
  const view=event.target.closest('[data-change-view]');
  if(view){
    event.preventDefault();
    const wid=String(view.dataset.changeView||'');
    const internal=String(view.dataset.changeInternal||'');
    showSpace('library');
    const asset=(S.assets||[]).find(item=> (internal&&item.internal_id===internal)||String(item.workspace_id||'')===wid||String(item.external_id||'')===wid);
    if(asset)inspect(asset);
    return;
  }
  const resume=event.target.closest('[data-sync-resume]');
  if(resume){event.preventDefault();if($('sync-pause'))$('sync-pause').click();return;}
  const pager=event.target.closest('[data-result-page]');if(pager){event.preventDefault();const id=pager.dataset.resultPage;acquisitionPages.set(id,Math.max(0,(acquisitionPages.get(id)||0)+Number(pager.dataset.delta)));refreshAcquisition();return;}
  const button=event.target.closest('[data-task-view]');
  const job=acquisitionData?.tasks.find(t=>t.id===button?.dataset.taskView);
  if(!job)return;
  if($('game').value!==job.game) await commitGameSelection(job.game);
  else await load();
  showSpace('library');
  const asset=S.assets.find(a=>a.internal_id===job.internal_id);
  if(asset)inspect(asset);
};

$('sync-game-settings').onclick=()=>$('game-settings').click();
if($('acq-register-menu'))$('acq-register-menu').onclick=event=>{
  event.stopPropagation();
  const menu=$('acq-register');
  if(!menu)return;
  menu.hidden=!menu.hidden;
  $('acq-register-menu').setAttribute('aria-expanded',menu.hidden?'false':'true');
};
document.addEventListener('click',event=>{
  const menu=$('acq-register');
  const wrap=event.target.closest&&event.target.closest('.acq-register-wrap');
  if(!menu||wrap)return;
  menu.hidden=true;
  if($('acq-register-menu'))$('acq-register-menu').setAttribute('aria-expanded','false');
});
if($('sync-browse'))$('sync-browse').onclick=()=>$('game-settings').click();
if($('acq-local-primary'))$('acq-local-primary').onclick=()=>$('acquisition-add').click();
if($('acq-local-batch'))$('acq-local-batch').onclick=()=>$('acq-batch-dir').click();
if($('acq-local-link'))$('acq-local-link').onclick=()=>$('batch-share-open').click();
if($('acq-background'))$('acq-background').onclick=event=>{
  const button=event.target.closest('[data-acq-game]');
  if(!button)return;
  commitGameSelection(button.dataset.acqGame);
};
function prepareGameSwitch(){
  if(acquisitionData) saveAcquisitionView(acquisitionData, true);
}
function applyGameSwitchView(appId){
  restoreAcquisitionView(appId);
}
if($('acq-batch-dir'))$('acq-batch-dir').onclick=()=>{
  if(typeof openRegistration!=='function')return;
  openRegistration();
  if(typeof setWizardInputMode==='function')setWizardInputMode('batch');
};
function selectAcquisitionFilter(key){
  acquisitionFilter=key;
  document.querySelectorAll('[data-acq-filter]').forEach(el=>{
    const on=el.dataset.acqFilter===key;
    el.classList.toggle('is-active',on);
    el.classList.toggle('active',on);
  });
}
function renderAcquisitionTasks(data, phase){
  acquisitionSignature=JSON.stringify([data.tasks,data.live,data.checkpoint,data.background,acquisitionFilter,acquisitionChangeKind,acquisitionQuery]);
  const box=$('acquisition-tasks');
  if(!box)return;
  const filters=$('acq-change-filters');
  if(filters){
    filters.hidden=false;
    filters.querySelectorAll('[data-change-kind]').forEach(button=>{
      button.classList.toggle('is-active', button.dataset.changeKind===acquisitionChangeKind);
    });
  }
  const lastSync=((data.tasks||[]).filter(job=>job.action==='workshop-sync'||job.action==='workshop-sync-all')).at(-1);
  let html='';
  if(acquisitionFilter==='running'){
    const source=(data.live&&data.live.items)||(lastSync&&lastSync.state==='running'&&lastSync.queue_items)||[];
    const rows=queueRowsSorted(source).filter(row=>rowMatchesList(row));
    html=rows.length?rows.map(queueRowMarkup).join(''):((acquisitionQuery||acquisitionChangeKind!=='all')?acquisitionEmptyHtml('没有匹配的 Mod',''):(phase==='scanning'?acquisitionEmptyHtml('正在扫描本地与 Steam 创意工坊变更，请稍候...',''):acquisitionEmptyHtml()));
  } else if(acquisitionFilter==='interrupted'){
    const checkpoint=data.checkpoint;
    const waiting=waitingChanges(data);
    const waitingHtml=waiting.map(row=>queueRowMarkup({
      ...row,
      id:row.workshop_id||row.id,
      name:row.title||row.name,
      state:'waiting',
      change:'new',
      message:row.message||'等待 Steam 下载完成',
    })).join('');
    const resumeHtml=(checkpoint&&(checkpoint.state==='interrupted'||checkpoint.state==='paused'))
      ? `<article class="acquisition-task" data-state="interrupted"><div><span class="badge" data-state="failed">可续传</span><strong>同步在 ${checkpoint.pending.length} 项处中断</strong><small>已完成 ${checkpoint.done.length} · 快速跳过 ${checkpoint.skipped}</small></div><p>${escape(checkpoint.message||'可以从断点继续，已完成的项不会重做。')}</p><button type="button" data-sync-resume>继续同步</button></article>`
      : '';
    html=waitingHtml+resumeHtml||acquisitionEmptyHtml('没有中断的同步');
  } else html=changesHtml(data);
  box.dataset.empty=html.includes('acq-empty')?'true':'false';
  box.innerHTML=html;
}
document.querySelectorAll('[data-acq-filter]').forEach(button=>button.onclick=()=>{
  selectAcquisitionFilter(button.dataset.acqFilter||'running');
  acquisitionSignature='';
  if(acquisitionData)refreshAcquisition();
});
function applyGameHeader(message){
  if(!message||String(message.app_id??$('game').value)!==String($('game').value)) return;
  const cover=$('acq-game-cover');
  const fallback=$('acq-game-fallback');
  if(!cover) return;
  const stored = (window.AppStore && AppStore.gameById($('game').value).cover_url) || '';
  const url=String(message.header_url||stored||'');
  if (url && window.AppStore) AppStore.setCover(message.app_id || $('game').value, url.startsWith('data:') ? url : url);
  cover.onerror=()=>{
    cover.hidden=true;
    cover.removeAttribute('src');
    if(fallback) fallback.hidden=false;
  };
  if(!url){
    if(cover.hidden&&fallback) fallback.hidden=false;
    if (typeof paintAcqLetter === 'function') paintAcqLetter(message.game_name || '');
    return;
  }
  const stamp=message.stamp||Date.now();
  const src=url.startsWith('data:')?url:(url+(url.includes('?')?'&':'?')+'t='+stamp);
  if(cover.getAttribute('src')!==src) cover.src=src;
  cover.hidden=false;
  cover.alt=message.game_name||cover.alt||'游戏封面';
  if(fallback) fallback.hidden=true;
  if(acquisitionData&&String(acquisitionData.game)===String($('game').value)) acquisitionData.header_url=src;
}
function queueCoverFallback(){
  return '<span class="acq-queue-letter" aria-hidden="true"><svg viewBox="0 0 24 24"><rect x="4" y="5" width="16" height="14" rx="2"/><circle cx="9" cy="9.5" r="1.2"/><path d="M4 16l4.2-3.2 3.1 2.4 2.4-1.8L20 17"/></svg></span>';
}
function queueCoverMarkup(row){
  const id=String(row.id||row.workshop_id||'');
  const asset=(S.assets||[]).find(item=>String(item.workspace_id||'')===id||String(item.external_id||'')===id);
  const cached=asset&&S.covers.get(asset.token);
  const src=(cached&&cached!=='error'&&cached)||row.preview_url||'';
  if(!src) return queueCoverFallback();
  return `<img class="acq-queue-cover" src="${escape(src)}" alt="">`;
}
document.addEventListener('error',event=>{
  const img=event.target;
  if(!(img instanceof HTMLImageElement)||!img.classList.contains('acq-queue-cover'))return;
  const holder=document.createElement('span');
  holder.innerHTML=queueCoverFallback();
  img.replaceWith(holder.firstElementChild);
},true);
function queueTitle(row){
  const candidates=[row&&row.title,row&&row.name,row&&row.manifest_name,row&&row.folder_name,row&&row.folder];
  for(const raw of candidates){
    const text=String(raw||'').replace(/[\u0000-\u001f\u007f-\u009f\u200b-\u200f\ufeff]/g,'').trim();
    if(text&&!/^\d+$/.test(text))return text;
  }
  const id=String((row&&(row.id||row.workshop_id))||'').trim();
  return id?`Workshop ${id}`:'Workshop';
}
function formatBytes(size){
  const value=Math.max(0, Number(size)||0);
  const kb=value/1024;
  if(kb<1024) return `${value?Math.max(1, Math.round(kb)):0} KB`;
  const mb=kb/1024;
  if(mb<1024) return `${mb.toFixed(1)} MB`;
  return `${(mb/1024).toFixed(2)} GB`;
}
function formatSizeKB(kilobytes){
  return formatBytes((Number(kilobytes)||0)*1024);
}
function queueRowsSorted(rows){
  return rows.slice().sort((a,b)=>{
    const rank=row=>String(row.state||'')==='writing'||String(row.state||'')==='running'?0:1;
    return rank(a)-rank(b);
  });
}
function queuePercent(row){
  const state=String(row.state||'');
  if(state==='queued')return 0;
  if(state==='writing'||state==='running'){
    const value=Number(row.percent);
    return Number.isFinite(value)?Math.max(10,Math.min(99,value)):10;
  }
  if(row.percent!==undefined&&row.percent!==null&&row.percent!=='') return Math.max(0, Math.min(100, Number(row.percent)||0));
  const match=String(row.message||'').match(/(\d+)\s*%/);
  if(match) return Math.max(0, Math.min(100, Number(match[1])));
  if(row.state==='success'||row.state==='updated') return 100;
  if(row.state==='paused') return 40;
  return 0;
}
function rowChangeKind(row){
  const raw=String((row&&(row.change||row.action_type))||'').toLowerCase();
  if(raw==='update'||raw==='updated') return 'updated';
  if(raw==='new'||raw==='added'||raw==='add') return 'added';
  if(String(row&&row.state||'')==='updated') return 'updated';
  if(String(row&&row.state||'')==='success') return 'added';
  return '';
}
function changeBadge(row){
  const kind=rowChangeKind(row);
  if(kind==='updated') return '<span class="badge" data-change="updated">更新</span>';
  if(kind==='added') return '<span class="badge" data-change="added">新增</span>';
  return '';
}
function rowMatchesList(row){
  const query=acquisitionQuery.trim().toLowerCase();
  if(acquisitionChangeKind!=='all'&&rowChangeKind(row)!==acquisitionChangeKind) return false;
  if(!query) return true;
  const title=queueTitle(row).toLowerCase();
  const id=String((row&&(row.id||row.workshop_id))||'').toLowerCase();
  return title.includes(query)||id.includes(query);
}
function queueRowMarkup(row){
  const state=String(row.state||'queued');
  const title=queueTitle(row);
  const size=Number(row.bytes||row.copied||0);
  let label=String(row.message||'');
  if(state==='waiting') label=label||'等待 Steam 下载完成';
  else if(state==='queued'||!label)label='等待队列中';
  else if(state==='writing'||state==='running') label=`归档写入中 · ${queuePercent(row)}%${size?` · ${formatBytes(size)}`:''}`;
  return `<article class="acquisition-task acq-queue-row" data-state="${escape(state)}"><div class="acq-queue-id">${queueCoverMarkup(row)}<div class="acq-queue-copy"><span class="acq-queue-name"><strong>${escape(title)}</strong>${changeBadge(row)}</span><small>${escape(row.id||'')}</small></div></div><div class="acq-queue-phase"><p>${escape(label)}</p><span class="acq-queue-bar"><i style="width:${queuePercent(row)}%"></i></span></div></article>`;
}
function normalizeChange(row){
  const action=row.action_type||(row.state==='updated'?'UPDATED':(row.state==='success'?'ADDED':''));
  const title=String(row.title||row.name||row.workshop_id||row.id||'');
  const id=String(row.workshop_id||row.id||'');
  return {
    workshop_id:id,title,cover_url:String(row.cover_url||row.preview_url||''),
    cover_path:String(row.cover_path||row.cover||''),action_type:action,
    finished_at:String(row.finished_at||''),size_bytes:Number(row.size_bytes||row.bytes||0),
    internal_id:String(row.internal_id||''),id,name:title,preview_url:String(row.cover_url||row.preview_url||''),
  };
}
function waitingChanges(data){
  if(data&&data.live) return [];
  const saved=data&&data.checkpoint&&data.checkpoint.changes;
  const source=Array.isArray(saved)?saved:[];
  return source.filter(row=>String(row.action_type||'').toUpperCase()==='WAITING'||String(row.state||'')==='waiting');
}
function roundChanges(data){
  const liveDone=data&&data.live&&data.live.completed_items;
  if(Array.isArray(liveDone)&&liveDone.length) return liveDone.map(normalizeChange).filter(row=>row.action_type==='ADDED'||row.action_type==='UPDATED');
  if(data&&data.live) return [];
  const saved=data&&data.checkpoint&&data.checkpoint.changes;
  if(Array.isArray(saved)&&saved.length) return saved.map(normalizeChange).filter(row=>row.action_type==='ADDED'||row.action_type==='UPDATED');
  const jobs=(data&&data.tasks||[]).filter(job=>job.state&&job.state!=='running');
  const latest=jobs[jobs.length-1];
  return ((latest&&latest.items)||[]).map(normalizeChange).filter(row=>row.action_type==='ADDED'||row.action_type==='UPDATED');
}
function changeRowMarkup(row){
  return `<article class="acquisition-task acq-change-row"><div class="acq-queue-id">${queueCoverMarkup(row)}<div class="acq-queue-copy"><span class="acq-queue-name"><strong>${escape(row.title||row.workshop_id)}</strong>${changeBadge(row)}</span><small>${escape(row.workshop_id)}</small></div></div><div class="acq-change-meta"><small>${escape(row.finished_at||'')}</small></div><button type="button" class="acq-ghost" data-change-view="${escape(row.workshop_id)}" data-change-internal="${escape(row.internal_id||'')}">在资产库查看</button></article>`;
}
function changesHtml(data){
  const all=roundChanges(data);
  if(!all.length){
    const summary=parseSyncSummary((data.checkpoint&&data.checkpoint.message)||'');
    const finished=data.checkpoint&&data.checkpoint.state==='done';
    if(finished&&(summary.skipped!==''||summary.elapsed)){
      const elapsed=summary.elapsed?`${summary.elapsed}s`:'—';
      return `<article class="acquisition-task acq-skip-card"><strong>全量已是最新，本轮快速跳过 ${escape(summary.skipped||data.checkpoint.skipped||0)} 项（耗时 ${escape(elapsed)}）</strong></article>`;
    }
    return acquisitionEmptyHtml('本轮没有新增或更新');
  }
  const rows=all.filter(rowMatchesList);
  if(!rows.length&&(acquisitionQuery||acquisitionChangeKind!=='all')) return acquisitionEmptyHtml('没有匹配的 Mod','');
  return rows.length?rows.map(changeRowMarkup).join(''):acquisitionEmptyHtml(acquisitionChangeKind==='added'?'本轮没有新增':'本轮没有更新');
}
function acquisitionEmptyHtml(title, hint){
  const body=hint===undefined?'未变化的订阅会计入快速跳过，不会出现在这个队列里。':hint;
  return `<div class="acq-empty"><span class="acq-empty-ring" aria-hidden="true"></span><strong>${escape(title||'当前没有需要同步的 Mod')}</strong>${body?`<p>${escape(body)}</p>`:''}</div>`;
}
