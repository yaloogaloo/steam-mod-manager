let workbenchView='current',snapshotData=null,snapshotSelected=null,snapshotRead=0,snapshotBusy=false,snapshotEdit=null;
function selectWorkbench(view){closeDeploymentInspector(false);if(typeof closeOrderMenus==='function')closeOrderMenus();workbenchView=view;$('current-deployment-view').hidden=view!=='current';$('snapshot-view').hidden=view!=='snapshots';$('current-deployment-tab').classList.toggle('active',view==='current');$('snapshot-tab').classList.toggle('active',view==='snapshots');$('current-deployment-tab').setAttribute('aria-selected',view==='current'?'true':'false');$('snapshot-tab').setAttribute('aria-selected',view==='snapshots'?'true':'false');refreshDeployment();}
$('current-deployment-tab').onclick=()=>selectWorkbench('current');
$('snapshot-tab').onclick=()=>selectWorkbench('snapshots');

function snapshotCoverAsset(row){
 if(!row?.internal_id)return null;
 return S.assets.find(a=>a.internal_id===row.internal_id)||null;
}

function snapshotMemberMarkup(row){
 const asset=snapshotCoverAsset(row);
 if(asset)queueCover(asset);
 const status=row.status==='missing'?'missing':row.status==='extra'?'extra':'normal';
 const cover=asset
  ?`<div class="snapshot-cover" data-cover="${asset.token}">${coverMarkup(asset,'snapshot-cover-img')}</div>`
  :`<div class="snapshot-cover snapshot-cover-empty"><div class="cover-placeholder snapshot-cover-img">${icon('image')}</div></div>`;
 const detail=row.internal_id
  ?`<button type="button" data-snapshot-detail="${escape(row.internal_id)}">详情</button>`
  :`<span class="quiet">历史成员</span>`;
 return `<div class="snapshot-member" data-status="${status}"><i class="snapshot-dot ${status}" aria-hidden="true"></i>${cover}<div class="snapshot-member-text"><strong title="${escape(row.name)}">${escape(row.name)}</strong><small>${escape(row.platform||'')}</small></div>${detail}</div>`;
}

async function refreshSnapshots(){
 const serial=++snapshotRead,game=$('game').value,epoch=S.epoch;
 if(snapshotData?.game!==game){snapshotSelected=null;snapshotData=null;$('snapshot-status').textContent='';if($('snapshot-dialog').open)$('snapshot-dialog').close();}
 try{
  const data=await rpc('deployment-snapshots',{game,snapshot:S.snapshot,...(snapshotSelected===null?{}:{record_id:snapshotSelected})});
  if(serial!==snapshotRead||game!==$('game').value||epoch!==S.epoch||S.space!=='deployment'||workbenchView!=='snapshots')return;
  snapshotData=data;document.querySelector('.breadcrumb').innerHTML='工作台 <span>/</span> 部署工作台';$('summary').textContent=`${data.current_count} 个已部署 Mod · ${data.records.length} 个快照`;
  $('snapshot-create').disabled=snapshotBusy||!data.enabled;$('snapshot-create').title=data.reason||'新建快照：保存当前已部署成员集合';
  $('snapshot-list').innerHTML=data.records.map(r=>`<article class="snapshot-record ${r.id===snapshotSelected?'active':''}"><button type="button" data-snapshot-open="${r.id}"><strong>${escape(r.name)}</strong><small>${r.count} 个成员</small></button><div class="snapshot-record-actions"><button type="button" class="ghost" data-snapshot-rename="${r.id}" ${!data.enabled||snapshotBusy?'disabled':''}>重命名</button><button type="button" class="ghost" data-snapshot-update="${r.id}" ${!data.enabled||snapshotBusy?'disabled':''}>更新</button><button type="button" class="danger" data-snapshot-delete="${r.id}" ${!data.enabled||snapshotBusy?'disabled':''}>删除</button></div></article>`).join('')||'<p class="quiet">还没有部署快照。保存当前成员集合，便于日后比较。</p>';
  if(data.comparison){
   const counts=data.comparison.counts||{};
   const members=data.comparison.members||[];
   $('snapshot-comparison').innerHTML=`<div class="snapshot-comparison-heading"><h3>成员对比</h3><span>共 ${counts.total??members.length} 项</span></div><div class="snapshot-member-list">${members.map(snapshotMemberMarkup).join('')||'<p class="quiet">无成员</p>'}</div>`;
  }else{
   $('snapshot-comparison').innerHTML='<p class="quiet">选择一个快照，查看成员与当前部署的差异。</p>';
  }
 }catch(error){if(snapshotSelected!==null&&error.message.includes('快照不存在')&&serial===snapshotRead){snapshotSelected=null;return refreshSnapshots();}if(serial===snapshotRead&&game===$('game').value&&epoch===S.epoch){const text='读取失败：'+error.message;$('snapshot-status').textContent=text;window.SMM?.Toast?.show(text,'error',{key:'snapshot-status'});}}
}

