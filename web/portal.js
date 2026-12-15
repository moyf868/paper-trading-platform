(() => {
  'use strict';
  const teacher = location.pathname === '/teacher';
  const portalRole = teacher ? 'teacher' : 'student', csrfStorageKey = 'paper-csrf-' + portalRole;
  const $ = id => document.getElementById(id);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, x => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[x]));
  const pretty = x => JSON.stringify(x, null, 2);
  let user, contract, account, csrf = sessionStorage.getItem(csrfStorageKey) || '', active = teacher ? 'overview' : 'positions';
  let weights = {}, targetPage = 0, historyPage = 0, fillsPage = 0, classes = [], aggregateRows = [], busy = false, selectedSignal = null;
  let settlementsPage=0, refreshError='';
  const labels = {overview:'全班汇总',positions:'持仓与盈亏',submit:'提交目标',api:'API 接入',history:'历史提交',fills:'成交记录',equity:'小时成绩',data:'数据中心'};
  $('role-title').textContent = teacher ? '教师端' : '学生端';
  $('login-title').textContent = teacher ? '教师登录' : '学生登录';
  const table = (headers, rows) => rows.length ? `<table><thead><tr>${headers.map(h=>`<th>${esc(h)}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>` : '<p class="empty">暂无记录</p>';
  const number = v => v == null ? '—' : Number(v).toLocaleString('zh-CN',{maximumFractionDigits:8}); // display only
  const date = v => v ? new Date(v).toLocaleString('zh-CN',{hour12:false}) : '—';
  function message(text) {$('message').textContent = text;}
  async function api(path, options={}) {
    const response = await fetch(path, {credentials:'same-origin',...options,headers:{'Content-Type':'application/json','X-CSRF-Token':csrf,'X-Portal-Role':portalRole,...options.headers}});
    let data; try {data=await response.json();} catch {throw new Error('服务器未返回有效 JSON');}
    if(!response.ok) {const error=new Error(data.code || '请求失败');error.status=response.status;error.data=data;throw error;}
    return data;
  }
  async function status() {
    try {
      const r = await fetch('/health/ready'); const s = await r.json();
      const reasons={PM_MAXIMUM_NEGATIVE_RULE_UNVERIFIED:'最大负余额规则未核验',PM_END_TO_END_ACCEPTANCE_PENDING:'PM 完整流程待验收',PM_POSITION_ASSUMPTION_POLICY_UNREVIEWED:'清算接管边界待核验'};
      const pending=(s.pm_blockers||[]).filter(r=>r.startsWith('PUBLIC_RULE_UNAVAILABLE:')).length;
      const pm=[...(pending?[`${pending} 项公共规则待补齐（见数据中心）`]:[]),...(s.pm_blockers||[]).filter(r=>!r.startsWith('PUBLIC_RULE_UNAVAILABLE:')).map(r=>reasons[r]||r)].join('、');
      $('service-banner').textContent = s.synthetic ? `开发沙盒 · 合成行情和测试费率 · ${s.status === 'running' ? '运行中' : '服务不可用'}` : `真实 Binance 盘口 · ${s.status==='outage'?'故障停服，等待 Admin 核对恢复':s.ready?(s.pm_live_status==='course_fixed_profile'?'Alpha / 永续课程模拟交易已开放':'Alpha 模拟交易已开放'):'暂不可交易'} · ${s.tradable_products||0} 个输入就绪 / ${s.unavailable_products||0} 个待数据或费率核验 · ${pm?'永续：'+pm:'永续使用全班统一的固定课程规则'}`;
      if(!s.synthetic&&!s.ready){$('send-signal').disabled=true;$('contract-info').textContent=`暂不可提交：${(s.blockers||[]).join('、')}`;}
    } catch {$('service-banner').textContent='服务连接中断；无法提交或刷新业务数据。';}
  }
  function nav() {
    const items = teacher ? (account?['overview','data','positions','history','fills','equity']:['overview','data']) : ['positions','data','submit','api','history','fills','equity'];
    $('navigation').innerHTML = items.map(id=>`<button data-nav="${id}" class="${active===id?'active':''}">${labels[id]}</button>`).join('');
    document.querySelectorAll('.pane').forEach(p=>p.classList.toggle('active',p.id===active));
    $('page-title').textContent = active==='data'?'数据中心':teacher ? (active==='overview'?'全班账户与持仓':`学生 ${account}`) : '我的统一账户';
  }
  async function enter() {
    user=await api('/api/v3/me');
    if(teacher ? !['teacher','admin'].includes(user.role) : user.role!=='student') {throw new Error(`这个入口仅供${teacher?'教师':'学生'}使用，请使用对应入口登录。`);}
    const session=await api('/api/v3/session/csrf');csrf=session.csrf;sessionStorage.setItem(csrfStorageKey,csrf);
    account=teacher?null:user.account_id;
    $('login-panel').hidden=true;$('workspace').hidden=false;$('logout').hidden=false;
    $('identity').textContent=`${user.email} · ${user.course_id}`;
    $('admin-service').hidden=!(teacher&&user.role==='admin');
    window.PaperDataCenter.mount({api,user,notify:message});
    nav(); if(!teacher) {try{await loadContract();}catch(e){$('send-signal').disabled=true;$('preview').disabled=true;$('copy-api').disabled=true;$('curl-example').textContent='当前无法取得提交契约，请查看顶部服务状态。恢复后点击“更新提交契约”取得完整 API 请求。';message('提交契约暂不可用：'+e.message);}}
    await refresh();
  }
  $('login-form').addEventListener('submit',async event=>{
    event.preventDefault();$('login-result').textContent='登录中…';
    try {const data=await api('/api/v3/login',{method:'POST',body:pretty({email:$('email').value,key:$('key').value})});csrf=data.csrf;sessionStorage.setItem(csrfStorageKey,csrf);$('key').value='';await enter();$('login-result').textContent='';}
    catch(error){$('login-result').textContent=error.message;}
  });
  $('logout').onclick=async()=>{try{await api('/api/v3/logout',{method:'POST',body:'{}'});}finally{sessionStorage.removeItem(csrfStorageKey);location.reload();}};
  async function changeService(next){
    const reason=$('service-reason').value.trim();
    if(!reason){$('service-action-result').textContent='请填写操作原因。';return;}
    $('service-stop').disabled=true;$('service-resume').disabled=true;
    try{const result=await api('/api/v3/admin/service',{method:'POST',body:pretty({status:next,reason})});$('service-action-result').textContent=`已记录操作：${result.status}；服务版本 ${result.service_epoch}`;await status();await refresh();}
    catch(e){$('service-action-result').textContent=e.message;}
    finally{$('service-stop').disabled=false;$('service-resume').disabled=false;}
  }
  $('service-stop').onclick=()=>changeService('outage');$('service-resume').onclick=()=>changeService('running');
  async function loadContract() {
    contract=await api(`/api/v3/accounts/${encodeURIComponent(account)}/signal-contract`);
    $('preview').disabled=false;$('copy-api').disabled=false;
    weights=Object.fromEntries(contract.instruments.map(i=>[i.id,weights[i.id]||'0']));
    $('signal-id').value=`${account}-${crypto.randomUUID()}`;
    $('contract-info').textContent=`共 ${contract.instruments.length} 个产品，${contract.instruments.filter(i=>!i.zero_only).length} 个可提交 · 下一序号 ${contract.last_sequence+1} · 研究截止 ${date(contract.data_cutoff_at)} · 下一次提交 ${date(contract.next_allowed_at)}`;
    $('send-signal').disabled=!contract.intake; targetPage=0;renderTargets();
    $('curl-example').textContent=`curl -X POST '${location.origin}/api/v3/signals' \\\n  -H 'Authorization: Bearer YOUR_PLATFORM_KEY' \\\n  -H 'Content-Type: application/json' \\\n  --data-binary @signal.json\n\n先 GET /api/v3/accounts/${account}/signal-contract 获取完整币池和当前版本。`;
  }
  function renderTargets() {
    if(!contract)return;
    const search=$('instrument-search').value.toLowerCase();
    const list=contract.instruments.filter(i=>i.id.toLowerCase().includes(search));
    const count=Math.max(1,Math.ceil(list.length/50));targetPage=Math.min(targetPage,count-1);
    const unavailable = {MISSING_CLOSED_HOUR:'缺少最新 1h K 线',ALPHA_FEE_NOT_VERIFIED:'该网络费率待核验',ALPHA_FEE_IDENTITY_MISSING:'链和合约身份待核验',UM_SERVER_VALIDATION_PENDING:'永续待服务器验证'};
    $('target-table').innerHTML=table(['产品','市场 / 费率','状态','目标权益百分比'],list.slice(targetPage*50,targetPage*50+50).map(i=>[esc(i.id)+(i.alpha_identity?.symbol?`<br>${esc(i.alpha_identity.symbol)}`:''),esc(i.market==='alpha'?'Alpha 现货':i.market==='um'?'USDT 永续':'已退出币池')+(i.fee_rule?`<br>${esc(number(Number(i.fee_rule.rate)*100))}% · ${i.fee_rule.charge==='quote'?'USDT 扣费':'收到资产扣费'}`:''),esc(i.zero_only?(i.unavailable_reasons||[]).map(r=>unavailable[r]||r).join('；')||'仅可归零':'可提交'),`<input inputmode="decimal" aria-label="${esc(i.id)} 目标百分比" data-weight="${esc(i.id)}" value="${esc(weights[i.id])}" ${i.zero_only?'readonly':''}>`]));
    $('target-page').textContent=`${targetPage+1} / ${count} 页 · 未显示产品也会完整提交`;
    $('target-prev').disabled=targetPage===0;$('target-next').disabled=targetPage>=count-1;
  }
  function percentWeight(raw) {
    if(!/^-?(?:0|[1-9]\d*)(?:\.\d{1,10})?$/.test(raw))throw new Error('百分比须为普通十进制，最多 10 位小数。');
    const negative=raw.startsWith('-');const [whole,part='']=raw.replace(/^-/,'').split('.');
    const digits=(whole+part).padStart(part.length+3,'0');const split=digits.length-part.length-2;
    let result=digits.slice(0,split).replace(/^0+(?=\d)/,'')+'.'+digits.slice(split);result=result.replace(/0+$/,'').replace(/\.$/,'');
    return (negative&&result!=='0'?'-':'')+result;
  }
  function payload() {
    if(!contract)throw new Error('请先更新提交契约');
    const current=new Date().toISOString();
    return {schema_version:'3',account_id:account,account_mode:'portfolio_margin',strategy_id:contract.strategy_id,strategy_version:contract.strategy_version,rule_version:contract.rule_version,
      signal_id:$('signal-id').value,sequence:contract.last_sequence+1,data_snapshot_id:contract.data_snapshot_id,universe_version:contract.universe_version,data_cutoff_at:contract.data_cutoff_at,
      generated_at:current,valid_from:current,expires_at:new Date(Date.now()+30*60000).toISOString(),status:'target',targets:contract.instruments.map(i=>({instrument_id:i.id,weight:percentWeight(weights[i.id]||'0')}))};
  }
  $('target-table').addEventListener('input',e=>{if(e.target.dataset.weight)weights[e.target.dataset.weight]=e.target.value;});
  $('instrument-search').oninput=()=>{targetPage=0;renderTargets();};
  $('target-prev').onclick=()=>{targetPage--;renderTargets();};$('target-next').onclick=()=>{targetPage++;renderTargets();};
  $('refresh-contract').onclick=()=>loadContract().catch(e=>message(e.message));
  $('preview').onclick=()=>{try{$('request-preview').textContent=pretty(payload());$('request-preview').hidden=false;}catch(e){message(e.message);}};
  $('copy-api').onclick=async()=>{try{await navigator.clipboard.writeText(pretty(payload()));message('完整请求已复制，保存为 signal.json 后通过 API 提交。');}catch(e){message(e.message);}};
  let lastSubmitted=null;
  $('send-signal').onclick=async()=>{
    const button=$('send-signal');button.disabled=true;
    try {
      // Preserve the identical body after an uncertain network result; never mutate a retry's time.
      const currentId=$('signal-id').value;
      const body=lastSubmitted?.signal_id===currentId?lastSubmitted:payload();lastSubmitted=body;
      const receipt=await api('/api/v3/signals',{method:'POST',body:pretty(body)});
      message(`${receipt.duplicate?'已查询原回执':'目标已接收'}：${receipt.signal_id}；执行结果会自动更新。`);
      await loadContract();lastSubmitted=null;active='history';historyPage=0;nav();await refresh();
    }catch(e){message(`${e.message}。若网络中断，可直接重试同一信号；若需改变目标，请更新提交契约取得新 ID。`);}
    finally{button.disabled=contract?!contract.intake:false;}
  };
  async function positions() {
    const s=await api(`/api/v3/accounts/${encodeURIComponent(account)}/summary`);
    $('metrics').innerHTML=[['参考总权益',s.valuation?.equity],['净盈亏',s.valuation?.net_pnl],['统一现金',s.state.cash],['未实现盈亏',s.valuation?.unrealized]].map(([label,value])=>`<div class="metric"><span>${label} / USDT</span><strong>${esc(number(value))}</strong></div>`).join('');
    $('valuation-note').textContent=`最新持仓 × ${date(s.valuation_at)} 的小时估值价，${s.valuation_stale?'行情已过期':'仅供当前持仓参考'}。累计资金费 ${number(s.state.funding)} U / 利息 ${number(s.state.interest||'0')} U / 清算费用 ${number(s.state.liquidation_fees||'0')} U。${s.pm_status?'PM：'+(s.pm_status.report?.status||s.pm_status.action)+'，检查于 '+date(s.pm_status.checked_at):'当前无 PM 风险报告'}。历史小时成绩在单独页面。`;
    $('position-table').innerHTML=table(['产品','实际数量','平均成本'],Object.entries(s.state.positions).filter(([,p])=>p.quantity!=='0').map(([id,p])=>[esc(id),esc(p.quantity),esc(p.average)]));
    if(!teacher&&contract){contract.intake=s.intake;$('send-signal').disabled=!s.intake;}
  }
  function renderClasses() {
    const query=$('student-search').value.toLowerCase();
    $('class-table').innerHTML=table(['学生','参考权益','净盈亏','持仓产品数','最近序号','操作'],classes.filter(s=>(s.account_id+' '+s.email).toLowerCase().includes(query)).map(s=>[
      `<button data-student="${esc(s.account_id)}">${esc(s.account_id)}</button><br>${esc(s.email)}`,esc(number(s.valuation?.equity)),esc(number(s.valuation?.net_pnl)),String(Object.values(s.state.positions).filter(p=>p.quantity!=='0').length),String(s.last_sequence),`<button data-student="${esc(s.account_id)}" data-history="1">查看历史</button> <button data-intake="${esc(s.account_id)}" data-enabled="${s.intake?'0':'1'}">${s.intake?'关闭新提交':'开放新提交'}</button>`]));
    $('aggregate-table').innerHTML=table(['产品','多头数量','空头数量','净数量','持仓人数'],aggregateRows.map(t=>[esc(t.instrument_id),number(t.long),number(t.short),number(t.net),String(t.accounts)]));
  }
  $('student-search').oninput=renderClasses;
  async function history() {
    const rows=(await api(`/api/v3/accounts/${encodeURIComponent(account)}/signals?offset=${historyPage*20}&limit=20`)).items;
    $('signal-table').innerHTML=table(['接收时间','信号','来源','序号','状态'],rows.map(r=>[esc(date(r.received_at)),`<button data-signal="${esc(r.signal_id)}">${esc(r.signal_id)}</button>`,esc(r.source_channel),String(r.sequence),esc(r.status)]));
    $('history-page').textContent=`第 ${historyPage+1} 页`;$('history-prev').disabled=!historyPage;$('history-next').disabled=rows.length<20;
    if(selectedSignal)await detail(selectedSignal);
  }
  async function detail(signalId) {
    selectedSignal=signalId;const data=await api(`/api/v3/accounts/${encodeURIComponent(account)}/signals/${encodeURIComponent(signalId)}`);
    $('detail-panel').hidden=false;$('signal-detail').textContent=pretty(data);
    $('order-table').innerHTML=table(['产品','状态','成交量','均价','失败原因','盘口证据'],data.orders.map(o=>[esc(o.instrument_id),esc(o.status),esc(o.result.quantity),esc(o.result.average||'—'),esc(o.result.failure||'—'),o.execution_snapshot_id?`<button data-evidence="${esc(o.execution_snapshot_id)}">查看单份盘口</button>`:'无需调仓']));
  }
  async function fills() {
    const rows=(await api(`/api/v3/accounts/${encodeURIComponent(account)}/fills?offset=${fillsPage*20}&limit=20`)).items;
    $('fill-table').innerHTML=table(['时间','产品 / 原因','成交量 / 净变动','均价','手续费 / 清算费','证据'],rows.map(r=>[esc(date(r.effective_at)),`${esc(r.instrument_id)}<br>${esc(r.system_action||'学生目标')}`,`${esc(r.fill.quantity)} / ${esc(r.fill.net_quantity_change)}`,esc(r.fill.price),`${esc(r.fill.fee_amount)} ${esc(r.fill.fee_asset)} / ${number(r.fill.liquidation_fee_usdt||'0')} U`,`<button data-evidence="${esc(r.evidence_hash)}">复核盘口</button>`]));
    $('fills-page').textContent=`第 ${fillsPage+1} 页`;$('fills-prev').disabled=!fillsPage;$('fills-next').disabled=rows.length<20;
    const settlements=(await api(`/api/v3/accounts/${encodeURIComponent(account)}/settlements?offset=${settlementsPage*20}&limit=20`)).items;
    $('settlement-table').innerHTML=table(['生效时间','入账时间','类型','金额 / USDT','版本'],settlements.map(r=>[esc(date(r.effective_at)),esc(date(r.recorded_at)),esc(r.kind==='funding'?'资金费':r.kind==='interest'?'利息':r.kind),esc(number(r.amount)),String(r.revision||1)]));
    $('settlements-page').textContent=`第 ${settlementsPage+1} 页`;$('settlements-prev').disabled=!settlementsPage;$('settlements-next').disabled=settlements.length<20;
  }
  async function equity() {
    const rows=(await api(`/api/v3/accounts/${encodeURIComponent(account)}/equity`)).items;
    const latest=new Map();rows.forEach(r=>{if(!latest.has(r.cutoff_ms))latest.set(r.cutoff_ms,r);});const points=[...latest.values()].sort((a,b)=>a.cutoff_ms-b.cutoff_ms);
    $('equity-table').innerHTML=table(['小时截止','权益','净盈亏','报告版本'],points.slice().reverse().map(r=>[esc(date(r.cutoff_ms)),esc(number(r.equity)),esc(number(r.net_pnl)),esc(r.id.slice(-12))]));
    if(points.length<2){$('equity-chart').textContent='至少有两个已发布小时点后显示曲线，不插入演示收益。';return;}
    const values=points.map(p=>Number(p.equity)),min=Math.min(...values),span=Math.max(...values)-min||1;
    $('equity-chart').innerHTML=`<svg viewBox="0 0 900 180" role="img" aria-label="已发布小时权益曲线"><polyline points="${values.map((v,i)=>`${i*900/(values.length-1)},${160-(v-min)/span*140}`).join(' ')}"/></svg>`;
  }
  async function refresh() {
    if(!user||busy)return;busy=true;
    try {
      if(active==='data'){await window.PaperDataCenter.refresh();}
      else if(teacher&&active==='overview'){const data=await api(`/api/v3/teacher/courses/${encodeURIComponent(user.course_id)}/accounts`);classes=data.items;aggregateRows=data.positions_aggregate;renderClasses();}
      else if(account){if(active==='positions'||active==='submit')await positions();else if(active==='history')await history();else if(active==='fills')await fills();else if(active==='equity')await equity();}
      $('updated').textContent=`最近读取 ${new Date().toLocaleTimeString('zh-CN')}`;
      if(refreshError&&$('message').textContent===refreshError)message('');
      refreshError='';
    }catch(e){refreshError=`${e.message} · 保留上次显示的数据，尚未成功刷新。`;message(refreshError);}
    finally{busy=false;}
  }
  document.addEventListener('click',async event=>{
    const target=event.target.closest('button');if(!target)return;
    try{
      if(target.dataset.nav){active=target.dataset.nav;nav();await refresh();}
      if(target.dataset.student){account=target.dataset.student;selectedSignal=null;historyPage=0;fillsPage=0;active=target.dataset.history?'history':'positions';nav();await refresh();}
      if(target.dataset.intake){await api(`/api/v3/teacher/accounts/${encodeURIComponent(target.dataset.intake)}/intake`,{method:'POST',body:pretty({enabled:target.dataset.enabled==='1'})});message('已更新新信号提交权限；现有持仓与已接受计划保持原有处理。');await refresh();}
      if(target.dataset.signal)await detail(target.dataset.signal);
      if(target.dataset.evidence){await window.PaperDataCenter.showBook(target.dataset.evidence);}
    }catch(e){message(e.message);}
  });
  [['history-prev',()=>historyPage--],['history-next',()=>historyPage++],['fills-prev',()=>fillsPage--],['fills-next',()=>fillsPage++]].forEach(([id,change])=>{$(id).onclick=()=>{change();refresh();};});
  [['settlements-prev',()=>settlementsPage--],['settlements-next',()=>settlementsPage++]].forEach(([id,change])=>{$(id).onclick=()=>{change();refresh();};});
  status();enter().catch(e=>{user=null;if(e.message==='SESSION_RELOGIN_REQUIRED')$('login-result').textContent='版本已更新，请重新登录一次。';});setInterval(()=>{status();refresh();},2000);
})();
