let deploymentData=null, orderSaving=false, orderFlushQueued=false, orderDrag=null, orderRead=0;
let deploymentDetail=null, deploymentDetailRead=0;
let orderPending=null, orderSaveSeq=0, orderLocalEpoch=0;
let orderSearchHits=[], orderSearchIndex=-1, orderDropIndex=-1, orderAutoScroll=null, orderAutoScrollDelta=0;
const WH3_APP_ID='1142710';
$('deployment-nav').onclick=()=>showSpace('deployment');

function isWh3OrderWorkbench(){
  return String($('game').value)===WH3_APP_ID && !!deploymentData?.enabled;
}

function setOrderSaveStatus(state, text='', detail=''){
  const el=$('order-save-status');
  if(!el)return;
  el.dataset.state=state||'idle';
  el.textContent=text||({idle:'',saving:'保存中…',saved:'已保存',error:'保存失败'}[state]||'');
  el.title=detail||text||'';
}

function orderFeedback(message){
  // Keep #deployment-status out of layout forever — status lives in the fixed heading slot.
  const legacy=$('deployment-status');
  if(legacy){
    legacy.hidden=true;
    legacy.textContent='';
  }
  if(!message)return;
  // Projection warnings must not clobber a just-completed「已保存」status.
  if(/失败|错误|读取|投影/.test(message) && $('order-save-status')?.dataset.state!=='saved'){
    setOrderSaveStatus('error', '保存失败', message);
  }
}

function closeOrderMenus(){
  const more=$('order-more-menu');
  if(more?.matches(':popover-open')) more.hidePopover();
  const rules=$('order-rules-panel');
  if(rules?.matches(':popover-open')) rules.hidePopover();
}

function closeDeploymentInspector(restoreFocus=true){
  ++deploymentDetailRead;
  const trigger=deploymentDetail?.trigger;
  const scroll=$('deployment-list').scrollTop,comparisonScroll=deploymentDetail?.comparisonScroll;
  deploymentDetail=null;
  $('deployment-inspector').hidden=true;
  $('deployment-aside').append($('deployment-inspector'));
  syncDeploymentAside();
  document.querySelector('.deployment-body').classList.remove('inspector-open');
  $('snapshot-comparison').hidden=false;
  $('snapshot-detail-slot').hidden=true;
  $('deployment-list').scrollTop=scroll;
  if(comparisonScroll!==undefined)$('snapshot-comparison').scrollTop=comparisonScroll;
  if(restoreFocus&&trigger?.isConnected)trigger.focus({preventScroll:true});
}

function syncDeploymentAside(){
  const help=$('deployment-help-panel');
  const compact=isWh3OrderWorkbench();
  $('current-deployment-view')?.classList.toggle('order-workbench-compact', compact);
  if($('order-toolbar')) $('order-toolbar').hidden=!compact;
  if($('order-rules-toggle')) $('order-rules-toggle').hidden=!compact;
  if(help){
    // Non-WH3 keeps the approved aside help; WH3 collapses it into 规则与诊断.
    help.hidden=compact || !!deploymentDetail;
  }
  document.querySelector('.deployment-body')?.classList.toggle('list-primary', compact && !deploymentDetail);
}

function updateDeploymentCover(asset){
  if(deploymentDetail?.asset.token===asset.token)$('deployment-inspector-image').innerHTML=coverMarkup(asset,'inspector-cover');
}

function drawDeploymentInspector(){
  const {asset,data}=deploymentDetail;
  $('deployment-inspector').innerHTML=`<div class="inspector-top"><span>资产详情</span><button id="deployment-detail-close" class="icon-button" aria-label="关闭详情侧栏">${icon('close')}</button></div>${inspectorContent(asset,data,'deployment-',true)}`;
  renderInspectorDescription('deployment-inspector-description',data);
  $('deployment-detail-close').onclick=()=>closeDeploymentInspector();
}

