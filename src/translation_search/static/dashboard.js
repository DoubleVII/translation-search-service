'use strict';
const $ = id => document.getElementById(id);
let token = '', busy = false, points = [];
const labels = {alert_email_delivery_failed:'告警邮件投递失败，请检查邮箱授权、CLI 和发送额度',alert_email_sent:'告警邮件已提交发送',backup_key_active:'当前使用备用密钥，请检查并更新主密钥',main_key_rejected:'主密钥被上游拒绝',backup_key_rejected:'备用密钥被上游拒绝',upstream_unavailable:'上游连续失败，服务处于降级状态',circuit_open:'上游熔断中，冷却后允许单个探测查询',cache_unavailable:'缓存不可用，查询将直接访问上游',cache_write_unavailable:'缓存写入失败，已保留上游查询结果',telemetry_storage_unavailable:'运行数据存储不可用',api_key_missing:'当前没有可用的上游密钥'};
for(const slot of ['main','backup']){labels[slot+'_balance_check_failed']=slot+' 余额心跳失败，请检查网络或密钥';labels[slot+'_balance_low']=slot+' 账户余额低，请及时充值';labels[slot+'_balance_unavailable']=slot+' 账户无可用余额';}
async function api(path, options={}) {
  const r = await fetch(path, {...options, headers:{'Authorization':'Bearer '+token,'Content-Type':'application/json'}, cache:'no-store'});
  if (!r.ok) throw Error(r.status===401?'管理员密钥错误':r.status===503?'管理服务暂不可用，请检查管理员密钥配置和数据存储':'请求失败（'+r.status+'），请检查配置值');
  return r.json();
}
function cell(tag, value) { const el=document.createElement(tag); el.textContent=String(value); return el; }
function series() {return $('chartMode').value==='peaks' ? [['peak_qps','#67a7ff','峰值 QPS'],['peak_active','#55d7a0','峰值并发']] : [['requests','#67a7ff','查询'],['cache','#55d7a0','缓存'],['errors','#ff7885','失败'],['stale','#efbb5b','过期降级']];}
function draw() {
  const canvas=$('chart'), dpr=window.devicePixelRatio||1, width=canvas.clientWidth, height=280;
  canvas.width=width*dpr; canvas.height=height*dpr;
  const ctx=canvas.getContext('2d'); ctx.scale(dpr,dpr); ctx.clearRect(0,0,width,height);
  const left=48,right=12,top=16,bottom=32,w=width-left-right,h=height-top-bottom;
  const max=Math.max(4,Math.ceil(Math.max(0,...points.flatMap(p=>series().map(([field])=>p[field]||0)))/4)*4);
  ctx.font='11px system-ui'; ctx.strokeStyle='#293e59';ctx.fillStyle='#9eafc6';
  for(let i=0;i<=4;i++){const y=top+h*i/4;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(width-right,y);ctx.stroke();ctx.fillText((max*(1-i/4)).toFixed(0),4,y+4);}
  for(const [field,color] of series()) {
    ctx.beginPath();ctx.strokeStyle=color;points.forEach((p,i)=>{const x=left+w*i/Math.max(1,points.length-1),y=top+h*(1-(p[field]||0)/max);if(i)ctx.lineTo(x,y);else ctx.moveTo(x,y);});ctx.stroke();
  }
  if(points.length){ctx.fillStyle='#9eafc6';ctx.fillText(new Date(points[0].time*1000).toLocaleString(),left,height-7);ctx.textAlign='right';ctx.fillText(new Date(points.at(-1).time*1000).toLocaleString(),width-right,height-7);}
}
async function refresh() {
  if(!token||busy)return;busy=true;const session=token;
  try {
    const s=await api('/admin/status?minutes='+$('range').value), t=s.totals;if(session!==token)return;
    $('state').textContent=s.status==='ok'?'运行正常':'服务降级';
    $('message').textContent='最后更新：'+new Date().toLocaleString()+' · 峰值 QPS 按自然秒统计；时间线按分钟聚合。';
    $('alerts').replaceChildren(...Object.entries(s.alerts).map(([key,a])=>{const el=cell('div',(labels[key]||key)+' · '+new Date(a.since*1000).toLocaleString());el.className='alert';return el;}));
    const cards=[['累计逻辑查询',t.requests||0],['峰值 QPS',s.peak_qps],['当前 / 峰值并发',s.active+' / '+s.peak_active],['缓存命中率',(s.cache_hit_ratio*100).toFixed(1)+'%'],['失败 / 过期降级',(t.errors||0)+' / '+(t.stale||0)],['排队 / 容量',s.pending+' / '+s.max_pending],['平均耗时',((t.latency_seconds||0)/Math.max(1,(t.requests||0)-(s.active||0))).toFixed(3)+' s'],['客户端 HTTP 请求 / 错误',(t.http_requests||0)+' / '+(t.http_errors||0)],['DeepSeek 搜索调用次数',t.upstream_attempts||0],['合并复用查询',t.coalesced||0],['缓存总条目',s.cache?.available?s.cache.total:'暂不可用'],['有效 / 过期缓存',s.cache?.available?s.cache.fresh+' / '+s.cache.expired:'暂不可用']];
    $('cards').replaceChildren(...cards.map(([label,value])=>{const el=cell('div',label);el.className='card';el.append(cell('strong',value));return el;}));
    const balanceLabels={ok:'心跳正常',pending:'等待检查',unconfigured:'未配置',network_error:'网络异常',authentication_error:'认证失败',http_error:'HTTP 错误',invalid_response:'响应格式错误'};
    $('balances').replaceChildren(...Object.entries(s.balances||{}).map(([slot,b])=>{const el=document.createElement('div');el.className='card';el.append(cell('strong',slot+' · '+(balanceLabels[b.status]||b.status)));if(b.status==='ok')el.append(cell('p',b.is_available===false?'账户无可用余额':b.low?'账户余额低':'账户余额充足'));el.append(cell('p','网络：'+(b.network_reachable===true?'可达':b.network_reachable===false?'不可达':'待检测')+' · HTTP '+(b.http_status??'—')+' · '+(b.latency_seconds==null?'—':(b.latency_seconds*1000).toFixed(0)+' ms')));if(b.is_available!==undefined)el.append(cell('p','账户可用：'+(b.is_available?'是':'否')));for(const row of b.balance_infos||[])el.append(cell('p',row.currency+' 总余额 '+row.total_balance+' · 赠金 '+row.granted_balance+' · 充值 '+row.topped_up_balance+' · 预警阈值 '+(row.threshold??'—')));el.append(cell('p','最近检查：'+(b.checked_at?new Date(b.checked_at*1000).toLocaleString():'—')+' · 最近成功：'+(b.last_success?new Date(b.last_success*1000).toLocaleString():'—')+(b.stale?' · 数据已过期':'')));return el;}));
    $('keyStatus').textContent='当前密钥：'+s.runtime.active_slot+' · main：'+(s.runtime.main_configured?'已配置':'未配置')+' · backup：'+(s.runtime.backup_configured?'已配置':'未配置')+' · 熔断：'+s.runtime.circuit;
    for(const input of $('config').elements)if(input.name&&input.type==='number')input.placeholder=String(s.runtime[input.name]??'');
    $('events').replaceChildren(...s.events.map(e=>{const row=document.createElement('tr');[new Date(e.time*1000).toLocaleString(),labels[e.code]||e.code,e.status??'—',e.slot??'—'].forEach(v=>row.append(cell('td',v)));return row;}));
    points=s.history;draw();
  }catch(e){if(session!==token)return;$('state').textContent='连接异常';$('message').textContent=e.message;}finally{busy=false;}
}
$('login').addEventListener('submit',e=>{e.preventDefault();token=$('token').value;refresh();});
$('logout').addEventListener('click',()=>{token='';$('token').value='';$('config').reset();$('cards').replaceChildren();$('balances').replaceChildren();$('events').replaceChildren();$('alerts').replaceChildren();points=[];draw();$('state').textContent='已退出';$('message').textContent='管理员会话已清除';});
$('range').addEventListener('change',refresh);
$('chartMode').addEventListener('change',()=>{$('legend').textContent=$('chartMode').value==='peaks'?'每分钟内的峰值：蓝色 QPS · 绿色并发':'每分钟：蓝色查询 · 绿色缓存 · 红色失败 · 黄色过期降级';draw();});
$('config').addEventListener('submit',async e=>{e.preventDefault();if(!token){$('message').textContent='请先连接管理员会话';return;}const body={};for(const [k,v] of new FormData(e.target))if(v!=='')body[k]=['active_slot','deepseek_api_key','deepseek_backup_api_key'].includes(k)?v:Number(v);if(!Object.keys(body).length)return;$('save').disabled=true;try{await api('/admin/config',{method:'PATCH',body:JSON.stringify(body)});e.target.reset();await refresh();$('message').textContent='配置已持久化并生效';}catch(err){$('message').textContent=err.message;}finally{$('save').disabled=false;}});
$('chart').addEventListener('mousemove',e=>{if(!points.length)return;const rect=e.target.getBoundingClientRect(),i=Math.max(0,Math.min(points.length-1,Math.round((e.clientX-rect.left-48)/(rect.width-60)*(points.length-1)))),p=points[i];$('chartHint').textContent=new Date(p.time*1000).toLocaleString()+' · '+series().map(([field,color,label])=>label+' '+(p[field]||0)).join(' · ');});
window.addEventListener('resize',draw);setInterval(refresh,5000);
