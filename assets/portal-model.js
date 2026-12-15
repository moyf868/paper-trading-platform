/* Synthetic review model; shared demo service handles persistence and serialization. No real PM engine. */
(() => {
  'use strict';
  const clone = x => JSON.parse(JSON.stringify(x));
  const round = x => Number(x.toFixed(8));
  const products = [
    {key:'alpha',id:'BINANCE_ALPHA:ALPHA_175USDT:SPOT',symbol:'ALPHA_175USDT',label:'Alpha 现货',step:0.001,mark:10.2},
    {key:'perp',id:'BINANCE_UM:BTCUSDT:PERP',symbol:'BTCUSDT',label:'USDT 永续',step:0.001,mark:99000}
  ];
  const iso = n => new Date(n).toISOString();
  function researchSnapshot(at){
    const cutoff=Math.floor((at-60000)/3600000)*3600000;
    const id=cutoff===Date.parse('2026-12-06T02:00:00Z')?'hour-10-r1':cutoff===Date.parse('2026-12-06T03:00:00Z')?'hour-11-r1':`demo-hour-${cutoff}-r1`;
    return {id,cutoffAt:iso(cutoff).replace('.000Z','Z'),publishedAt:iso(cutoff+60000).replace('.000Z','Z')};
  }
  function percentWeight(value){
    const match=/^(-?)(\d+)(?:\.(\d{0,10}))?$/.exec(String(value));if(!match)return 'invalid';
    const digits=(match[2]+(match[3]||'')).replace(/^0+/,'')||'0',places=(match[3]||'').length+2,padded=digits.padStart(places+1,'0');
    const decimal=padded.slice(0,-places)+'.'+padded.slice(-places),normalized=decimal.replace(/0+$/,'').replace(/\.$/,'');
    return (match[1]&&digits!=='0'?'-':'')+normalized;
  }
  const canonical = p => JSON.stringify(Object.keys(p).sort().map(k => [k,k==='targets'?p.targets.map(t=>[t.instrument_id,String(Number(t.weight))]).sort((a,b)=>a[0].localeCompare(b[0])):p[k]]));
  function book(key,historical=false) {
    if(key==='alpha')return historical?{bid:9.99,ask:10.01,asks:[[10.01,200],[10.02,200],[10.05,500]],bids:[[9.99,200],[9.98,200],[9.95,500]]}:{bid:10.19,ask:10.21,asks:[[10.21,200],[10.22,200],[10.25,500]],bids:[[10.19,200],[10.18,200],[10.15,500]]};
    return historical?{bid:99990,ask:100010,bids:[[99990,0.02],[99980,0.04],[99950,0.08]],asks:[[100010,0.05],[100020,0.05],[100050,0.05]]}:{bid:98990,ask:99010,bids:[[98990,0.02],[98980,0.04],[98950,0.08]],asks:[[99010,0.02],[99020,0.04],[99050,0.08]]};
  }
  function totals(a,historical=false) {
    let spot=0,upnl=0,perpUpnl=0;
    for(const p of products){const v=a.positions[p.key],mark=historical?(p.key==='alpha'?10:100000):p.mark;const u=v.q?(v.q*(mark-v.avg)):0;upnl+=u;if(p.key==='alpha')spot+=v.q*mark;else perpUpnl+=u;}
    const equity=round(a.cash+spot+perpUpnl);
    return {equity,net:round(equity-a.initial),spot:round(spot),upnl:round(upnl),perpUpnl:round(perpUpnl),cash:a.cash};
  }
  function applyFill(a,p,delta,price) {
    const v=a.positions[p.key],x=Math.abs(delta),fee=round(x*price*0.0005);
    if(p.key==='alpha'){
      if(delta>0){v.avg=(v.q*v.avg+x*price)/(v.q+x);a.cash-=x*price+fee;}
      else {a.realized+=x*(price-v.avg);a.cash+=x*price-fee;}
      v.q=round(v.q+delta);
    } else {
      if(!v.q||Math.sign(v.q)===Math.sign(delta)){v.avg=(Math.abs(v.q)*v.avg+x*price)/(Math.abs(v.q)+x);v.q=round(v.q+delta);}
      else {const closed=Math.min(Math.abs(v.q),x),gain=Math.sign(v.q)*closed*(price-v.avg),old=v.q;a.cash+=gain;a.realized+=gain;v.q=round(v.q+delta);if(v.q&&Math.sign(v.q)!==Math.sign(old))v.avg=price;}
      a.cash-=fee;
    }
    if(!v.q)v.avg=0;v.avg=round(v.avg);a.cash=round(a.cash);a.realized=round(a.realized);a.fees=round(a.fees+fee);
    return fee;
  }
  async function sha(raw) {
    const bytes=new TextEncoder().encode(raw),hash=await crypto.subtle.digest('SHA-256',bytes);
    return Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,'0')).join('');
  }
  async function create(saved) {
    const store={available:true,records:[],accounts:[],nextRecord:1};
    for(let n=1;n<=4;n++)store.accounts.push({id:'S00'+n,name:'示例学生 0'+n,initial:10000,cash:10000,fees:0,funding:0,realized:0,sequence:0,lastAccepted:0,intake:true,positions:{alpha:{q:0,avg:0},perp:{q:0,avg:0}},curve:[]});
    store.account=id=>store.accounts.find(a=>a.id===id);
    store.totals=totals;
    store.researchSnapshot=researchSnapshot;
    store.payload=(id,sequence,now,alpha='0.55',perp='-0.20',historical=false)=>({schema_version:'3',account_id:id,account_mode:'portfolio_margin',strategy_id:'combined-hourly',strategy_version:'code-v1',rule_version:'course-pm-v1',signal_id:id+'-'+sequence,sequence,data_snapshot_id:historical?'hour-10-r1':researchSnapshot(now).id,universe_version:'combined-class-v1',data_cutoff_at:historical?'2026-12-06T02:00:00Z':researchSnapshot(now).cutoffAt,generated_at:iso(now),valid_from:iso(now),expires_at:iso(now+3600000),status:'target',targets:[{instrument_id:products[0].id,weight:alpha},{instrument_id:products[1].id,weight:perp}]});
    store.submit=(payload,channel,now,actor={role:'student',accountId:'S001'})=>{
      const fail=(http,code,message)=>({http,code,message});
      if(!store.available)return fail(503,'EXCHANGE_UNAVAILABLE','模拟交易所停服，请在恢复后提交新目标。');
      if(actor.role!=='student'||!payload||payload.account_id!==actor.accountId)return fail(403,'ACCOUNT_FORBIDDEN','只能向本人账户提交信号。');
      const a=store.account(actor.accountId);
      if(!a)return fail(403,'ACCOUNT_FORBIDDEN','账户不存在。');
      const keys=['schema_version','account_id','account_mode','strategy_id','strategy_version','rule_version','signal_id','sequence','data_snapshot_id','universe_version','data_cutoff_at','generated_at','valid_from','expires_at','status','targets','reason_code','reason'];
      if(Object.keys(payload).some(k=>!keys.includes(k))||payload.schema_version!=='3'||payload.account_mode!=='portfolio_margin'||!Array.isArray(payload.targets)||!['target','not_generated'].includes(payload.status))return fail(422,'INVALID_PAYLOAD','请使用完整的 v3 信号格式。');
      if(typeof payload.signal_id!=='string'||!/^[A-Za-z0-9_-]{1,80}$/.test(payload.signal_id)||!Number.isSafeInteger(payload.sequence)||payload.sequence<1)return fail(422,'INVALID_ID','信号 ID 仅支持字母、数字、横线和下划线；序号须为正整数。');
      if(payload.targets.some(t=>!t||typeof t!=='object'||Object.keys(t).sort().join(',')!=='instrument_id,weight'||typeof t.instrument_id!=='string'||typeof t.weight!=='string'||t.weight.length>32||! /^-?(0|[1-9]\d*)(\.\d{1,12})?$/.test(t.weight)||!Number.isFinite(Number(t.weight))))return fail(422,'INVALID_WEIGHT','权重须为最多 12 位小数的十进制字符串；超长数值不在本地演示范围内。');
      const original=store.records.find(r=>r.accountId===a.id&&r.payload.signal_id===payload.signal_id);
      if(original)return canonical(original.payload)===canonical(payload)?{http:200,code:'duplicate',message:'返回原回执，未新增信号、订单或费用。',record:original}:fail(409,'IDEMPOTENCY_CONFLICT','相同信号 ID 的正文不同，请新建信号 ID。');
      if(!a.intake)return fail(403,'INTAKE_DISABLED','该账户暂不接收新信号。');
      if(now-a.lastAccepted<10000)return {...fail(429,'MIN_SIGNAL_INTERVAL','新信号需至少间隔 10 秒。'),nextAllowedAt:a.lastAccepted+10000};
      if(payload.sequence<=a.sequence)return fail(409,'STALE_SEQUENCE','序号必须大于该账户最近接收序号。');
      if(payload.strategy_id!=='combined-hourly'||payload.strategy_version!=='code-v1'||payload.rule_version!=='course-pm-v1'||payload.universe_version!=='combined-class-v1')return fail(422,'INVALID_VERSION','策略、规则或币池版本不匹配。');
      const snapshots={'hour-10-r1':['2026-12-06T02:00:00Z','2026-12-06T02:01:00Z'],'hour-11-r1':['2026-12-06T03:00:00Z','2026-12-06T03:01:00Z']};
      const dynamic=/^demo-hour-(\d{13})-r1$/.exec(String(payload.data_snapshot_id));
      if(dynamic){const cutoff=Number(dynamic[1]);if(cutoff%3600000===0)snapshots[payload.data_snapshot_id]=[iso(cutoff).replace('.000Z','Z'),iso(cutoff+60000).replace('.000Z','Z')];}
      const s=snapshots[payload.data_snapshot_id],missing=payload.status==='not_generated'&&payload.data_snapshot_id===null&&payload.data_cutoff_at===null;
      const times=['generated_at','valid_from','expires_at'].map(k=>typeof payload[k]==='string'&&payload[k].endsWith('Z')?Date.parse(payload[k]):NaN),[g,v,e]=times;
      if(times.some(x=>!Number.isFinite(x))||g>v||v>now||now>=e||e-g>3600000)return fail(422,'INVALID_TIME','信号时间无效或已过期；请新建本轮目标。');
      if(!missing&&(!s||payload.data_cutoff_at!==s[0]||Date.parse(s[1])>g||now-Date.parse(s[0])>4500000))return fail(422,'INVALID_SNAPSHOT','研究快照无效、尚未发布或超过演示时效。');
      if(payload.status==='not_generated'){
        if(payload.targets.length||!payload.reason_code||!payload.reason)return fail(422,'INVALID_NOT_GENERATED','未生成目标应为空数组，并填写原因。');
      }else if(payload.targets.length!==2||products.some(p=>payload.targets.filter(t=>t.instrument_id===p.id).length!==1)||Number(payload.targets.find(t=>t.instrument_id===products[0].id)?.weight)<0)return fail(422,'INCOMPLETE_TARGET','请包含 Alpha 与永续两行完整目标；Alpha 现货不能为负。');
      if(payload.status==='target')for(const r of store.records)if(r.accountId===a.id&&r.status==='queued')r.status='superseded';
      const r={id:'demo-r'+store.nextRecord++,accountId:a.id,channel,receivedAt:now,payload:clone(payload),status:payload.status==='target'?'queued':'not_generated',orders:[],before:totals(a),after:null};
      store.records.unshift(r);a.lastAccepted=now;a.sequence=payload.sequence;
      return {http:payload.status==='target'?202:201,code:payload.status==='target'?'accepted':'not_generated',message:payload.status==='target'?'目标已接收，等待模拟执行。接收成功不代表成交。':'已记录未生成原因，没有创建订单。',record:r};
    };
    store.execute=async(id,now,historical=false)=>{
      const r=store.records.find(x=>x.id===id);
      if(!r||r.status!=='queued'||!store.available||r.processing)return r;
      const a=store.account(r.accountId);
      if(now>=Date.parse(r.payload.expires_at)){r.status='expired';return r;}
      if(now<r.receivedAt)return r;
      r.processing=true;
      try {
      const e0=totals(a,historical).equity;
      if(e0<=0&&r.payload.targets.some(t=>Number(t.weight)!==0)){r.status='failed';r.error='invalid_equity';return r;}
      const orders=products.map(p=>{
        const b=book(p.key,historical),p0=(b.ask+b.bid)/2,w=Number(r.payload.targets.find(t=>t.instrument_id===p.id).weight),raw=e0*w/p0;
        const target=round(Math.sign(raw)*Math.floor(Math.abs(raw)/p.step+1e-8)*p.step),delta=round(target-a.positions[p.key].q);
        return {product:p,book:b,p0,target,delta,reduce:a.positions[p.key].q*delta<0&&Math.abs(delta)<=Math.abs(a.positions[p.key].q)};
      }).filter(o=>o.delta).sort((a,b)=>Number(b.reduce)-Number(a.reduce)||a.product.id.localeCompare(b.product.id));
      r.referenceEquity=e0;
      // This prototype explicitly assumes PM eligibility; production PM remains a release gate.
      for(const o of orders){
        const p=o.product,side=o.delta>0?'asks':'bids',requested=Math.abs(o.delta),levels=[];let remaining=requested;
        for(const [price,available] of o.book[side]){if(remaining<=1e-8)break;const planned=Math.min(available,remaining);levels.push({price,available,planned});remaining=round(remaining-planned);}
        const candidate=clone(a),fills=[];let fee=0;
        let reason=remaining>1e-8?'depth_insufficient':null;
        if(!reason){for(const l of levels){const f=applyFill(candidate,p,Math.sign(o.delta)*l.planned,l.price);fee+=f;fills.push({price:l.price,quantity:l.planned,fee:f});}if(candidate.cash<-1e-8||candidate.positions.alpha.q<-1e-8)reason='insufficient_funds';}
        const snapshotId=`${r.payload.signal_id}-${p.key}-execution`,evidence={schema:'execution-side-evidence-v1',quality:'synthetic_example',instrument_id:p.id,account_id:a.id,signal_id:r.payload.signal_id,execution_snapshot_id:snapshotId,source_update_id:`demo-${now}-${p.key}`,scope:reason==='depth_insufficient'?'observed_side':'execution_side_prefix',side,best_bid:String(o.book.bid),best_ask:String(o.book.ask),requested_quantity:String(requested),observed_side_levels:o.book[side].length,levels:levels.map(l=>({price:String(l.price),available_quantity:String(l.available),planned_quantity:String(l.planned)})),request_at:iso(now),received_at:iso(now),persisted_at:iso(now),previous_account_consumption:[]};
        const raw=JSON.stringify(evidence,null,2)+'\n';let hash;
        try{hash=await sha(raw);}catch(err){r.status='failed';r.error='evidence_unavailable';return r;}
        if(!store.available||r.status!=='queued')return r;
        const amount=fills.reduce((v,f)=>v+f.price*f.quantity,0),avg=reason?null:amount/requested;
        const order={id:snapshotId+'-order',product:p.key,symbol:p.symbol,target:o.target,delta:o.delta,requested,status:reason?'failed':'completed',reason,filled:reason?0:requested,average:avg,fee:reason?0:round(fee),slippage:reason?null:round((o.delta>0?avg/o.p0-1:1-avg/o.p0)*10000),reference:o.p0,filledAt:reason?null:now+1,evidence:{id:snapshotId,raw,sha256:hash},fills:reason?[]:fills};
        r.orders.push(order);
        if(!reason){Object.assign(a,candidate);r.after=totals(a,historical);}
      }
      if(!store.available||r.status!=='queued')return r;
      const failures=r.orders.filter(o=>o.status==='failed').length;
      r.status=failures?(failures===r.orders.length?'failed':'incomplete'):'completed';r.after=totals(a,historical);r.finishedAt=now+1;return r;
      } finally {r.processing=false;}
    };
    store.setAvailable=value=>{
      if(value&&!store.available)for(const r of store.records)if(r.status==='queued')r.status='cancelled_outage';
      store.available=value;
    };
    store.classSummary=()=>{
      const sum={equity:0,net:0,active:0,queued:store.records.filter(r=>r.status==='queued').length,positions:products.map(p=>({key:p.key,symbol:p.symbol,long:0,short:0,net:0,upnl:0,accounts:0}))};
      for(const a of store.accounts){const t=totals(a);sum.equity+=t.equity;sum.net+=t.net;if(products.some(p=>a.positions[p.key].q))sum.active++;
        for(const p of products){const v=a.positions[p.key],s=sum.positions.find(v=>v.key===p.key);if(v.q){s.accounts++;s[v.q>0?'long':'short']+=Math.abs(v.q);s.net+=v.q;s.upnl+=v.q*(p.mark-v.avg);}}
      }
      return sum;
    };
    store.exportData=()=>({available:store.available,scenario:store.scenario||'normal',accounts:clone(store.accounts),records:clone(store.records).map(r=>({...r,processing:false})),nextRecord:store.nextRecord});
    if(saved){Object.assign(store,clone(saved));return store;}
    async function seed(accountId,sequence,alpha,perp,time,channel){const a=store.account(accountId),payload=store.payload(accountId,sequence,time,alpha,perp,true),res=store.submit(payload,channel,time,{role:'student',accountId});if(!res.record)throw Error(res.code);await store.execute(res.record.id,time+1100,true);return a;}
    await seed('S001',20,'1','0',Date.parse('2026-12-06T02:04:00Z'),'api');
    await seed('S001',21,'0.50','-0.20',Date.parse('2026-12-06T02:05:00Z'),'api');
    await seed('S002',1,'0.30','0',Date.parse('2026-12-06T02:06:00Z'),'web');
    await seed('S003',1,'0','0.30',Date.parse('2026-12-06T02:07:00Z'),'api');
    for(const a of store.accounts){a.funding=round(-a.positions.perp.q*99000*0.0001);a.cash=round(a.cash+a.funding);a.curve=[10000,10000,totals(a).equity];}
    return store;
  }
  window.PAPER_PORTAL={create,products,clone,percentWeight};
})();