async function openDeploymentInspector(iid,trigger){
  const asset=S.assets.find(a=>a.internal_id===iid);
  if(!asset||S.space!=='deployment')return;
  const scroll=$('deployment-list').scrollTop;
  closeDeploymentInspector(false);
  closeOrderMenus();
  const context={asset:{...asset,size:null},data:null,game:$('game').value,epoch:S.epoch,view:workbenchView,trigger,read:++deploymentDetailRead,comparisonScroll:$('snapshot-comparison').scrollTop};
  deploymentDetail=context;
  if(workbenchView==='snapshots'){
    $('snapshot-comparison').hidden=false;
    $('snapshot-detail-slot').hidden=false;
    $('snapshot-detail-slot').append($('deployment-inspector'));
  }else{
    syncDeploymentAside();
    document.querySelector('.deployment-body').classList.add('inspector-open');
  }
  $('deployment-inspector').hidden=false;
  drawDeploymentInspector();queueCover(asset);
  $('deployment-list').scrollTop=scroll;
  try{
    const data=await rpc('detail',{token:asset.token});
    if(deploymentDetail!==context||context.read!==deploymentDetailRead||context.game!==$('game').value||context.epoch!==S.epoch||S.space!=='deployment'||context.view!==workbenchView)return;
    context.data=data;context.asset.size=data.size;
    drawDeploymentInspector();
  }catch(error){
    if(deploymentDetail===context)$('deployment-inspector-description').textContent='详情读取失败：'+error.message;
  }
}

function rowsByOrder(order){
  const map=new Map((deploymentData?.rows||[]).map(row=>[row.internal_id,row]));
  return order.map(id=>map.get(id)).filter(Boolean);
}

function orderMoveTitle(canEdit, action){
  if(canEdit) return action;
  return deploymentData?.playerNote || '当前无法调整加载顺序';
}

function renderOrderRowButtons(row, i, rowsLength, canEdit, compact){
  const upTitle=escape(orderMoveTitle(canEdit, '上移'));
  const downTitle=escape(orderMoveTitle(canEdit, '下移'));
  const edgeTitle=escape(orderMoveTitle(canEdit, '调整顺序'));
  if(compact){
    return `<div class="order-buttons"><button type="button" data-order-up="${escape(row.internal_id)}" data-order-action="up" aria-label="上移" title="${upTitle}" ${!canEdit||i===0?'disabled':''}>↑</button><button type="button" data-order-down="${escape(row.internal_id)}" data-order-action="down" aria-label="下移" title="${downTitle}" ${!canEdit||i===rowsLength-1?'disabled':''}>↓</button><button type="button" class="order-more-btn" data-order-more="${escape(row.internal_id)}" data-order-action="more" aria-label="更多顺序操作" aria-haspopup="menu" aria-controls="order-more-menu" title="${canEdit?'更多':edgeTitle}" ${canEdit?'':'disabled'}>⋯</button></div>`;
  }
  const disabled=!canEdit;
  return `<div class="order-buttons"><button data-order-top="${escape(row.internal_id)}" data-order-action="top" aria-label="置顶" title="${disabled?edgeTitle:'置顶'}" ${disabled||i===0?'disabled':''}>${icon('move-top')}</button><button data-order-up="${escape(row.internal_id)}" data-order-action="up" aria-label="上移" title="${upTitle}" ${disabled||i===0?'disabled':''}>↑</button><button data-order-down="${escape(row.internal_id)}" data-order-action="down" aria-label="下移" title="${downTitle}" ${disabled||i===rowsLength-1?'disabled':''}>↓</button><button data-order-bottom="${escape(row.internal_id)}" data-order-action="bottom" aria-label="置底" title="${disabled?edgeTitle:'置底'}" ${disabled||i===rowsLength-1?'disabled':''}>${icon('move-bottom')}</button><button data-order-view="${escape(row.internal_id)}" data-order-action="view">详情</button></div>`;
}

