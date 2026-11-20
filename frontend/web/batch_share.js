let batchSharePreview=null,batchShareRegistering=false,batchShareContext=null,batchShareParseSeq=0,batchShareDebounce=null;
// Expose for WebView2 probe scenarios (not a product API).
Object.defineProperty(window,'batchSharePreview',{configurable:true,get:()=>batchSharePreview,set:v=>{batchSharePreview=v;}});
Object.defineProperty(window,'batchShareParseSeq',{configurable:true,get:()=>batchShareParseSeq});

function resetBatchShareUi(status=''){
 batchSharePreview=null;
 $('batch-share-list').innerHTML='';
 $('batch-share-counts').textContent='尚未解析';
 $('batch-share-status').textContent=status;
 $('batch-share-confirm').hidden=true;
 $('batch-share-confirm').textContent='确认批量注册';
}

function openBatchShare(){
 if(S.readOnly||batchShareRegistering||registrationBusy)return;
 if(batchShareDebounce){clearTimeout(batchShareDebounce);batchShareDebounce=null;}
 batchShareParseSeq++;
 batchShareContext={game:$('game').value,snapshot:S.snapshot,epoch:S.epoch};
 $('batch-share-game').textContent='当前游戏：'+($('game').selectedOptions[0]?.text||$('game').value);
 $('batch-share-text').value='';
 resetBatchShareUi();
 $('batch-share-parse').disabled=false;
 $('batch-share-dialog').showModal();
 $('batch-share-text').focus();
}
function closeBatchShare(){if(!batchShareRegistering)$('batch-share-dialog').close();}
$('batch-share-open').onclick=openBatchShare;
$('batch-share-close').onclick=$('batch-share-cancel').onclick=closeBatchShare;
$('batch-share-dialog').addEventListener('cancel',e=>{if(batchShareRegistering)e.preventDefault();else{batchSharePreview=null;if(batchShareDebounce){clearTimeout(batchShareDebounce);batchShareDebounce=null;}}});

function renderBatchShareRows(rows){
 const labels={nexus:'Nexus Mods',steam:'Steam 创意工坊',ready:'可注册',existing:'已存在',blocked:'无法解析',game_mismatch:'游戏不匹配',duplicate_batch:'本批重复',unsupported_url:'不支持的链接',success:'已注册',skipped:'已跳过',failed:'失败'};
 $('batch-share-list').innerHTML=(rows||[]).map(row=>`<article class="batch-share-row" data-state="${escape(row.state)}"><div><strong>${escape(labels[row.source]||row.source||'未知')} · ${escape(row.external_id||'—')}</strong><small>${escape(row.url||row.raw||'')}</small><small>${escape(row.message||row.note||labels[row.state]||row.state)}</small></div><span class="badge">${escape(labels[row.state]||row.state)}</span></article>`).join('')||'<p class="quiet">未识别到 Mod 身份</p>';
}

function invalidateBatchSharePreview(status){
 batchSharePreview=null;
 $('batch-share-confirm').hidden=true;
 if(status!=null)$('batch-share-status').textContent=status;
}

