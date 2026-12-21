const root=document.getElementById('dns20');
const $=key=>root.querySelector('#'+key+'20');
const put=(id,s)=>$(id).textContent=s;
const fmt=x=>x==null?'—':x.toFixed(2)+' ms';
const hex=x=>x==null?'—':'0x'+x.toString(16).toUpperCase().padStart(4,'0');
const tone=r=>r==='HIT'?'good':r==='MISS'?'hot':'fail';
let busy=false, last=null, recorded=0, state=null, online=false;
let queries=[], logs=[], output=[], expanded=false, latest=0, currentView='';
let demoText='', historyKey='', page='overview';
const setBusy=on=>{
  busy=on;
  controls();
};
function path(via,result){
  for(const [key,on] of Object.entries({link:!!via,fork:['Primary','Backup'].includes(via),wayP:via==='Primary',wayB:via==='Backup'})){
    const el=$(key);
    el.classList.remove('live');
    if(on){void el.offsetWidth;el.classList.add('live')}
  }
  $('forward').classList.toggle('hit',result==='HIT');
  $('forward').classList.toggle('active',result!=='HIT'&&!!via);
  for(const side of ['P','B'])$('server'+side).classList.toggle('active',via===(side==='P'?'Primary':'Backup'));
  put('cache',result==='HIT'||result==='MISS'?'Cache '+result:'Cache');
  $('cache').className='pill '+(result==='HIT'?'good':result==='MISS'?'hot':'');
}
function clock(){
  const left=last?.ttl==null?null:Math.max(0,last.ttl-Math.floor((performance.now()-recorded)/1000));
  put('ttl',left==null?'—':left?left+' s':'Expired');
  $('bar').style.width=(left?100*left/Math.max(1,last.ttl,last.original||0):0)+'%';
}
setInterval(clock,300);
function display(d){
  last=d;recorded=performance.now()-(d.age||0)*1000;
  clock();path(d.via,d.result);
  put('result',d.result);$('result').className='pill '+tone(d.result);
  put('addr',d.ip||d.rcode);put('name',d.name+' · '+d.type+(d.rcode?' · '+d.rcode:''));
  put('lat',fmt(d.ms));put('via',d.via||'—');put('qid',hex(d.id));put('rid',hex(d.reply));
  put('info',d.note);
}

const titleCase=x=>x&&x!=='NONE'?x[0]+x.slice(1).toLowerCase():'';
const pause=ms=>new Promise(done=>setTimeout(done,ms));
function el(tag,cls='',str=''){
  const e=document.createElement(tag);
  e.className=cls;e.textContent=str;
  return e;
}
for(let i=1;i<=20;i++)$('labs').append(new Option('test'+i+'.lab'));
$('labs').append(new Option('missing.lab'));

async function api(action,fields={}){
  const r=await fetch('/api/action',{method:'POST',
    headers:{'Content-Type':'application/json','X-DNS-GUI':'1'},
    body:JSON.stringify({action,...fields})});
  const data=await r.json();
  if(!r.ok||!data.ok)throw Error(data.error||'Action failed.');
  return data;
}

function notify(s){
  put('message',s);$('notice').hidden=!s;
  $('dismiss').hidden=!!state?.demo.running;
}
function controls(){
  const locked=!online||busy||state?.job.running||state?.demo.running;
  root.querySelectorAll('#query20 input,#query20 select,#query20 button:not(#record20):not(#menu20),#actions20 button,[data-job],#dialog20 button:not(#close20)').forEach(b=>b.disabled=!!locked);
  if(state){
    $('flush').disabled=locked||!state.forwarder.cache;
    $('run').disabled=$('pair').disabled=locked||!state.forwarder.running;
    $('cancel').hidden=!state.demo.running;
    $('dismiss').hidden=!!state.demo.running;
  }
}
function route(d){
  const ip=d.answers?.[0]?.data;
  const ttl=d.answers?.[0]?.ttl;
  const via=titleCase(d.upstream);
  return {name:d.name,type:d.type,id:d.id,reply:d.reply_id,ms:d.ms,ip,ttl,via,
    original:queries.slice().reverse().find(r=>r.type===d.type&&r.name.toLowerCase()===d.name.toLowerCase()&&r.result==="MISS"&&r.response?.answers[0]?.data===ip)?.response?.answers[0]?.ttl,rcode:d.rcode,result:d.result||d.rcode||'—',
    note:d.matches_zone===false?'Answer differs from the current zone. Check TTL and record changes.':
      d.rcode==='REFUSED'?'Only A and AAAA are supported.':
      d.rcode==='SERVFAIL'?'No upstream answered after retries.':
      d.rcode==='NXDOMAIN'?'Name absent from the lab zone.':''};
}
async function queryDNS(name,type){
  const r=await api('query',{name,type});
  latest=Math.max(latest,r.seq||0);
  return route(r);
}