function renderOrderList(rows){
  const data=deploymentData;
  if(!data)return;
  const scroll=$('deployment-list').scrollTop;
  const active=document.activeElement;
  const activeId=active?.closest?.('[data-order-id]')?.dataset.orderId;
  const activeAction=active?.getAttribute?.('data-order-action')||'';
  const compact=isWh3OrderWorkbench();
  $('deployment-list').innerHTML=rows.map((row,i)=>{
    const asset=S.assets.find(a=>a.internal_id===row.internal_id);
    if(asset)queueCover(asset);
    const meta=compact
      ? `${escape(row.platform||'')}${row.warning?` · <span class="order-warning">${escape(row.warning)}</span>`:''}`
      : `${escape(row.platform)} · 已部署${row.warning?`<span class="order-warning"> · ${escape(row.warning)}</span>`:''}`;
    const canEdit=!!data.enabled && !!data.backend;
    const dragTitle=escape(canEdit?'拖动调整顺序':(data.playerNote||'当前无法调整加载顺序'));
    return `<article class="deployment-row" data-order-id="${escape(row.internal_id)}" role="listitem" data-order-index="${i}"><button type="button" class="drag-handle" draggable="${canEdit?'true':'false'}" aria-label="拖动调整顺序" title="${dragTitle}" data-order-action="drag" ${canEdit?'':'disabled'}>⠿</button><span class="order-number">${i+1}</span><div class="order-cover" data-cover="${escape(row.token)}">${asset?coverMarkup(asset):''}</div><div class="order-name" title="${escape(row.name)}"><strong>${escape(row.name)}</strong><small>${meta}</small></div>${renderOrderRowButtons(row,i,rows.length,canEdit,compact)}</article>`;
  }).join('')||'<p class="quiet">当前游戏没有已部署 Mod。</p>';
  clearOrderDropIndicator();
  $('deployment-list').scrollTop=scroll;
  if(activeId){
    const focus=document.querySelector(`[data-order-id="${CSS.escape(activeId)}"] [data-order-action="${activeAction}"]`)
      || document.querySelector(`[data-order-id="${CSS.escape(activeId)}"] .drag-handle`);
    focus?.focus({preventScroll:true});
  }
  if(orderSearchHits.length) applyOrderSearchHighlight(false);
}

function applyLocalOrder(order){
  if(!deploymentData)return;
  orderLocalEpoch++;
  deploymentData={...deploymentData, order:order.slice(), rows:rowsByOrder(order)};
  renderOrderList(deploymentData.rows);
}

function requestOrderChange(order){
  if(!deploymentData?.enabled)return;
  const next=order.slice();
  if(next.length!==deploymentData.order.length || new Set(next).size!==next.length)return;
  if(next.every((id,i)=>id===deploymentData.order[i]))return;
  applyLocalOrder(next);
  // Do not keep feeding cover reads that contend for Bridge/db while saving.
  if(typeof S!=='undefined' && Array.isArray(S.coverQueue)) S.coverQueue.length=0;
  orderPending=next.slice();
  setOrderSaveStatus('saving','保存中…');
  flushOrderSave();
}

function scheduleOrderFlush(){
  // Prefer flushOrderSave directly: order-save now returns the post-write
  // version, so a separate deployment soft-refresh is not required to chain.
  if(orderSaving||!deploymentData?.enabled||!orderPending)return;
  flushOrderSave();
}

async function flushOrderSave(){
  if(orderSaving||!deploymentData?.enabled)return;
  const planned=orderPending;
  if(!planned)return;
  orderPending=null;
  const seq=++orderSaveSeq;
  const localEpoch=orderLocalEpoch;
  const context={game:$('game').value,snapshot:S.snapshot,epoch:S.epoch,version:deploymentData.version};
  orderSaving=true;
  setOrderSaveStatus('saving','保存中…');
  try{
    const result=await rpc('order-save',{...context,order:planned},true);
    if(seq!==orderSaveSeq)return;
    if(context.game!==$('game').value||context.epoch!==S.epoch||S.space!=='deployment')return;
    if(result?.version) deploymentData.version=result.version;
    if(orderPending){
      // Newer local order waiting — finally chains flush with updated version.
      return;
    }
    setOrderSaveStatus('saved','已保存', result.message||'已保存');
    // Do not await diagnose-heavy deployment refresh while orderSaving is held.
    softRefreshOrderVersion({render:localEpoch===orderLocalEpoch && !orderDrag, diagnose:false});
  }catch(error){
    if(seq!==orderSaveSeq)return;
    if(context.game===$('game').value&&context.epoch===S.epoch){
      setOrderSaveStatus('error','保存失败', error.message||'保存失败');
      orderFeedback('操作失败：'+error.message);
      // Await a version-only refresh (no WH3 Workshop diagnose) so the next
      // flush sees a fresh token without pinning orderSaving on a worker probe.
      await refreshDeployment(true, {diagnose:false});
    }
  }finally{
    orderSaving=false;
    if(orderPending) flushOrderSave();
    else if(typeof pumpCovers==='function') pumpCovers();
  }
}

