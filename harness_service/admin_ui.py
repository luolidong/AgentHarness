"""Same-origin read-only tenant console; no cookies, external assets or storage."""
import base64
import hashlib

_SCRIPT=r"""
const el=id=>document.getElementById(id);
let token='',cursor=0,generation=0;
const status=(s)=>{el('status').textContent=s};
async function api(path,epoch){
  const r=await fetch(path,{headers:{Authorization:'Bearer '+token},cache:'no-store',redirect:'error'});
  if(!r.ok)throw Error('Request denied or unavailable ('+r.status+')');
  const data=await r.json();if(epoch!==generation)throw Error('Stale request');return data;
}
function table(id,rows,keys,append=false){
  const body=el(id);if(!append)body.replaceChildren();
  for(const row of rows){
    const tr=document.createElement('tr');
    for(const k of keys){const td=document.createElement('td');td.textContent=String(row[k]??'—');tr.append(td)}
    body.append(tr);
  }
}
async function readAudit(epoch,append=false){
  el('next').disabled=true;const p=await api('/v1/admin/audit/'+cursor,epoch);
  table('events',p.events,['sequence','at','actor','action','outcome'],append);
  cursor=p.next_cursor;el('next').disabled=p.events.length===0;
}
async function refresh(){
  const epoch=++generation;
  try{
    el('refresh').disabled=true;status('Loading…');
    const [o,ops]=await Promise.all([api('/v1/admin/overview',epoch),api('/v1/operations',epoch)]);
    el('tenant').textContent=o.tenant;el('actor').textContent=o.actor;
    for(const k of ['ready','claimed','parked','blocked','done'])el(k).textContent=String(ops.queue[k]??0);
    table('people',o.principals.map(p=>({...p,external:p.external?'External':'Local',revoked:p.revoked?'Revoked':p.expires_at<=Date.now()/1000?'Expired':'Active'})),['actor','role','external','revoked']);
    table('plugins',o.plugins.map(p=>({...p,tools:p.tools.join(', ')})),['plugin_id','version','state','tools']);
    cursor=0;await readAudit(epoch);if(epoch===generation)status('Loaded');
  }catch(e){if(epoch===generation){clear();status(e.message)}}
  finally{if(epoch===generation)el('refresh').disabled=false}
}
function clear(){
  generation++;token='';cursor=0;el('refresh').disabled=false;el('credential').value='';el('tenant').textContent='—';el('actor').textContent='—';
  for(const id of ['ready','claimed','parked','blocked','done'])el(id).textContent='—';
  for(const id of ['people','plugins','events'])el(id).replaceChildren();el('next').disabled=true;
}
el('login').addEventListener('submit',e=>{e.preventDefault();const credential=el('credential').value.trim();clear();token=credential;refresh()});
el('refresh').addEventListener('click',()=>{if(token)refresh()});
el('logout').addEventListener('click',()=>{clear();status('Credentials cleared')});
el('next').addEventListener('click',async()=>{const epoch=generation;try{await readAudit(epoch,true)}catch(e){if(epoch===generation){clear();status(e.message)}}});
"""
_CSS="""
:root{color-scheme:light;font:15px system-ui,sans-serif;color:#172635;background:#f3f6fa}*{box-sizing:border-box}
body{margin:0}header{background:#142c42;color:white;padding:20px 5%;display:flex;justify-content:space-between;align-items:center}
h1{font-size:20px;margin:0}main{max-width:1180px;margin:28px auto;padding:0 20px}section{background:white;border:1px solid #dce4ec;border-radius:12px;padding:18px;margin:16px 0}
h2{font-size:17px;margin:0 0 14px}.actions{display:flex;gap:10px;flex-wrap:wrap;align-items:center}input,button{font:inherit;border-radius:7px;padding:10px;border:1px solid #c5d1de}input{min-width:240px;flex:1}button{background:#215d79;color:white;cursor:pointer}button:disabled{opacity:.5}
#logout{background:#52677b}.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:12px}.stat{background:#eef4f7;border-radius:8px;padding:14px}.num{display:block;font-size:27px;font-weight:650}small{color:#52677b}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;border-bottom:1px solid #e4ebf2;padding:10px;overflow-wrap:anywhere}th{color:#405670;background:#f7f9fb}.scroll{overflow-x:auto}#status{color:#52677b}label{font-weight:600}
"""
_HTML="""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Harness Control | Tenant Console</title><style>"""+_CSS+"""</style></head><body>
<header><h1>Harness Control</h1><span>Tenant auditor · Read only</span></header><main>
<section><form id="login" class="actions"><label for="credential">Bearer credential</label><input id="credential" type="password" autocomplete="off" required maxlength="8192"><button>Connect</button><button type="button" id="refresh">Refresh</button><button type="button" id="logout">Clear</button></form><p id="status" role="status">Enter an authorized auditor credential.</p></section>
<section><h2>Tenant <span id="tenant">—</span> · <span id="actor">—</span></h2><div class="stats">
<div class="stat"><small>Ready</small><span class="num" id="ready">—</span></div><div class="stat"><small>Claimed</small><span class="num" id="claimed">—</span></div><div class="stat"><small>Parked</small><span class="num" id="parked">—</span></div><div class="stat"><small>Blocked</small><span class="num" id="blocked">—</span></div><div class="stat"><small>Done</small><span class="num" id="done">—</span></div></div></section>
<section><h2>Identities</h2><div class="scroll"><table><thead><tr><th>Actor</th><th>Role</th><th>Authentication</th><th>Status</th></tr></thead><tbody id="people"></tbody></table></div></section>
<section><h2>Granted plugins</h2><div class="scroll"><table><thead><tr><th>Plugin</th><th>Version</th><th>Admission</th><th>Tools</th></tr></thead><tbody id="plugins"></tbody></table></div></section>
<section><h2>Tenant audit</h2><div class="scroll"><table><thead><tr><th>Sequence</th><th>Time</th><th>Actor</th><th>Action</th><th>Outcome</th></tr></thead><tbody id="events"></tbody></table></div><p><button id="next" disabled>Next audit page</button></p></section>
</main><script>"""+_SCRIPT+"""</script></body></html>"""
def page():
    digest=base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode()
    return _HTML.encode(),f"default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