async function runBatchShareParse({auto=false}={}){
 if(S.readOnly||batchShareRegistering)return;
 const text=$('batch-share-text').value;
 if(!String(text||'').trim()){
  resetBatchShareUi(auto?'':'尚未解析');
  return;
 }
 const seq=++batchShareParseSeq;
 const context=batchShareContext={game:$('game').value,snapshot:S.snapshot,epoch:S.epoch};
 $('batch-share-parse').disabled=true;
 $('batch-share-confirm').hidden=true;
 $('batch-share-status').textContent=auto?'正在自动解析…':'正在解析…';
 try{
  const result=await rpc('batch-share-preview',{...context,text,default_source:$('batch-share-source').value});
  if(seq!==batchShareParseSeq)return;
  if(context.game!==$('game').value||context.epoch!==S.epoch)throw Error('游戏已变化，请重新打开批量注册');
  batchSharePreview=result;
  const c=result.counts||{};
  $('batch-share-counts').textContent=`识别 ${c.parsed||0} · 去重键 ${c.unique||0} · 可注册 ${c.ready||0} · 已存在 ${c.existing||0} · 待处理 ${c.blocked||0}`;
  renderBatchShareRows(result.rows||[]);
  const ready=(result.rows||[]).filter(r=>r.enabled&&(r.state==='ready'||r.state==='existing'));
  $('batch-share-confirm').hidden=!ready.length;
  $('batch-share-confirm').textContent=`确认批量注册（${ready.filter(r=>r.state==='ready').length} 新 · ${ready.filter(r=>r.state==='existing').length} 跳过）`;
  $('batch-share-status').textContent=ready.length?'预览完成，尚未注册。':'没有可提交的项目。';
 }catch(error){
  if(seq!==batchShareParseSeq)return;
  batchSharePreview=null;
  $('batch-share-confirm').hidden=true;
  $('batch-share-counts').textContent='解析失败';
  $('batch-share-list').innerHTML='';
  $('batch-share-status').textContent='解析失败：'+(error&&error.message||error);
 }finally{
  if(seq===batchShareParseSeq)$('batch-share-parse').disabled=false;
 }
}

function scheduleBatchShareParse(){
 invalidateBatchSharePreview('内容已更改，等待解析…');
 if(batchShareDebounce)clearTimeout(batchShareDebounce);
 batchShareDebounce=setTimeout(()=>{batchShareDebounce=null;runBatchShareParse({auto:true});},320);
}

$('batch-share-text').addEventListener('input',scheduleBatchShareParse);
$('batch-share-text').addEventListener('paste',()=>{queueMicrotask(scheduleBatchShareParse);});
$('batch-share-source').onchange=()=>{
 invalidateBatchSharePreview('');
 if(String($('batch-share-text').value||'').trim())scheduleBatchShareParse();
 else resetBatchShareUi();
};
$('batch-share-parse').onclick=()=>{
 if(batchShareDebounce){clearTimeout(batchShareDebounce);batchShareDebounce=null;}
 runBatchShareParse({auto:false});
};

$('batch-share-confirm').onclick=async()=>{
 if(!batchSharePreview||batchShareRegistering||S.readOnly)return;
 const context=batchShareContext;const rows=(batchSharePreview.rows||[]).filter(r=>r.enabled&&(r.state==='ready'||r.state==='existing'));
 if(!rows.length)return;
 batchShareRegistering=true;$('batch-share-confirm').disabled=true;$('batch-share-parse').disabled=true;$('batch-share-status').textContent='正在提交批量注册…';
 const previousIds=new Set(S.assets.map(a=>String(a.internal_id||'')));
 try{
  const result=await rpc('batch-share-register',{...context,preview:batchSharePreview.preview,ids:rows.map(r=>r.id)},true);
  if(context.game===$('game').value&&context.epoch===S.epoch){
   S.pinnedNewIds=registrationNewIds(previousIds,result);
   await load();
   $('acquisition-message').textContent=result.message||'批量注册完成';
   $('game-caption').textContent=result.message||'批量注册完成';
   $('batch-share-status').textContent=result.message||'完成';
   renderBatchShareRows((result.items||[]).map(item=>({...item,message:item.message,state:item.state==='success'?'success':item.state==='skipped'?'skipped':'failed'})));
   $('batch-share-confirm').hidden=true;
   if(!result.items?.some(i=>i.state==='failed'))$('batch-share-dialog').close();
  }
 }catch(error){$('batch-share-status').textContent='批量注册失败：'+error.message;$('acquisition-message').textContent='批量注册失败：'+error.message;}
 finally{batchShareRegistering=false;$('batch-share-confirm').disabled=false;$('batch-share-parse').disabled=false;await refreshAcquisition();}
};

setInterval(()=>{
 const locked=S.readOnly||batchShareRegistering||registrationBusy;
 if($('batch-share-open'))$('batch-share-open').disabled=locked;
},350);