async function softRefreshOrderVersion({render=true,diagnose=false}={}){
  try{
    const data=await rpc('deployment',{game:$('game').value,snapshot:S.snapshot,diagnose:!!diagnose});
    if(!deploymentData || String(data.game)!==String(deploymentData.game))return;
    // A stale refresh started before a newer save must not clobber UI while
    // flushOrderSave still owns the pipeline.
    if(orderSaving||orderPending||orderDrag)return;
    // Version is owned by order-save results and full refreshDeployment only.
    // Applying a deployment read that started before a later save would roll
    // version backward and trip「成员、顺序或投影文件已变化」on the next flush.
    deploymentData.projection_error=data.projection_error;
    deploymentData.retry_projection=data.retry_projection;
    $('order-retry').hidden=!data.retry_projection;
    if(data.projection_error) orderFeedback(data.projection_error);
    const warn=new Map((data.rows||[]).map(r=>[r.internal_id,r.warning||'']));
    deploymentData.rows=(deploymentData.rows||[]).map(r=>({...r, warning:warn.has(r.internal_id)?warn.get(r.internal_id):r.warning}));
    if(render) renderOrderList(deploymentData.rows);
  }catch(_){ /* keep optimistic UI */ }
}

const ORDER_HELP_LEAD='拖动把手，或使用上移、下移。只调整当前游戏已部署 Mod 的顺序。';
const ORDER_BY_FILENAME='当前游戏按文件名/游戏内置规则加载，无需手动排序';

function orderUsesBuiltinRules(data){
  return !data?.backend && !(data?.reason||'').includes('其它');
}

function orderPlayerNote(data){
  if(!data) return '';
  if(orderUsesBuiltinRules(data)) return ORDER_BY_FILENAME;
  if(!data.backend || !data.enabled) return data.reason || '当前无法调整加载顺序';
  const lines=[];
  if(data.order_path) lines.push('排序文件：'+data.order_path);
  if(data.projection_path) lines.push('游戏投影：'+data.projection_path);
  return lines.join('\n') || '已接入加载顺序，调整后自动保存';
}

function applyOrderCapability(data){
  if(!data) return;
  const note=orderPlayerNote(data);
  data.playerNote=note;
  const builtin=orderUsesBuiltinRules(data);
  const lead=$('deployment-help-lead');
  if(lead) lead.textContent=data.enabled ? ORDER_HELP_LEAD : (note.split('\n')[0] || ORDER_HELP_LEAD);
  const head=document.querySelector('#deployment-help-panel h3');
  if(head) head.textContent=builtin ? '无需手动排序' : (data.enabled ? '按游戏规则即时保存' : '当前无法调整顺序');
  const technical=[];
  if(data.backend && data.order_path) technical.push('排序文件：'+data.order_path);
  if(data.backend && data.projection_path) technical.push('游戏投影：'+data.projection_path);
  if($('deployment-paths')) $('deployment-paths').textContent=technical.length ? technical.join('\n') : note;
  if($('deployment-paths-inline')) $('deployment-paths-inline').textContent=builtin ? '' : technical.join('\n');
}

async function refreshDeployment(force=false, {diagnose=true}={}){
  if(workbenchView==='snapshots')return refreshSnapshots();
  const read=++orderRead,game=$('game').value,epoch=S.epoch;
  const scroll=$('deployment-list').scrollTop;
  try{
    const data=await rpc('deployment',{game,snapshot:S.snapshot,diagnose:!!diagnose});
    if(read!==orderRead||game!==$('game').value||epoch!==S.epoch||S.space!=='deployment'||workbenchView!=='current')return;
    if(orderPending && !force){
      const map=new Map((data.rows||[]).map(row=>[row.internal_id,row]));
      const rows=orderPending.map(id=>map.get(id)).filter(Boolean);
      deploymentData={...data, order:orderPending.slice(), rows};
    }else{
      deploymentData=data;
      if(force) orderPending=null;
    }
    applyOrderCapability(deploymentData);
    const note=deploymentData.playerNote||'';
    const modeLabel=!deploymentData.backend
      ? ((deploymentData.reason||'').includes('其它')?'请选择具体游戏':'无需手动排序')
      : (deploymentData.enabled?'加载顺序':'排序受限');
    $('summary').textContent=`${deploymentData.rows.length} 个已部署 Mod · ${modeLabel}`;
    document.querySelector('.breadcrumb').innerHTML='工作台 <span>/</span> 部署工作台';
    $('deployment-caption').textContent=deploymentData.enabled?'仅显示已部署 Mod · 调整顺序后自动保存':(note.split('\n')[0]||'仅显示已部署 Mod');
    $('deployment-caption').title=note||$('deployment-caption').textContent;
    if(data.projection_error) orderFeedback(data.projection_error);
    $('order-retry').hidden=!data.retry_projection;
    $('order-retry').disabled=!data.enabled;
    syncDeploymentAside();
    renderOrderList(deploymentData.rows);
    $('deployment-list').scrollTop=scroll;
  }catch(error){
    if(read===orderRead&&game===$('game').value&&epoch===S.epoch&&S.space==='deployment'&&workbenchView==='current'){
      setOrderSaveStatus('error','读取失败', error.message||'读取失败');
      orderFeedback('读取失败：'+error.message);
    }
  }
}

