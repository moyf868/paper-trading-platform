/* Loopback-only shared demo. Synthetic data, no production identity or Binance connection. */
'use strict';
const http=require('http'),fs=require('fs'),path=require('path'),vm=require('vm'),crypto=require('crypto');
const {TextEncoder}=require('util');
const ROOT=path.resolve(__dirname,'..');
const json=x=>JSON.stringify(x);
async function startDemo(options={}){
  const dir=path.resolve(options.dataDir||path.join(ROOT,'.demo-state'));
  fs.mkdirSync(dir,{recursive:true});
  const lock=path.join(dir,'server.lock'),file=path.join(dir,'ledger.json');
  if(fs.existsSync(lock)){
    const old=JSON.parse(fs.readFileSync(lock,'utf8'));let alive=true;
    try{process.kill(old.pid,0);}catch(e){if(e.code==='ESRCH')alive=false;}
    if(alive)throw Error('This demo ledger is already owned by a running process. Reuse its URL.');
    fs.unlinkSync(lock);
  }
  const lockFd=fs.openSync(lock,'wx');fs.writeFileSync(lockFd,json({pid:process.pid}));fs.closeSync(lockFd);
  const context={window:{},crypto:crypto.webcrypto,TextEncoder};
  vm.runInNewContext(fs.readFileSync(path.join(ROOT,'assets/portal-model.js'),'utf8'),context);
  const create=context.window.PAPER_PORTAL.create;
  let store,revision=0,generation=1,clockOrigin=Date.now(),clockBase=Date.parse('2026-12-06T03:05:00Z'),lastNow=clockBase,storageError=null;
  let timer,server,baseUrl,queue=Promise.resolve(),closing=false;
  const token=crypto.randomBytes(24).toString('hex'),listeners=new Set();
  const now=()=>lastNow=Math.max(lastNow,clockBase+Date.now()-clockOrigin);
  const checkpoint=()=>({schema:1,revision,generation,clockOrigin,clockBase,lastNow:now(),store:store.exportData()});
  const digest=data=>crypto.createHash('sha256').update(json(data)).digest('hex');
  function persist(){
    const data=checkpoint(),tmp=file+'.tmp-'+process.pid,content=json({sha256:digest(data),data});
    const fd=fs.openSync(tmp,'w');try{fs.writeFileSync(fd,content);fs.fsyncSync(fd);}finally{fs.closeSync(fd);}
    if(fs.existsSync(file))fs.copyFileSync(file,file+'.bak');
    fs.renameSync(tmp,file);
  }
  async function restore(data){
    if(data.schema!==1||!Array.isArray(data.store?.accounts)||!Array.isArray(data.store?.records)||data.store.accounts.length!==4)throw Error('Unsupported or invalid demo ledger. It was not reset.');
    ({revision,generation,clockOrigin,clockBase,lastNow}=data);store=await create(data.store);
  }
  function snapshot(){return {revision,generation,now:now(),updatedAt:new Date().toISOString(),storageError,store:store.exportData()};}
  function broadcast(){const event=`data: ${json({revision,generation})}\n\n`;for(const client of listeners)client.write(event);}
  function serial(fn){const result=queue.then(fn);queue=result.catch(()=>{});return result;}
  async function mutate(fn){
    if(storageError)throw Error(storageError);
    const before=checkpoint();
    try{
      const result=await fn();
      if(json(before.store)!==json(store.exportData())||before.generation!==generation){revision++;persist();broadcast();}
      return result;
    }catch(e){await restore(before);storageError='共享账本保存失败，演示已停止写入：'+e.message;store.available=false;broadcast();throw e;}
  }
  try{
    if(fs.existsSync(file)){
      const saved=JSON.parse(fs.readFileSync(file,'utf8'));if(saved.sha256!==digest(saved.data))throw Error('Demo ledger checksum mismatch. Existing data was not replaced.');
      await restore(saved.data);
      // No old in-flight target is replayed after a server restart.
      let changed=false;for(const r of store.records)if(r.status==='queued'){r.status='cancelled_outage';changed=true;}
      if(changed){revision++;persist();}
    }else{store=await create();persist();}
    server=http.createServer(async(req,res)=>{
      const send=(status,body)=>{res.writeHead(status,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'});res.end(json(body));};
      try{
        if(req.headers.host!==new URL(baseUrl).host){send(403,{error:'INVALID_HOST'});return;}
        const url=new URL(req.url,baseUrl);
        if(url.pathname==='/__demo/health'){send(200,{service:'paper-trading-shared-demo',schema:1,revision,generation});return;}
        if(url.pathname==='/__demo/state'&&req.method==='GET'){
          // State reads are serialized too, so no intermediate, unpersisted ledger is exposed.
          const view=await serial(()=>snapshot());send(200,{...view,token});return;
        }
        if(url.pathname==='/__demo/events'&&req.method==='GET'){
          res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache','Connection':'keep-alive','X-Content-Type-Options':'nosniff'});
          res.write(`data: ${json({revision,generation})}\n\n`);listeners.add(res);req.on('close',()=>listeners.delete(res));return;
        }
        if(url.pathname==='/__demo/command'&&req.method==='POST'){
          if(req.headers['x-demo-token']!==token||(req.headers.origin&&req.headers.origin!==baseUrl)){send(403,{error:'INVALID_DEMO_ORIGIN_OR_TOKEN'});return;}
          if(!String(req.headers['content-type']).startsWith('application/json')){send(415,{error:'JSON_REQUIRED'});return;}
          let raw='';for await(const chunk of req){raw+=chunk.toString('utf8');if(Buffer.byteLength(raw)>65536){send(413,{error:'BODY_TOO_LARGE'});return;}}
          let command;try{command=JSON.parse(raw);}catch(e){send(400,{error:'INVALID_JSON'});return;}
          const reply=await serial(async()=>{
            if(command.generation!==generation)return {http:409,code:'DEMO_RESET',message:'演示已重置，请读取最新状态后重新提交。'};
            if(!['student','teacher'].includes(command.role))return {http:403,code:'DEMO_ROLE_REQUIRED'};
            if(command.type==='submit')return mutate(()=>store.submit(command.payload,command.channel==='api'?'api':'web',now(),{role:command.role,accountId:'S001'}));
            if(command.type==='intake'){
              if(command.role!=='teacher'||!store.account(command.accountId)||typeof command.allowed!=='boolean')return {http:403,code:'INVALID_PERMISSION_COMMAND'};
              if(!store.available)return {http:503,code:'EXCHANGE_UNAVAILABLE'};
              return mutate(()=>{store.account(command.accountId).intake=command.allowed;return {http:200,code:'intake_updated'};});
            }
            if(command.type==='scenario'){
              if(!['normal','outage','funding'].includes(command.value))return {http:422,code:'INVALID_SCENARIO'};
              return mutate(()=>{store.scenario=command.value;store.setAvailable(command.value==='normal');return {http:200,code:'scenario_updated'};});
            }
            if(command.type==='reset'){
              if(command.role!=='teacher'||command.confirm!==true)return {http:403,code:'RESET_NOT_CONFIRMED'};
              return mutate(async()=>{store=await create();generation++;clockOrigin=Date.now();clockBase=Date.parse('2026-12-06T03:05:00Z');lastNow=clockBase;return {http:200,code:'demo_reset'};});
            }
            return {http:404,code:'UNKNOWN_COMMAND'};
          });
          send(reply.http||200,{result:reply,...await serial(()=>snapshot())});return;
        }
        if(url.pathname.startsWith('/__demo/')){send(404,{error:'NOT_FOUND'});return;}
        if(!['GET','HEAD'].includes(req.method)){send(405,{error:'METHOD_NOT_ALLOWED'});return;}
        const requested=decodeURIComponent(url.pathname==='/'?'/docs/student-design.html':url.pathname);
        if(!/^\/(?:docs\/[a-zA-Z0-9_./-]+\.(?:html|md)|assets\/[a-zA-Z0-9_-]+\.(?:js|css|svg)|README\.md)$/.test(requested)||requested.includes('..')){send(404,{error:'NOT_PUBLIC'});return;}
        const target=path.resolve(ROOT,'.'+requested);if(!target.startsWith(ROOT+path.sep)||!fs.existsSync(target)||!fs.statSync(target).isFile()){send(404,{error:'NOT_FOUND'});return;}
        const mime={'.html':'text/html; charset=utf-8','.md':'text/plain; charset=utf-8','.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8','.svg':'image/svg+xml'}[path.extname(target)];
        res.writeHead(200,{'Content-Type':mime,'Cache-Control':'no-store','X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer'});
        if(req.method==='HEAD')res.end();else fs.createReadStream(target).pipe(res);
      }catch(e){if(!res.headersSent)send(503,{error:'DEMO_UNAVAILABLE',message:e.message});else res.end();}
    });
    await new Promise((resolve,reject)=>{server.once('error',reject);server.listen(options.port??8765,'127.0.0.1',resolve);});
    baseUrl=`http://127.0.0.1:${server.address().port}`;
    let workPending=false;
    timer=setInterval(()=>{
      for(const client of listeners)client.write(': heartbeat\n\n');
      if(workPending||closing||storageError)return;workPending=true;
      serial(async()=>{
        if(!store.available)return;
        const due=store.records.filter(r=>r.status==='queued'&&now()>=r.receivedAt);
        for(const r of due)await mutate(()=>store.execute(r.id,now()));
      }).catch(e=>console.error('Demo execution unavailable:',e.message)).finally(()=>{workPending=false;});
    },options.tickMs??250);
    const close=async()=>{
      if(closing)return;closing=true;clearInterval(timer);await queue;
      for(const client of listeners)client.end();listeners.clear();
      await new Promise(resolve=>server.close(resolve));
      if(fs.existsSync(lock)&&JSON.parse(fs.readFileSync(lock,'utf8')).pid===process.pid)fs.unlinkSync(lock);
    };
    return {baseUrl,close,dataDir:dir};
  }catch(e){if(timer)clearInterval(timer);if(server?.listening)server.close();if(fs.existsSync(lock))fs.unlinkSync(lock);throw e;}
}
module.exports={startDemo};
if(require.main===module){
  const portArg=process.argv.indexOf('--port'),dataArg=process.argv.indexOf('--data-dir');
  startDemo({port:portArg>=0?Number(process.argv[portArg+1]):8765,dataDir:dataArg>=0?process.argv[dataArg+1]:undefined}).then(app=>{
    console.log(JSON.stringify({service:'paper-trading-shared-demo',student:app.baseUrl+'/docs/student-design.html',teacher:app.baseUrl+'/docs/teacher-design.html',pid:process.pid}));
    for(const event of ['SIGINT','SIGTERM'])process.on(event,()=>app.close().then(()=>process.exit(0)));
  }).catch(e=>{console.error(e.message);process.exitCode=1;});
}