function openSnapshotEditor(action,id=null){
 if(snapshotBusy||!snapshotData?.enabled)return;
 const record=id==null?null:snapshotData.records.find(r=>r.id===id);
 if(action!=='snapshot-save'&&!record)return;
 snapshotEdit={action,record_id:id,game:$('game').value,snapshot:S.snapshot,epoch:S.epoch,version:snapshotData.version};
 const titles={'snapshot-delete':'删除部署快照','snapshot-rename':'重命名快照','snapshot-update':'更新部署快照','snapshot-save':'保存当前部署快照'};
 $('snapshot-dialog-title').textContent=titles[action]||'部署快照';
 if(action==='snapshot-delete'){
  $('snapshot-dialog-note').textContent=`确认删除「${record.name}」？只删除快照及其成员关系，不删除 Mod，不改变部署状态或加载顺序。`;
 }else if(action==='snapshot-update'){
  $('snapshot-dialog-note').textContent=`将用当前已部署的 ${snapshotData.current_count} 个 Mod 替换「${record.name}」的成员集合（现有 ${record.count} 个）。不执行部署或撤出，不保存顺序。`;
 }else if(action==='snapshot-rename'){
  $('snapshot-dialog-note').textContent='更改快照显示名称。名称在当前游戏内必须唯一。';
 }else{
  $('snapshot-dialog-note').textContent=`新建快照：保存当前已部署的 ${snapshotData.current_count} 个 Mod 身份集合。不保存顺序，不覆盖同名快照。`;
 }
 const needsName=action==='snapshot-save'||action==='snapshot-rename';
 $('snapshot-name-label').hidden=!needsName;$('snapshot-name').required=needsName;$('snapshot-name').value=action==='snapshot-rename'?record.name:'';
 $('snapshot-error').textContent='';
 $('snapshot-submit').textContent=action==='snapshot-delete'?'确认删除':action==='snapshot-update'?'确认更新':action==='snapshot-rename'?'保存':'新建';
 $('snapshot-submit').disabled=false;$('snapshot-dialog').showModal();
 if(needsName)setTimeout(()=>$('snapshot-name').focus(),0);
}
$('snapshot-create').onclick=()=>openSnapshotEditor('snapshot-save');
$('snapshot-cancel').onclick=()=>{if(!snapshotBusy)$('snapshot-dialog').close();};
$('snapshot-dialog').addEventListener('cancel',event=>{if(snapshotBusy)event.preventDefault();});
$('snapshot-list').onclick=event=>{
 const b=event.target.closest('button');if(!b)return;
 if(b.dataset.snapshotOpen){closeDeploymentInspector(false);snapshotSelected=Number(b.dataset.snapshotOpen);refreshSnapshots();return;}
 if(b.dataset.snapshotRename)return openSnapshotEditor('snapshot-rename',Number(b.dataset.snapshotRename));
 if(b.dataset.snapshotDelete)return openSnapshotEditor('snapshot-delete',Number(b.dataset.snapshotDelete));
 if(b.dataset.snapshotUpdate)return openSnapshotEditor('snapshot-update',Number(b.dataset.snapshotUpdate));
};
$('snapshot-comparison').onclick=event=>{const button=event.target.closest('[data-snapshot-detail]');if(button)openDeploymentInspector(button.dataset.snapshotDetail,button);};
$('snapshot-form').onsubmit=async event=>{
 event.preventDefault();if(snapshotBusy||!snapshotEdit)return;
 const context={...snapshotEdit};snapshotBusy=true;$('snapshot-submit').disabled=true;$('snapshot-cancel').disabled=true;$('snapshot-error').textContent='正在保存…';
 try{
  const payload={...context};
  if(context.action==='snapshot-save'||context.action==='snapshot-rename')payload.name=$('snapshot-name').value;
  if(context.action==='snapshot-update')payload.confirm=true;
  const result=await rpc(context.action,payload,true);
  if(context.game===$('game').value&&context.epoch===S.epoch){
   snapshotSelected=context.action==='snapshot-delete'?null:result.record_id;
   $('snapshot-status').textContent=result.message;
   if (result.message) window.SMM?.Toast?.show(result.message, 'info', {key: 'snapshot-status'});
   $('snapshot-dialog').close();
  }
 }catch(error){if(context.game===$('game').value&&context.epoch===S.epoch)$('snapshot-error').textContent='操作失败：'+error.message;}
 finally{snapshotBusy=false;$('snapshot-submit').disabled=false;$('snapshot-cancel').disabled=false;if(S.space==='deployment'&&workbenchView==='snapshots')await refreshSnapshots();}
};