function moveOrder(iid, delta){
  if(!deploymentData?.enabled)return;
  const order=deploymentData.order.slice();
  const i=order.indexOf(iid);
  const j=i+delta;
  if(i<0||j<0||j>=order.length)return;
  [order[i],order[j]]=[order[j],order[i]];
  requestOrderChange(order);
}

function extremeOrder(iid, toTop){
  if(!deploymentData?.enabled)return;
  const order=deploymentData.order.filter(id=>id!==iid);
  if(toTop) order.unshift(iid); else order.push(iid);
  requestOrderChange(order);
}

function openOrderMoreMenu(iid, button){
  const menu=$('order-more-menu');
  if(!menu||!deploymentData)return;
  const i=deploymentData.order.indexOf(iid);
  const last=deploymentData.order.length-1;
  menu.innerHTML=`<button type="button" role="menuitem" data-order-menu-top="${escape(iid)}" ${i===0?'disabled':''}>移至顶部</button><button type="button" role="menuitem" data-order-menu-bottom="${escape(iid)}" ${i===last?'disabled':''}>移至底部</button><button type="button" role="menuitem" data-order-menu-view="${escape(iid)}">查看详情</button>`;
  menu.dataset.forId=iid;
  if(typeof menu.showPopover==='function'){
    const rect=button.getBoundingClientRect();
    menu.style.position='fixed';
    menu.style.left=Math.max(8, Math.min(rect.right-160, innerWidth-168))+'px';
    menu.style.top=Math.min(rect.bottom+6, innerHeight-160)+'px';
    menu.showPopover();
  }
  button.setAttribute('aria-expanded','true');
}

$('order-retry').onclick=async ()=>{
  if(!deploymentData?.enabled)return;
  orderPending=null;
  orderSaving=true;
  setOrderSaveStatus('saving','正在重试投影…');
  try{
    const result=await rpc('order-retry',{game:$('game').value,snapshot:S.snapshot,version:deploymentData.version,order:deploymentData.order},true);
    setOrderSaveStatus('saved','已保存', result.message||'投影已重试');
  }catch(error){
    setOrderSaveStatus('error','保存失败', error.message||'投影失败');
    orderFeedback('操作失败：'+error.message);
  }finally{
    orderSaving=false;
    await refreshDeployment(true);
  }
};

$('deployment-list').onclick=event=>{
  const button=event.target.closest('button'); if(!button)return;
  if(button.classList.contains('drag-handle'))return;
  const more=button.dataset.orderMore;
  if(more){ openOrderMoreMenu(more, button); return; }
  const top=button.dataset.orderTop;
  if(top){ extremeOrder(top, true); return; }
  const bottom=button.dataset.orderBottom;
  if(bottom){ extremeOrder(bottom, false); return; }
  const view=button.dataset.orderView;
  if(view){ openDeploymentInspector(view, button); return; }
  const up=button.dataset.orderUp;
  if(up){ moveOrder(up, -1); return; }
  const down=button.dataset.orderDown;
  if(down){ moveOrder(down, 1); return; }
};

$('order-more-menu').onclick=event=>{
  const item=event.target.closest('[role="menuitem"]'); if(!item||item.disabled)return;
  const top=item.dataset.orderMenuTop;
  const bottom=item.dataset.orderMenuBottom;
  const view=item.dataset.orderMenuView;
  const trigger=document.querySelector(`[data-order-more="${CSS.escape(view||top||bottom||'')}"]`);
  $('order-more-menu').hidePopover();
  if(top) extremeOrder(top, true);
  else if(bottom) extremeOrder(bottom, false);
  else if(view) openDeploymentInspector(view, trigger||item);
};