async function send(pair,repeat=1){
  if(busy)return;
  const name=$('domain').value.trim().toLowerCase().replace(/\.$/,'');
  const type=$('type').value;
  if(!/^[a-z0-9-]+(?:\.[a-z0-9-]+)*\.lab$/.test(name)){put('info','Enter a lab domain such as test1.lab');return}
  setBusy(true);notify("");
  try{
    const run=async()=>{
      put('info','Waiting for '+name+'…');path('Pending','');
      const data=await queryDNS(name,type);
      display(data);return data;
    };
    const a=await run();
    for(let i=1;i<repeat;i++)await run();
    if(pair&&a.ip){
      await pause(1300);const b=await run();
      if(a.result==='MISS'&&b.result==='HIT'&&b.ms>0&&a.ip===b.ip)
        put('info',fmt(a.ms)+' → '+fmt(b.ms)+' · '+(a.ms/b.ms).toFixed(1)+'× speedup for this pair.');
      else if(a.result==='HIT'&&b.result==='HIT')put('info','Both were hits. Clear the cache to measure a miss first.');
    }
  }catch(e){path(null,'');put('info',e.message)}
  finally{setBusy(false)}
}
$('query').onsubmit=e=>{e.preventDefault();send(false)};
$('pair').onclick=()=>send(true);

// The history is built from forwarder events. Dashboard clients add their observed
// reply data after checking the sender, question and transaction ID.
function historyRows(){
  const rows=queries.slice(expanded?-800:-3).reverse();
  const body=$('rows'), header=body.firstElementChild;
  const fragment=document.createDocumentFragment();
  for(const r of rows){
    const q=r.response;
    const ttl=q?.answers?.[0]?.ttl;
    const row=el('div','logrow');
    row.title=r.client+' · '+r.type+' · '+(q?.rcode||'External client')+' · forwarder '+fmt(r.ms);
    [r.t.slice(0,8),r.name,r.type,r.result,titleCase(r.upstream)||'—',ttl==null?'—':ttl+' s',fmt(q?.ms??r.ms)].forEach((s,i)=>{
      row.append(el('span',i===3?'pill '+tone(s):i===1?'mono':'',s));
    });
    fragment.append(row);
  }
  body.replaceChildren(header,fragment);
  $('empty').hidden=!!rows.length;
  $('hist').hidden=queries.length<4;
  put('hist',expanded?'Show latest ↑':'View all →');
}
$('hist').onclick=()=>{expanded=!expanded;historyRows()};
function spark(id,values){
  const svg=$(id);
  svg.replaceChildren();
  if(values.length<2)return;
  const max=Math.max(1,...values);
  const points=values.map((n,i)=>[i*88/(values.length-1)+1,34-n*31/max].join(',')).join(' ');
  for(const fill of [true,false]){
    const p=document.createElementNS('http://www.w3.org/2000/svg','polyline');
    p.setAttribute('points',fill?'1,35 '+points+' 89,35':points);
    p.setAttribute('fill',fill?'#ff671c19':'none');
    if(!fill){p.setAttribute('stroke','#fc6419');p.setAttribute('stroke-width','2.2');p.setAttribute('stroke-linejoin','round')}
    svg.append(p);
  }
}
function counters(s){
  const {stats:t,forwarder:f,servers:{primary:p,backup:b}}=s;
  const pct=Math.round(t.hit_ratio*100)+'%';
  const n=t.total-(t.counts.REFUSED||0);
  put('total',t.total);put('ratio',n?pct:'—');put('mean',n?fmt(t.avg_ms):'—');
  $('ring').style.setProperty('--value',pct);$('ring').dataset.label=n?pct:'';
  put('up',Object.values(f.upstream_sent).reduce((a,b)=>a+b,0));
  put('port',':'+f.port);put('primaryPort',':'+p.port);put('backupPort',':'+b.port);
  put('mode',s.job.running?'Experiment running':!f.running?'Forwarder off':!p.running||!b.running?'Lab degraded':'Lab online');
  $('mode').className='status'+(!f.running?' offline':!p.running||!b.running?' warn':'');
  put('stop',p.running?'Stop primary':'Start primary');
  $('forward').classList.toggle('off',!f.running);
  $('serverP').classList.toggle('off',!p.running);
  $('serverB').classList.toggle('off',!b.running);
  for(const [id,srv] of [['serverP',p],['serverB',b]]){
    $(id).title=(srv.running?'Running':'Stopped')+' · '+srv.delay_ms+' ms · '+Math.round(srv.loss*100)+'% loss';
  }
  const status=!f.running?'Forwarder stopped':f.primary_down?
    (b.running?'Backup active':'Backup unavailable')+(p.running?' · probing primary':''):
    p.running?'Primary active':b.running?'Primary stopped · '+f.timeouts+' timeouts':'Both servers stopped';
  put('delay',status);
  $('delay').className=!f.running?'offline':f.primary_down||!p.running?'warn':'';
  const metrics={'Cache entries':f.cache?f.cache.size+' / '+f.cache.max_entries:'Off',
    'Hits':t.counts.HIT||0,'Misses':t.counts.MISS||0,'Failed':t.counts.FAIL||0,'Refused':t.counts.REFUSED||0,
    'Median':fmt(t.median_ms),'95th percentile':fmt(t.p95_ms),'Timeouts':f.timeouts,'Failovers':f.failovers,
    'Health probes':f.probes,'Mismatches dropped':f.mismatch,'Coalesced':f.coalesced,
    'Primary replies':t.by_upstream.PRIMARY||0,'Backup replies':t.by_upstream.BACKUP||0,
    'Primary received':p.received,'Backup received':b.received,'Expired':f.cache?.expired||0,'Evictions':f.cache?.evictions||0};
  if($('detail').parentElement.open)$('detail').replaceChildren(...Object.entries(metrics).map(([k,v])=>{
    const box=el('div','',k);box.append(el('b','mono',v));return box
  }));
}
function showLogs(){
  $('eventsList').replaceChildren(...logs.slice().reverse().map(l=>{
    const row=el('div','event');
    row.append(el('span','mono',l.t),el('span','pill '+({good:'good',bad:'fail',warn:'hot',demo:'hot'}[l.kind]||''),l.kind),el('span','',l.text));return row;
  }));
}
function clearLast(){
  last=null;latest=0;clock();path(null,'');
  for(const k of ['lat','via','qid','rid'])put(k,'—');
  put('addr','Awaiting query');put('name','Choose a domain to begin');
  put('result','Ready');$('result').className='pill';put('info','');
}

