/* Read-only visualization. Number is used only for chart coordinates, never ledger math. */
(() => {
  'use strict';
  const $=id=>document.getElementById(id);
  const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const time=v=>v==null?'—':new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(v));
  const n=v=>v==null?'—':Number(v).toLocaleString('zh-CN',{maximumSignificantDigits:10});
  const table=(heads,rows)=>rows.length?`<table><thead><tr>${heads.map(v=>`<th>${esc(v)}</th>`).join('')}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(v=>`<td>${v}</td>`).join('')}</tr>`).join('')}</tbody></table>`:'<p class="empty">暂无已保存记录</p>';
  const metrics=rows=>rows.map(([label,value])=>`<div class="metric"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
  let api,user,notify,summary,lastSignature='',end=null,chartData=null,booksPage=0,view='market',initialized=false,loadVersion=0,lastRefresh=0;
  function mount(options){api=options.api;user=options.user;notify=options.notify;
    const isTeacher=user.role!=='student';$('dc-account-label').hidden=!isTeacher;$('dc-book-title').textContent=isTeacher?'全班执行盘口':'我的执行盘口';
    if(initialized)return;initialized=true;
    const safe=fn=>async()=>{try{await fn();}catch(e){notify(e.message);}};
    $('dc-market-tab').onclick=safe(async()=>{view='market';panels();await refresh(true);});
    $('dc-books-tab').onclick=safe(async()=>{view='books';panels();await refresh(true);});
    $('dc-refresh').onclick=safe(()=>refresh(true));
    for(const id of ['dc-product','dc-kind','dc-hours'])$(id).onchange=safe(async()=>{end=null;await loadChart();});
    $('dc-older').onclick=safe(async()=>{if(chartData)end=chartData.start_ms;await loadChart();});
    $('dc-latest').onclick=safe(async()=>{end=null;await loadChart();});
    $('dc-search').oninput=inventory;
    $('dc-inventory').addEventListener('click',event=>{const b=event.target.closest('[data-chart-product]');if(b){$('dc-product').value=b.dataset.chartProduct;end=null;safe(loadChart)();$('dc-product').focus();}});
    for(const id of ['dc-account','dc-book-status'])$(id).onchange=safe(async()=>{booksPage=0;await loadBooks();});
    $('dc-book-search').onclick=safe(async()=>{booksPage=0;await loadBooks();});
    $('dc-book-prev').onclick=safe(async()=>{booksPage=Math.max(0,booksPage-1);await loadBooks();});
    $('dc-book-next').onclick=safe(async()=>{booksPage++;await loadBooks();});
    for(const type of ['mouseover','focusin','click'])$('dc-kline-chart').addEventListener(type,event=>{
      const item=event.target.closest('[data-candle]');if(item&&chartData)readout(chartData.items[Number(item.dataset.candle)]);
    });
  }
  function panels(){ $('dc-market-panel').hidden=view!=='market';$('dc-books-panel').hidden=view!=='books';$('dc-market-tab').classList.toggle('selected',view==='market');$('dc-books-tab').classList.toggle('selected',view==='books'); }
  async function refresh(force=false){if(!user)return;if(!force&&Date.now()-lastRefresh<10000)return;lastRefresh=Date.now();
    if(view==='books'){await loadBooks();return;}
    const [data,rules]=await Promise.all([api('/api/v3/data/summary'),api('/api/v3/data/public-rules')]);summary=data;
    $('dc-rule-note').textContent=data.synthetic?'开发沙盒使用明确标注的测试输入。':rules.course_profile?`全班共用固定课程版 ${rules.course_profile.id} · ${time(rules.course_profile.effective_ms)} 起适用。费率、利率和抵押规则保持固定；盘口、美元指数、标记价和实际资金费动态更新。`:'公开行情 + 官方公共规则快照 + 本地模拟账本；无需 Binance 账户或 API 密钥。统一采用普通用户档位，不含 BNB 折扣。';
    const ruleErrors={PUBLIC_RULE_MISSING:'待取得官方公开数据',PUBLIC_RULE_EXPIRED:'已过有效期，等待更新',PM_INDEX_STALE:'指数价格已过期',PUBLIC_RULE_HASH_MISMATCH:'版本完整性校验失败'};
    $('dc-rules-table').innerHTML=table(['规则','状态 / 覆盖','官方来源','源数据采集 / 适用期限','版本'],rules.items.map(r=>[
      esc(r.title),(r.status==='course_fixed'?`课程固定 · ${r.entries} 项`:r.status==='live'?'实时公共数据':r.status==='verified'?`已核验 · ${r.entries} 项`:esc(ruleErrors[r.reason]||r.reason))+(r.detail?`<br><small>${esc(r.detail)}</small>`:''),
      r.source?`<a href="${esc(r.source)}" target="_blank" rel="noopener noreferrer">查看来源</a>`:'待补齐',
      r.captured_ms?`${esc(time(r.captured_ms))}<br>${r.status==='course_fixed'?'保持至发布新课程版本':esc(time(r.valid_until_ms))}`:r.status==='live'?'执行时获取':'—',
      r.version?`<code title="${esc(r.version)}">${esc(r.version.slice(0,12))}</code>`:'—']));
    $('dc-source-note').textContent=data.synthetic?'开发沙盒 · 图中为已入库的合成 1h 数据，非 Binance 实测行情；不会改写持仓或历史收益。':'Binance 已保存行情 · 从数据中心归档读取，非实时行情流。';
    $('dc-metrics').innerHTML=metrics([['数据状态',data.stale?'等待最新小时':data.research_ready===false?'部分市场已归档':'最新小时已发布'],['已发现产品',data.instruments.length],['已存产品 × 小时',data.stored_product_hours],['最近归档小时截止',time(data.cutoff_at)]]);
    $('dc-publication').textContent=`采集更新时间 ${time(data.published_at)}（北京时间）`;
    $('dc-market-status').hidden=!data.markets;
    if(data.markets){const statusLabels={complete:'最新小时完整',incomplete:'有数据缺口',unavailable:'连接不可用',discovering:'发现币池中',collecting:'采集中',interrupted:'采集心跳中断'};
      const errors={BINANCE_LOCATION_RESTRICTED:'Binance 返回 451：当前出口地区不可用',BINANCE_NETWORK_UNAVAILABLE:'网络连接失败',BINANCE_RATE_LIMITED:'触发限流，等待后重试'};
      $('dc-market-status').innerHTML=table(['市场','连接 / 采集状态','可交易产品','本轮进度','最新小时覆盖','说明'],Object.entries(data.markets).map(([m,s])=>[m==='alpha'?'Alpha USDT 现货':'USDT 永续',esc(statusLabels[s.status]||'等待采集'),String(s.products),`${s.processed||0} / ${s.expected||0}`,`${s.latest_hours||0} / ${s.products}`,esc(errors[s.error]||s.error||(s.errors?.length?`${s.errors.length} 项缺口 / 错误，稍后补采`:'每小时更新；不补造缺失数据'))]));}
    const old=$('dc-product').value;
    const options=data.instruments.map(i=>`<option value="${esc(i.id)}">${esc(i.symbol||i.id)} · ${i.market==='alpha'?'Alpha':'永续'}</option>`).join('');
    if($('dc-product').innerHTML!==options){$('dc-product').innerHTML=options;if(data.instruments.some(i=>i.id===old))$('dc-product').value=old;}
    inventory();
    const signature=JSON.stringify([data.latest_snapshot_id,data.stored_product_hours]);
    if(force||signature!==lastSignature||!chartData){lastSignature=signature;await loadChart();}
  }
  function inventory(){if(!summary)return;const search=$('dc-search').value.toLowerCase();const all=summary.instruments.filter(i=>(i.id+' '+i.market).toLowerCase().includes(search));
    $('dc-catalog-note').textContent=`共 ${all.length} 个匹配产品，展示前 100 个，可搜索定位。历史数量按去重后的已保存小时统计。${summary.latest_collection_failure?' 最近有未完整发布批次，最新已发布数据保留原时点。':''}`;
    $('dc-inventory').innerHTML=table(['产品','价格口径','最新快照参考价','已保存 1h','最早 / 最近小时截止'],all.slice(0,100).map(i=>[
      `<button data-chart-product="${esc(i.id)}">${esc(i.symbol||i.id)}</button><br><small>${esc(i.id)}</small>`,i.market==='alpha'?'成交价':'成交价 + 标记价',esc(n(i.latest_reference_price)),String(i.stored_hours),`${esc(time(i.first_cutoff_ms))} / ${esc(time(i.last_cutoff_ms))}`]));
  }
  async function loadChart(){const token=++loadVersion,ident=$('dc-product').value;if(!ident){$('dc-kline-chart').textContent='尚无产品目录';return;}
    const product=summary.instruments.find(i=>i.id===ident);const mark=$('dc-kind').querySelector('option[value="mark"]');mark.disabled=product?.market!=='um';if(mark.disabled&&$('dc-kind').value==='mark')$('dc-kind').value='trade';
    $('dc-kline-chart').setAttribute('aria-busy','true');
    const params=new URLSearchParams({instrument_id:ident,kind:$('dc-kind').value,hours:$('dc-hours').value});if(end!==null)params.set('end_ms',end);
    try{const data=await api('/api/v3/data/klines?'+params);if(token!==loadVersion)return;chartData=data;
      $('dc-range').textContent=`${time(data.start_ms)} — ${time(data.end_ms)} · ${data.items.length} 根已保存 · ${data.missing_open_ms.length} 小时未保存 · ${data.kind==='mark'?'标记价无成交量':'下方为成交量'}`;
      drawCandles(data);$('dc-kline-table').innerHTML=table(['小时开盘时间','开 / 高 / 低 / 收','成交量','版本 / 来源'],data.items.slice().reverse().map(c=>[esc(time(c.open_ms)),esc([c.open,c.high,c.low,c.close].join(' / ')),esc(c.volume??'不适用'),`${esc(c.version)}<br>${esc(c.source)}`]));
    }catch(e){if(token===loadVersion){chartData=null;$('dc-kline-chart').textContent='读取失败：'+e.message;$('dc-candle-readout').textContent='';}throw e;}
    finally{if(token===loadVersion)$('dc-kline-chart').removeAttribute('aria-busy');}
  }
  function readout(c){if(!c)return;$('dc-candle-readout').textContent=`${time(c.open_ms)}  开 ${c.open}   高 ${c.high}   低 ${c.low}   收 ${c.close}   成交量 ${c.volume??'不适用'}`;}
  function drawCandles(data){const rows=data.items;if(!rows.length){$('dc-kline-chart').innerHTML='<p class="empty">此区间没有已保存 K 线，试试“回到最新”。</p>';$('dc-candle-readout').textContent='';return;}
    const lows=rows.map(c=>Number(c.low)),highs=rows.map(c=>Number(c.high));let min=Math.min(...lows),max=Math.max(...highs);const pad=(max-min||max*.01)*.1;min-=pad;max+=pad;
    const x=t=>70+(t-data.start_ms)/(data.end_ms-data.start_ms)*830,y=p=>25+(max-p)/(max-min)*220;
    const step=830/((data.end_ms-data.start_ms)/3600000),width=Math.max(2,step*.64),maxVolume=Math.max(1,...rows.map(c=>Number(c.volume||0)));
    let svg='';for(let i=0;i<5;i++){const value=max-(max-min)*i/4,yy=y(value);svg+=`<line x1="70" y1="${yy}" x2="900" y2="${yy}" class="grid"/><text x="62" y="${yy+4}" text-anchor="end">${esc(n(value))}</text>`;}
    for(let i=0;i<=4;i++){const t=data.start_ms+(data.end_ms-data.start_ms)*i/4;svg+=`<text x="${x(t)}" y="370" text-anchor="${i===0?'start':i===4?'end':'middle'}">${esc(time(t))}</text>`;}
    svg+='<text x="70" y="280">'+(data.kind==='mark'?'标记价 · 不适用成交量':'成交量')+'</text>';
    rows.forEach((c,index)=>{const xx=x(c.open_ms+1800000),up=Number(c.close)>=Number(c.open),yy=Math.min(y(Number(c.open)),y(Number(c.close))),height=Math.max(1,Math.abs(y(Number(c.open))-y(Number(c.close))));
      const label=`${time(c.open_ms)} 开 ${c.open} 高 ${c.high} 低 ${c.low} 收 ${c.close} 量 ${c.volume??'不适用'}`;
      svg+=`<g data-candle="${index}" tabindex="0" role="button" aria-label="${esc(label)}" class="candle ${up?'up':'down'}"><title>${esc(label)}</title><rect x="${xx-step/2}" y="20" width="${Math.max(3,step)}" height="320" class="hit-area"/><line x1="${xx}" x2="${xx}" y1="${y(Number(c.high))}" y2="${y(Number(c.low))}"/><rect x="${xx-width/2}" y="${yy}" width="${width}" height="${height}"/>${c.volume!==null?`<rect class="volume" x="${xx-width/2}" y="${340-Number(c.volume)/maxVolume*48}" width="${width}" height="${Number(c.volume)/maxVolume*48}"/>`:''}</g>`;
    });
    $('dc-kline-chart').innerHTML=`<svg viewBox="0 0 960 390" role="group" aria-label="${esc(data.instrument_id)} 1 小时蜡烛图">${svg}</svg>`;readout(rows[rows.length-1]);
  }
  let accountOptionsLoaded=false,bookLoadVersion=0;
  async function loadBooks(){const requestVersion=++bookLoadVersion;if(user.role!=='student'&&!accountOptionsLoaded){const data=await api(`/api/v3/teacher/courses/${encodeURIComponent(user.course_id)}/accounts`);$('dc-account').innerHTML='<option value="">全部学生</option>'+data.items.map(a=>`<option value="${esc(a.account_id)}">${esc(a.account_id)} · ${esc(a.email)}</option>`).join('');accountOptionsLoaded=true;}
    const params=new URLSearchParams({offset:booksPage*20,limit:20});if($('dc-account').value)params.set('account_id',$('dc-account').value);if($('dc-book-status').value)params.set('status',$('dc-book-status').value);if($('dc-book-product').value.trim())params.set('instrument_id',$('dc-book-product').value.trim());
    const data=await api('/api/v3/data/order-books?'+params);if(requestVersion!==bookLoadVersion)return;
    $('dc-book-list').innerHTML=table(['入账 / 结果时间','账户 / 信号','产品','结果','方向 / 实际量','复核'],data.items.map(o=>[esc(time(o.committed_at)),`${esc(o.account_id)}<br><small>${esc(o.signal_id)}</small>`,esc(o.instrument_id),o.status==='completed'?'已成交':`零成交 · ${esc(o.result.failure)}`,`${Number(o.result.requested_quantity)>0?'买入':'卖出'} / ${esc(o.result.quantity)}`,`<button data-evidence="${esc(o.evidence_hash)}">盘口图与逐档成交</button>`]));
    $('dc-book-page').textContent=`共 ${data.total} 份 · 第 ${booksPage+1} / ${Math.max(1,Math.ceil(data.total/20))} 页`;$('dc-book-prev').disabled=booksPage===0;$('dc-book-next').disabled=(booksPage+1)*20>=data.total;
  }
  async function showBook(sha){const data=await api('/api/v3/data/order-books/'+encodeURIComponent(sha)),e=data.evidence,t=e.trial;
    $('book-description').textContent=`${data.account_id} · ${data.instrument_id} · ${t.side==='unpriced'?'盘口校验失败，未定价':t.side==='asks'?'买入 / ask':'卖出 / bid'} · 采样 ${time(e.received_ms)} · ${data.status==='completed'?'已成交':'零成交：'+data.result.failure}`+(e.validation_quotes?` · 原买一 ${e.validation_quotes.bid[0]?.[0]??'缺失'} / 原卖一 ${e.validation_quotes.ask[0]?.[0]??'缺失'}`:'');
    $('book-metrics').innerHTML=metrics([['请求数量',n(t.requested_quantity)],['实际成交量',n(String(data.result.quantity).replace(/^-/,''))],['实际均价',data.result.average==null?'无成交':n(data.result.average)],['滑点 / bps',data.result.slippage_bps==null?'无成交':n(data.result.slippage_bps)]]);
    const levels=data.level_details;
    drawBook(levels,t.side);
    $('book-coverage').textContent=`仅归档 ${t.side} 侧 ${levels.length} 档（当时观察到 ${t.observed_level_count} 档）。买一 ${t.best_bid}，卖一 ${t.best_ask}。对侧仅保留最佳价，不画未保存深度。浅色为原数量，斜线为此前已消费，实色为本次实际成交；失败单的试算不计成交。`;
    $('book-levels').innerHTML=table(['价格','原始数量','此前已消费','本次试算','实际成交','累计实际成交'],levels.map((r,index)=>[esc(r.price),esc(r.original),esc(r.prior),esc(r.trial),esc(r.actual),esc(r.cumulative_actual)]));
    $('evidence-json').textContent=JSON.stringify(data,null,2);$('evidence-dialog').showModal();
  }
  function drawBook(levels,side){if(!levels.length){$('book-chart').textContent='未保存深度档位';return;}
    const cap=Math.max(...levels.map(r=>Number(r.original)),1),rowHeight=27,height=Math.max(150,levels.length*rowHeight+65);
    // All saved levels remain accessible in the table; chart scrolls rather than inventing/interpolating levels.
    let cumulative=0,points='';const total=levels.reduce((v,r)=>v+Math.max(0,Number(r.original)-Number(r.prior)),0)||1;
    const bars=levels.map((r,index)=>{const yy=38+index*rowHeight,prior=Math.min(Number(r.original),Number(r.prior));cumulative+=Math.max(0,Number(r.original)-prior);const px=625+cumulative/total*260;points+=`${px},${yy+10} `;
      return `<g><title>价格 ${esc(r.price)}；原量 ${esc(r.original)}；此前消费 ${esc(r.prior)}；试算 ${esc(r.trial)}；实际成交 ${esc(r.actual)}</title><text x="110" y="${yy+14}" text-anchor="end">${esc(r.price)}</text><rect x="125" y="${yy}" width="${Number(r.original)/cap*390}" height="18" class="book-original"/><rect x="125" y="${yy}" width="${prior/cap*390}" height="18" fill="url(#consumed-hatch)"/><rect x="${125+prior/cap*390}" y="${yy}" width="${Number(r.actual)/cap*390}" height="18" class="book-fill"/><text x="525" y="${yy+14}">${esc(n(r.original))}</text><circle cx="${px}" cy="${yy+10}" r="3" class="depth-point"/></g>`;
    }).join('');
    $('book-chart').innerHTML=`<svg viewBox="0 0 960 ${height}" class="order-book ${side==='asks'?'ask':'bid'}" role="img" aria-label="已归档单边盘口档位和累计可用深度"><defs><pattern id="consumed-hatch" width="6" height="6" patternUnits="userSpaceOnUse"><path d="M0 6L6 0" class="hatch"/></pattern></defs><text x="125" y="20">${side==='asks'?'ASK 卖盘':'BID 买盘'} · 原数量 / 实际成交</text><text x="625" y="20">累计可用深度（扣此前消费）</text>${bars}<polyline points="${points}" class="depth-line"/><text x="625" y="${height-10}">0</text><text x="885" y="${height-10}" text-anchor="end">${esc(n(total))}</text></svg>`;
  }
  window.PaperDataCenter={mount,refresh,showBook};
})();