function clearOrderDropIndicator(){
  orderDropIndex=-1;
  document.querySelectorAll('.deployment-row.order-drop-before,.deployment-row.order-drop-after,.deployment-row.order-dragging')
    .forEach(el=>el.classList.remove('order-drop-before','order-drop-after','order-dragging'));
}

function updateOrderDropIndicator(clientY){
  const rows=[...document.querySelectorAll('#deployment-list .deployment-row')];
  if(!rows.length)return;
  let index=rows.length;
  for(let i=0;i<rows.length;i++){
    const rect=rows[i].getBoundingClientRect();
    if(clientY < rect.top + rect.height/2){ index=i; break; }
  }
  orderDropIndex=index;
  rows.forEach((row,i)=>{
    row.classList.toggle('order-drop-before', i===index);
    row.classList.toggle('order-drop-after', index===rows.length && i===rows.length-1);
  });
}

function stopOrderEdgeScroll(){
  if(orderAutoScroll){ clearInterval(orderAutoScroll); orderAutoScroll=null; }
  orderAutoScrollDelta=0;
}

function orderEdgeScroll(clientY){
  const list=$('deployment-list');
  const rect=list.getBoundingClientRect();
  const edge=36;
  let delta=0;
  if(clientY < rect.top + edge) delta=-18;
  else if(clientY > rect.bottom - edge) delta=18;
  if(!delta){ stopOrderEdgeScroll(); return; }
  orderAutoScrollDelta=delta;
  if(orderAutoScroll)return;
  orderAutoScroll=setInterval(()=>{ list.scrollTop += orderAutoScrollDelta; }, 16);
}

function commitOrderDrag(clientY){
  if(!orderDrag||!deploymentData?.enabled)return;
  const order=deploymentData.order.slice();
  const from=order.indexOf(orderDrag);
  if(from<0){ clearOrderDropIndicator(); stopOrderEdgeScroll(); orderDrag=null; return; }
  if(typeof clientY==='number' && clientY>0) updateOrderDropIndicator(clientY);
  let to=orderDropIndex;
  if(to<0) to=from;
  order.splice(from,1);
  if(to>from) to-=1;
  to=Math.max(0, Math.min(order.length, to));
  order.splice(to,0,orderDrag);
  clearOrderDropIndicator();
  stopOrderEdgeScroll();
  orderDrag=null;
  requestOrderChange(order);
}

function cancelOrderDrag(){
  clearOrderDropIndicator();
  stopOrderEdgeScroll();
  orderDrag=null;
}

function beginOrderPointerDrag(event, handle){
  if(!deploymentData?.enabled || (event.button!==undefined && event.button!==0))return false;
  if(!handle || handle.disabled)return false;
  const row=handle.closest('[data-order-id]');
  if(!row)return false;
  event.preventDefault?.();
  orderDrag=row.dataset.orderId;
  row.classList.add('order-dragging');
  handle.setPointerCapture?.(event.pointerId);
  closeOrderMenus();
  updateOrderDropIndicator(event.clientY);
  return true;
}

function moveOrderPointerDrag(event){
  if(!orderDrag||!deploymentData?.enabled)return;
  updateOrderDropIndicator(event.clientY);
  orderEdgeScroll(event.clientY);
}

// Pointer + mouse (primary): WebView2 CDP Input and OS mouse both map here.
$('deployment-list').addEventListener('pointerdown', event=>{
  const handle=event.target.closest('.drag-handle');
  beginOrderPointerDrag(event, handle);
});
$('deployment-list').addEventListener('mousedown', event=>{
  if(orderDrag)return;
  const handle=event.target.closest('.drag-handle');
  beginOrderPointerDrag(event, handle);
});
$('deployment-list').addEventListener('pointermove', moveOrderPointerDrag);
$('deployment-list').addEventListener('mousemove', moveOrderPointerDrag);
$('deployment-list').addEventListener('pointerup', event=>{
  if(!orderDrag)return;
  commitOrderDrag(event.clientY);
});
$('deployment-list').addEventListener('mouseup', event=>{
  if(!orderDrag)return;
  commitOrderDrag(event.clientY);
});
$('deployment-list').addEventListener('pointercancel', ()=>{
  if(!orderDrag)return;
  cancelOrderDrag();
});