function update(s){
  const previous=state;state=s;
  if(currentView!==s.view_id){
    if(currentView)clearLast();
    if(currentView.split('-')[0]!==s.view_id.split('-')[0])logs=[];
    currentView=s.view_id;queries=[];historyKey='';
  }
  counters(s);
  if($('dialog').open)settingsState();
  const combined=new Map(queries.map(r=>[r.seq,r]));
  for(const r of [...s.rows,...s.recent])combined.set(r.seq,r);
  queries=[...combined.values()].slice(-800);
  const key=s.seq+'-'+s.recent.map(r=>r.response?.seq||0).join(',');
  if(historyKey!==key||(!busy&&queries.at(-1)?.seq>latest)){
    historyKey=key;historyRows();
    spark('speed',queries.slice(-30).map(r=>r.ms));
    const buckets=Array(15).fill(0);
    const end=queries.at(-1)?.at||0;
    for(const r of queries){const age=Math.floor(end-r.at);if(age>=0&&age<15)buckets[14-age]++}
    spark('traffic',buckets);
    const row=queries.at(-1);
    if(row&&!busy&&row.seq>latest){
      if(row.response){
        const d=route(row.response);d.age=Math.max(0,s.now-row.at);
        display(d);latest=row.seq;
      }else if(!s.demo.running&&s.now-row.at>0.5){
        latest=row.seq;
        display({name:row.name,type:row.type,result:row.result,via:titleCase(row.upstream),rcode:'External client',note:'See client output for packet details.'});
      }
    }
  }
  logs=logs.concat(s.logs).slice(-400);
  if(s.logs.length||!previous)showLogs();
  if(s.demo.running){
    const recent=s.logs.filter(l=>l.kind!=='demo'||!l.text.includes(' -> ')).at(-1);
    if(recent)demoText=recent.text;
    notify(demoText||'Running '+s.demo.name+'…');
  }else if(previous?.demo.running){notify(logs.at(-1)?.text||'Demo stopped.');demoText=''}
  if(s.job.n<(previous?.job.n||0)||s.job.name!==previous?.job.name)output=[];
  output=output.concat(s.job.lines);
  if(s.job.lines.length||!previous||previous.job.exit!==s.job.exit){
    put('output',output.join('\n')||(s.job.running?'Starting…':'Select a test above.'));
    $('output').scrollTop=$('output').scrollHeight;
    if(previous?.job.running&&!s.job.running)results();
  }
  put('job',s.job.running?'Running':s.job.exit==null?'Idle':s.job.exit===0?'Complete':'Check output');
  $('job').className='pill '+(s.job.running?'hot':s.job.exit==null?'':s.job.exit===0?'good':'fail');
  controls();
}
async function poll(){
  try{
    const r=await fetch('/api/state?q='+(state?.seq||0)+'&l='+(state?.log_seq||0)+'&j='+output.length);
    if(!r.ok)throw Error('Dashboard HTTP '+r.status);
    const s=await r.json();
    online=true;
    if(state&&s.view_id.split('-')[0]!==currentView.split('-')[0]){state=null;output=[];return}
    update(s);$('error').hidden=true;
  }catch(e){
    online=false;controls();$('error').hidden=false;
    put('error','Live update interrupted. '+e.message+' · Retrying…');
    put('mode','Disconnected');$('mode').className='status offline';
  }finally{setTimeout(poll,online?350:1600)}
}

