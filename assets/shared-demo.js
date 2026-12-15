/* Two portals read one loopback demo service. No independent local ledger fallback. */
(() => {
  'use strict';
  async function connect({role}){
    if(!['http:','https:'].includes(location.protocol))throw Error('请从共享演示地址打开页面：http://127.0.0.1:8765/docs/student-design.html 或 teacher-design.html。先启动 start-demo.cmd。');
    let view,store,token,online=false,receivedAt=0,inflight=null,stream=null,poller=null,closed=false;
    const subscribers=new Set();
    const client={get store(){return store;},get view(){return view;},get online(){return online;},now:()=>view.now+Math.max(0,Date.now()-receivedAt)};
    async function accept(data){
      if(data.token)token=data.token;
      if(view&&(data.generation<view.generation||(data.generation===view.generation&&data.revision<view.revision)))return;
      const changed=!view||data.generation!==view.generation||data.revision!==view.revision||Boolean(data.storageError)!==Boolean(view.storageError),reconnected=!online;
      if(changed)store=await window.PAPER_PORTAL.create(data.store);
      view=data;receivedAt=Date.now();online=!data.storageError;
      if(changed||reconnected)for(const fn of subscribers)fn(client);
    }
    async function refresh(){
      if(inflight)return inflight;
      inflight=(async()=>{try{const res=await fetch('/__demo/state',{cache:'no-store'});if(!res.ok)throw Error('共享演示连接失败。');await accept(await res.json());}catch(e){if(online){online=false;for(const fn of subscribers)fn(client);}if(!view)throw e;}finally{inflight=null;}})();
      return inflight;
    }
    client.refresh=refresh;
    client.command=async command=>{
      if(!online)await refresh();
      if(!online)return {http:503,code:'DEMO_OFFLINE',message:'共享演示未连接，未提交操作；请检查本机演示服务。'};
      try{
        const res=await fetch('/__demo/command',{method:'POST',headers:{'Content-Type':'application/json','X-Demo-Token':token},body:JSON.stringify({...command,role,generation:view.generation})});
        const data=await res.json();
        if(data.store)await accept(data);
        if(!data.result){await refresh();return {http:res.status,code:data.error||'DEMO_UNAVAILABLE',message:data.message||'操作未确认，请重新读取状态后重试相同信号 ID。'};}
        return data.result;
      }catch(e){online=false;for(const fn of subscribers)fn(client);return {http:503,code:'RESULT_UNKNOWN',message:'连接中断，结果尚未确认。恢复后使用相同信号 ID 和正文查询 / 重试，不要立即换 ID。'};}
    };
    client.subscribe=fn=>{
      subscribers.add(fn);
      if(!poller){
        if(typeof EventSource!=='undefined'){stream=new EventSource('/__demo/events');stream.onmessage=()=>{void refresh();};stream.onerror=()=>{void refresh();};}
        poller=setInterval(()=>{if(!closed)void refresh();},2000);
        window.addEventListener('focus',()=>{if(!closed)void refresh();});
      }
      return ()=>subscribers.delete(fn);
    };
    client.close=()=>{closed=true;if(stream)stream.close();if(poller)clearInterval(poller);subscribers.clear();};
    await refresh();return client;
  }
  window.PAPER_SHARED={connect};
})();
