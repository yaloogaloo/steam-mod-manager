'use strict';
async function runInspectorOperation(action){
 if(S.readOnly||S.busy||!S.current)return;
 const asset=S.current,context={game:$('game').value,snapshot:S.snapshot,token:asset.token,internal_id:asset.internal_id},epoch=S.epoch;
 S.busy=true;drawInspector(S.current,S.details);$('results').hidden=false;$('results').textContent='正在执行…';
 try{
  const result=await rpc(action,context,true);
  if(context.game!==$('game').value||epoch!==S.epoch)return;
  if(result.cancelled){$('results').textContent='已取消，未修改';return;}
  if(!['open-source','open-offline'].includes(action)){
   S.covers.clear();await refreshCommandView();
  }
  $('results').textContent=result.message||'已打开离线页面';
 }catch(error){$('results').hidden=false;$('results').textContent='操作失败：'+error.message;}
 finally{S.busy=false;syncFavoriteControls();if(S.current)drawInspector(S.current,S.details);}
}
let deregistration=null;
function setDeregisterMessage(text){
  const node=$('deregister-message');
  node.textContent=text||'';
  node.title=text||'';
}
async function openDeregistration(){
 if(S.readOnly||S.busy||!S.current)return;
 const asset=S.current,context={game:$('game').value,snapshot:S.snapshot,token:asset.token,internal_id:asset.internal_id};
 try{
  const data=await rpc('deregister-preview',context);
  if(context.snapshot!==S.snapshot||S.current?.internal_id!==asset.internal_id)return;
  deregistration={context,data};
  const cleanupNote=data.cleanup_allowed
    ?`将删除这个 Mod 自己目录中的 ${data.cleanup_files.length} 个文件，包括本体、说明页和封面。和其他 Mod 共用的备份、创意工坊里的原文件，以及已经放进游戏目录的文件都会保留。`
    :escape(data.cleanup_reason);
  $('deregister-body').innerHTML=`<dl class="facts">${[['Mod',data.name],['游戏',data.game],['来源',data.platform+' · '+data.source_id],['部署状态',({not_deployed:'未部署',deployed:'已部署',failed:'部署失败'})[data.deploy_status]||'状态待确认'],['本地目录',data.path||'无已确认路径']].map(([k,v])=>`<dt>${escape(k)}</dt><dd>${escape(v)}</dd>`).join('')}</dl><p>从库里去掉这个 Mod 的登记、收藏、标签和合集关系。这里不会自动把它从游戏里撤出。</p><label><input type="radio" name="deregister-mode" value="keep" checked>仅注销，保留本地文件</label><p class="quiet">本机上的 Mod 文件、说明页、封面和备份都会留下。不会取消创意工坊订阅；之后再同步时，这个 Mod 可能会重新出现在库里。</p><label><input type="radio" name="deregister-mode" value="cleanup" ${data.cleanup_allowed?'':'disabled'}>注销并删除仅属于这个 Mod 的本地副本</label><p class="quiet">${cleanupNote}</p>`;
  setDeregisterMessage(data.reason);$('deregister-confirm').disabled=!data.allowed;$('deregister-dialog').showModal();
  const updateMode=()=>{
    const cleanup=document.querySelector('[name="deregister-mode"]:checked').value==='cleanup';
    const confirm=$('deregister-confirm');
    confirm.textContent=cleanup?'确认注销并删除本地副本':'确认注销，保留文件';
    confirm.classList.toggle('smm-btn-danger',cleanup);
  };
  $('deregister-body').onchange=updateMode;updateMode();
 }catch(e){$('results').hidden=false;$('results').textContent='无法注销：'+e.message;}
}
if ($('batch-deregister')) $('batch-deregister').onclick = async () => {
  if (S.readOnly || S.busy || !S.selected.size) return;
  const assets = S.assets.filter(a => S.selected.has(a.token));
  const ok = await SMM.Dialog.confirm({
    title: '批量注销',
    message: `从库中注销已勾选的 ${assets.length} 个 Mod，并保留本地文件。已部署或暂时不能注销的项会跳过。`,
    confirmText: '确认注销',
    tone: 'danger'
  });
  if (!ok || S.busy) return;
  const game = $('game').value, epoch = S.epoch, snapshot = S.snapshot;
  S.busy = true;
  let done = 0, skipped = 0;
  try {
    for (const asset of assets) {
      if (epoch !== S.epoch || game !== $('game').value) return;
      const context = {game, snapshot, token: asset.token, internal_id: asset.internal_id};
      const data = await rpc('deregister-preview', context);
      if (!data.allowed) { skipped += 1; continue; }
      await rpc('mod-deregister', {...context, version: data.version, confirm: true, keep_files: true}, true);
      done += 1;
    }
    if (epoch === S.epoch && game === $('game').value) {
      S.selected.clear();
      await refreshCommandView();
      const text = `已注销 ${done} 个 Mod${skipped ? `，跳过 ${skipped} 个` : ''}。本地文件仍保留。`;
      $('results').hidden = false;
      $('results').textContent = text;
      window.SMM?.Toast?.show(text, 'info', {key: 'batch-deregister'});
    }
  } catch (error) {
    if (epoch === S.epoch) {
      $('results').hidden = false;
      $('results').textContent = '批量注销未完成：' + error.message;
      try { await refreshCommandView(); } catch { /* list refresh is best-effort after a partial write */ }
    }
  } finally {
    S.busy = false;
    syncFavoriteControls();
  }
};
$('deregister-close').onclick=()=>{if(!S.busy)$('deregister-dialog').close();};
$('deregister-dialog').addEventListener('cancel',e=>{if(S.busy)e.preventDefault();});
$('deregister-confirm').onclick=async()=>{
 if(!deregistration||S.busy)return;const target=deregistration;S.busy=true;$('deregister-confirm').disabled=true;
 try{
  const result=await rpc('mod-deregister',{...target.context,version:target.data.version,confirm:true,keep_files:document.querySelector('[name="deregister-mode"]:checked').value==='keep'},true);
  if(target.context.game!==$('game').value)return;
  closeInspector();await refreshCommandView();$('deregister-dialog').close();$('results').hidden=false;$('results').textContent=result.message;
 }catch(e){
  setDeregisterMessage('操作未完成：'+e.message);
  if(target.context.game===$('game').value){
   try{await refreshCommandView();if(!S.assets.some(a=>a.internal_id===target.context.internal_id)){closeInspector();target.data.allowed=false;}}catch(refreshError){setDeregisterMessage('操作未完成：'+e.message+'；列表重新读取失败：'+refreshError.message);}
  }
 }
 finally{S.busy=false;syncFavoriteControls();$('deregister-confirm').disabled=!target.data.allowed;}
};