// Secondary panels and lab controls
async function results(){
  const box=$('files');
  try{
    const r=await fetch('/api/results');
    const {files}=await r.json();
    box.replaceChildren();
    if(!files.length)box.textContent='Run experiments to generate graphs and tables.';
    for(const name of files){
      const url='/results/'+encodeURIComponent(name);
      const a=el('a','',name+' ↓');a.href=url;a.download=name;box.append(a);
      if(name.endsWith('.png')){
        const img=el('img');img.loading='lazy';img.alt=name;img.src=url+'?t='+Date.now();box.append(img);
      }else if(name.endsWith('.md')){
        const block=el('pre');box.append(block);
        block.textContent=await (await fetch(url)).text();
      }
    }
  }catch(e){box.textContent=e.message}
}
$('refresh').onclick=results;
for(const b of root.querySelectorAll('[data-page]'))b.onclick=()=>{
  page=b.dataset.page;
  for(const item of root.querySelectorAll('[data-page]')){
    const selected=item===b;item.setAttribute('aria-pressed',selected);$(item.dataset.page).hidden=!selected;
  }
  if(page==='experiments')results();
};
async function act(action,params={},feedback=''){
  if(busy)return;
  setBusy(true);
  try{
    await api(action,params);
    if($('dialog').open)put('feedback',feedback||'Applied.');
    else if(feedback)notify(feedback);
    if(action==='clear_cache'){
      put('cache','Empty');$('cache').className='pill';path(null,'');
      put('info','Last reply shown. Cache cleared.');
    }
    await pause(400);
  }catch(e){
    if($('dialog').open)put('feedback',e.message);
    else if(page==='experiments')put('output',e.message);
    else notify(e.message);
  }finally{setBusy(false)}
}
$('stop').onclick=()=>act('server_toggle',{role:'primary'});
$('flush').onclick=()=>act('clear_cache');
$('reset').onclick=()=>act('reset_view',{},'Query view reset.');
$('dismiss').onclick=()=>notify('');
$('cancel').onclick=async()=>{try{await api('demo_stop')}catch(e){notify(e.message)}};
const choices=$('choices');
function menu(open){
  choices.hidden=!open;$('menu').setAttribute('aria-expanded',open);
}
$('menu').onclick=()=>menu(choices.hidden);
document.addEventListener('click',e=>{if(!$('menu').contains(e.target))menu(false)});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!choices.hidden){menu(false);$('menu').focus()}});
for(const b of root.querySelectorAll('[data-demo]'))b.onclick=()=>{
  const which=b.dataset.demo;
  if(which==='ten')return send(false,10);
  if(which==='cache'&&!state.forwarder.cache&&state.forwarder.running){
    notify('Enable caching in Settings to run this demo.');return;
  }
  demoText='Starting '+b.textContent+'…';notify(demoText);
  act(which==='burst'?'burst':'demo',{which});
};
for(const b of root.querySelectorAll('[data-job]'))b.onclick=()=>{
  if(b.dataset.job==='quick'&&!confirm('Quick experiments can replace previous results. Continue?'))return;
  output=[];put('output','Starting…');act('job',{kind:b.dataset.job});
};
function settingsState(){
  if(!state)return;
  const f=state.forwarder;
  put('fwdLabel','Forwarder · :'+f.port);put('toggle',f.running?'Stop':'Start');
  for(const [role,srv] of Object.entries(state.servers)){
    put(role+'Label',titleCase(role.toUpperCase())+' · :'+srv.port);
    put(role+'Switch',srv.running?'Stop':'Start');
  }
}
$('settings').onclick=()=>{
  if(!state)return;
  settingsState();
  $('enabled').checked=state.forwarder.cache_enabled;
  $('coal').checked=state.forwarder.coalesce;
  for(const [role,srv] of Object.entries(state.servers)){
    $(role+'Delay').value=srv.delay_ms;$(role+'Loss').value=+(srv.loss*100).toFixed(3);
  }
  $('seconds').value=state.servers.primary.ttl;
  put('feedback','Controls affect the live lab.');$('dialog').showModal();
};
$('close').onclick=()=>$('dialog').close();
$('toggle').onclick=()=>act('forwarder_toggle');
$('options').onclick=()=>act('options',{cache:$('enabled').checked,coalesce:$('coal').checked});
for(const b of root.querySelectorAll('[data-toggle]'))b.onclick=()=>act('server_toggle',{role:b.dataset.toggle});
for(const form of root.querySelectorAll('[data-role]'))form.onsubmit=e=>{
  e.preventDefault();const role=form.dataset.role;
  act('server_set',{role,delay:+$(role+'Delay').value,loss:+$(role+'Loss').value/100});
};
$('timeForm').onsubmit=e=>{e.preventDefault();act('set_ttl',{ttl:+$('seconds').value},'TTL applied to both servers.')};
$('ipForm').onsubmit=e=>{e.preventDefault();act('set_record',{name:$('editName').value,ip:$('editIP').value},'Record changed on both servers.')};