// HTML5 DnD kept as a secondary path for environments that synthesize DragEvent.
$('deployment-list').ondragstart=event=>{
  if(!deploymentData?.enabled){ event.preventDefault(); return; }
  const handle=event.target.closest('.drag-handle');
  if(!handle){ event.preventDefault(); return; }
  const row=handle.closest('[data-order-id]');
  orderDrag=row?.dataset.orderId||null;
  if(!orderDrag){ event.preventDefault(); return; }
  row.classList.add('order-dragging');
  event.dataTransfer.setData('text/plain', orderDrag);
  event.dataTransfer.effectAllowed='move';
  closeOrderMenus();
};

$('deployment-list').ondragover=event=>{
  if(!orderDrag||!deploymentData?.enabled)return;
  event.preventDefault();
  event.dataTransfer.dropEffect='move';
  updateOrderDropIndicator(event.clientY);
  orderEdgeScroll(event.clientY);
};

$('deployment-list').ondrop=event=>{
  event.preventDefault();
  if(!orderDrag||!deploymentData?.enabled)return;
  commitOrderDrag(event.clientY);
};

$('deployment-list').ondragend=()=>{
  if(orderDrag) cancelOrderDrag();
};

function normalizeOrderQuery(value){
  return String(value||'').trim().toLocaleLowerCase();
}

function applyOrderSearchHighlight(scrollIntoView){
  document.querySelectorAll('.deployment-row.order-search-hit,.deployment-row.order-search-current')
    .forEach(el=>el.classList.remove('order-search-hit','order-search-current'));
  orderSearchHits.forEach((id,i)=>{
    const row=document.querySelector(`#deployment-list [data-order-id="${CSS.escape(id)}"]`);
    if(!row)return;
    row.classList.add('order-search-hit');
    if(i===orderSearchIndex) row.classList.add('order-search-current');
  });
  const count=$('order-search-count');
  if(!count)return;
  if(!orderSearchHits.length){
    count.textContent=$('order-search')?.value.trim()?'无匹配':'';
    if($('order-search-prev')) $('order-search-prev').disabled=true;
    if($('order-search-next')) $('order-search-next').disabled=true;
    return;
  }
  count.textContent=`${orderSearchIndex+1} / ${orderSearchHits.length}`;
  if($('order-search-prev')) $('order-search-prev').disabled=orderSearchHits.length<2;
  if($('order-search-next')) $('order-search-next').disabled=orderSearchHits.length<2;
  if(scrollIntoView && orderSearchIndex>=0){
    document.querySelector(`#deployment-list [data-order-id="${CSS.escape(orderSearchHits[orderSearchIndex])}"]`)
      ?.scrollIntoView({block:'nearest', behavior:'smooth'});
  }
}

function runOrderSearch(query, {keepIndex=false}={}){
  const q=normalizeOrderQuery(query);
  if($('order-search-clear')) $('order-search-clear').hidden=!q;
  if(!q||!deploymentData){
    orderSearchHits=[]; orderSearchIndex=-1; applyOrderSearchHighlight(false); return;
  }
  orderSearchHits=deploymentData.rows
    .filter(row=>String(row.name||'').toLocaleLowerCase().includes(q))
    .map(row=>row.internal_id);
  if(!orderSearchHits.length){ orderSearchIndex=-1; applyOrderSearchHighlight(false); return; }
  if(!keepIndex || orderSearchIndex<0 || orderSearchIndex>=orderSearchHits.length) orderSearchIndex=0;
  applyOrderSearchHighlight(true);
}

let orderSearchTimer=null;
if($('order-search')){
  $('order-search').oninput=()=>{
    clearTimeout(orderSearchTimer);
    orderSearchTimer=setTimeout(()=>runOrderSearch($('order-search').value), 80);
  };
  $('order-search-clear').onclick=()=>{
    $('order-search').value='';
    runOrderSearch('');
    $('order-search').focus();
  };
  $('order-search-prev').onclick=()=>{
    if(!orderSearchHits.length)return;
    orderSearchIndex=(orderSearchIndex-1+orderSearchHits.length)%orderSearchHits.length;
    applyOrderSearchHighlight(true);
  };
  $('order-search-next').onclick=()=>{
    if(!orderSearchHits.length)return;
    orderSearchIndex=(orderSearchIndex+1)%orderSearchHits.length;
    applyOrderSearchHighlight(true);
  };
}

document.addEventListener('toggle', event=>{
  if(event.target?.id==='order-more-menu' && event.newState==='closed'){
    document.querySelectorAll('.order-more-btn[aria-expanded="true"]').forEach(b=>b.setAttribute('aria-expanded','false'));
  }
}, true);