// Capture is local. The browser always asks the user to pick the tab.
const record=$('record'), save=$('save');
let recording=null,stream=null,videoURL;
record.onclick=async()=>{
  if(recording?.state==='recording'){recording.stop();return}
  if(!navigator.mediaDevices?.getDisplayMedia||!window.MediaRecorder){
    put('info','Tab recording is unavailable here. Try desktop Chrome or Edge on localhost.');return;
  }
  record.disabled=true;
  try{
    stream=await navigator.mediaDevices.getDisplayMedia({video:{frameRate:30},audio:false,preferCurrentTab:true});
    const mime=['video/webm;codecs=vp9','video/webm;codecs=vp8','video/webm'].find(t=>MediaRecorder.isTypeSupported(t));
    const rec=new MediaRecorder(stream,mime?{mimeType:mime}:{});
    const chunks=[];
    rec.ondataavailable=e=>{if(e.data.size)chunks.push(e.data)};
    rec.onstop=()=>{
      $('finish').hidden=true;
      put('captureLabel','Recording stopped. Save your clip before leaving this tab.');
      record.textContent='● Record tab';record.classList.remove('fail');
      stream.getTracks().forEach(t=>t.stop());
      if(!chunks.length){$('capture').hidden=true;put('info','Recording was empty. Please try again.');return}
      if(videoURL)URL.revokeObjectURL(videoURL);
      videoURL=URL.createObjectURL(new Blob(chunks,{type:rec.mimeType}));
      save.href=videoURL;save.download='DNS-Group20-'+Date.now()+(rec.mimeType.includes('mp4')?'.mp4':'.webm');
      save.hidden=false;
      put('info','Recording complete. Save your clip before closing this tab.');
    };
    stream.getVideoTracks()[0].onended=()=>{if(rec.state==='recording')rec.stop()};
    rec.start(1000);recording=rec;
    $('capture').hidden=false;$('finish').hidden=false;save.hidden=true;
    put('captureLabel','● Recording · video only');
    record.textContent='■ Stop recording';record.classList.add('fail');
  }catch(e){stream?.getTracks().forEach(t=>t.stop());put('info','Recording did not start. Select this tab when prompted.')}
  finally{record.disabled=false}
};

$('finish').onclick=()=>{if(recording?.state==='recording')recording.stop()};
controls();
poll();
