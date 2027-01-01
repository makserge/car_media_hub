"""One small script shared by every page of the ingress UI (the "session guard").

Behind ingress Home Assistant checks a short-lived ingress session cookie before a request reaches this add-on. When the
cookie has expired (idle tab, tab or Companion app woken from sleep, a bookmarked link) the answer is a bare 401 from Home
Assistant, never from the add-on (its middleware only sends JSON 403). The script:

* wraps ``fetch`` / ``XMLHttpRequest`` (same origin only): a 401, or a 403 that is an HTML page, starts a recovery with a small
  "Reconnecting" banner: probe the ``ping`` route, back-off 1, 2, 4, 8, 16 s (5 tries), reload the frame with a cache-busting
  query once the probe works (from the third try the whole Home Assistant page is reloaded, which renews the ingress session);
  after the last try the banner offers a manual Reload button. The tries are counted in ``sessionStorage`` so reloads cannot
  loop for ever;
* probes ``ping`` on visibilitychange / focus / online / pageshow (always after more than 3 minutes hidden);
* holds timer callbacks (setTimeout / setInterval) while the page is hidden and runs them again when it is visible and alive;
* keeps add-on-internal links inside the page: ``target=_blank`` / ``window.open`` to the same origin open as an in-page
  sub-view (iframe with a small tab bar and a Back button), because the Companion app opens a new window in an EXTERNAL
  browser that has no ingress cookie (401);
* downloads (``a[download]``) are done with fetch -> Blob -> temporary ``a[download]``; a notice offers "Show" / "Open" as an
  in-page fallback, because the WebView's download manager has no session cookie either.

``window.cmhSession.probe(url)`` lets a WebSocket page ask after a close whether the cause was a 401. A page below the
add-on root declares it with ``<meta name="cmh-root" content="../">`` (default ``./``).
"""
from __future__ import annotations

SESSION_GUARD_JS = r"""(function(){
if(window.cmhSession)return;
var S=window.cmhSession={dead:false,recovering:false,failed:false};
var ST=window.setTimeout,CT=window.clearTimeout,SI=window.setInterval;
var KEY='cmh-recover',MAXTRY=5,HIDDEN_MS=180000;
function root(){var m=document.querySelector('meta[name=cmh-root]');return m?m.content:'./';}
function same(u){try{return new URL(u,location.href).origin===location.origin;}catch(e){return true;}}
function store(v){try{if(v===null)sessionStorage.removeItem(KEY);else sessionStorage.setItem(KEY,JSON.stringify(v));}catch(e){}}
function load(){try{var v=JSON.parse(sessionStorage.getItem(KEY)||'null');if(v&&Date.now()-v.t<600000)return v;}catch(e){}return {n:0,t:Date.now()};}
function el(tag,css,text){var e=document.createElement(tag);if(css)e.style.cssText=css;if(text)e.textContent=text;return e;}
var BCSS='font:inherit;padding:4px 14px;border:0;border-radius:4px;background:#fff;color:#000;cursor:pointer';
function topReload(){try{if(window.top&&window.top!==window){window.top.location.reload();return;}}catch(e){}location.reload();}
function bust(){var u=new URL(location.href);u.searchParams.set('_cmh',String(Date.now()));location.replace(u.toString());}
function reload(){store(null);topReload();}
S.reload=reload;
/* ---- banner */
var banner=null,btext=null,bbtn=null;
function showBanner(text,manual){
function build(){if(!banner||!banner.parentNode){
banner=el('div','position:fixed;left:0;right:0;top:0;z-index:2147483647;padding:8px 12px;background:#b9770e;color:#fff;font:14px system-ui,sans-serif;display:flex;gap:12px;align-items:center;justify-content:center;box-shadow:0 2px 8px rgba(0,0,0,.4)');
banner.id='cmh-session-expired';banner.setAttribute('role','alert');
btext=el('span');bbtn=el('button',BCSS,'Reload');bbtn.type='button';bbtn.onclick=reload;
banner.appendChild(btext);banner.appendChild(bbtn);(document.body||document.documentElement).appendChild(banner);}
btext.textContent=text;bbtn.style.display=manual?'':'none';}
if(document.body)build();else document.addEventListener('DOMContentLoaded',build);}
function hideBanner(){if(banner&&banner.parentNode)banner.parentNode.removeChild(banner);banner=null;}
/* ---- recovery */
var F=window.fetch;
function ping(){return F(root()+'ping?_='+Date.now(),{cache:'no-store',credentials:'same-origin',headers:{'Accept':'application/json'}}).then(function(r){return r.ok;},function(){return null;});}
function failure(r){if(!r||!same(r.url))return false;if(r.status===401)return true;
if(r.status===403){var c=(r.headers&&r.headers.get('content-type'))||'';return c.indexOf('text/html')>=0;}return false;}
function recover(){
if(S.recovering||S.failed)return;S.recovering=true;S.dead=true;
var st=load();
(function attempt(){
if(st.n>=MAXTRY){S.recovering=false;S.failed=true;store(st);showBanner('Connection to Home Assistant lost - the session could not be renewed',true);return;}
showBanner('Reconnecting...',false);
var delay=Math.min(16000,1000*Math.pow(2,st.n));st.n++;store(st);
ST(function(){ping().then(function(ok){
if(ok){S.recovering=false;S.dead=false;hideBanner();bust();return;}  /* alive again: a fresh page with the current session */
if(st.n>=3){topReload();return;}  /* the frame alone cannot renew the session: the whole Home Assistant page can */
attempt();});},delay);})();}
S.expire=recover;S.recover=recover;
S.ok=function(){S.dead=false;store(null);};  /* a page that loaded and answers ping clears the counter */
/* ---- fetch / XHR */
if(F)window.fetch=function(){
if(S.failed)return new Promise(function(){});  /* no more requests; the banner tells the user what to do */
return F.apply(this,arguments).then(function(r){if(failure(r)){recover();return new Promise(function(){});}return r;});};
var X=window.XMLHttpRequest;
if(X&&X.prototype.send){var send=X.prototype.send;
X.prototype.send=function(){var x=this;
x.addEventListener('loadend',function(){if(same(x.responseURL)&&(x.status===401||(x.status===403&&/text\/html/.test(x.getResponseHeader('content-type')||''))))recover();});
return send.apply(x,arguments);};}
/* after a WebSocket close: resolves true while the session is fine (or the check could not run), false after a 401 */
S.probe=function(url){return F(url,{cache:'no-store'}).then(function(r){if(failure(r)){recover();return false;}return true;},function(){return !S.dead;});};
/* ---- probes on wake-up */
var hiddenAt=0,lastProbe=0,held=[];
function runHeld(){var h=held;held=[];h.forEach(function(f){try{f();}catch(e){}});}
function check(force){if(S.failed||S.recovering)return;var n=Date.now();if(!force&&n-lastProbe<5000){if(!document.hidden)runHeld();return;}lastProbe=n;
ping().then(function(ok){if(ok===true){S.ok();runHeld();}else if(ok===false){recover();}else{ST(function(){check(true);},3000);}});}
document.addEventListener('visibilitychange',function(){
if(document.hidden){hiddenAt=Date.now();return;}
var long=hiddenAt&&Date.now()-hiddenAt>HIDDEN_MS;hiddenAt=0;check(long);});
window.addEventListener('focus',function(){check(false);});
window.addEventListener('online',function(){check(true);});
window.addEventListener('pageshow',function(e){if(e.persisted)check(true);});
ST(function(){if(!document.hidden)ping().then(function(ok){if(ok===true)S.ok();});},1500);
/* ---- timers stand still while the page is hidden */
function wrapT(orig,repeat){return function(fn){
if(typeof fn!=='function')return orig.apply(this,arguments);
var a=Array.prototype.slice.call(arguments);
a[0]=function(){if(document.hidden){if(!repeat&&held.indexOf(fn)<0)held.push(fn);return;}return fn.apply(this,arguments);};
return orig.apply(this,a);};}
window.setTimeout=wrapT(ST,false);window.setInterval=wrapT(SI,true);
/* ---- in-page sub-views (instead of a new window / tab) */
var views=[],cur=-1,layer=null,bar=null,frames=null;
function label(u){try{var p=new URL(u,location.href).pathname.split('/').filter(Boolean);return decodeURIComponent(p[p.length-1]||'Home').slice(0,24);}catch(e){return 'view';}}
function render(){
if(!layer){layer=el('div','position:fixed;left:0;right:0;top:0;bottom:0;z-index:2147483000;background:Canvas;color:CanvasText;display:flex;flex-direction:column;font:14px system-ui,sans-serif');
bar=el('div','display:flex;gap:6px;align-items:center;padding:6px;background:#2a3b4d;color:#fff;overflow-x:auto;white-space:nowrap');
frames=el('div','flex:1;position:relative');layer.appendChild(bar);layer.appendChild(frames);document.body.appendChild(layer);}
bar.textContent='';
function btn(t,fn,on){var b=el('button',BCSS+(on?';background:#ffd54f':''),t);b.type='button';b.onclick=fn;bar.appendChild(b);return b;}
btn('← Back',function(){back();});
btn('Page',function(){cur=-1;render();});
views.forEach(function(v,i){btn(v.name,function(){cur=i;render();},i===cur);
var x=el('button',BCSS,'×');x.type='button';x.title='Close';x.onclick=function(){closeView(i);};bar.appendChild(x);});
layer.style.display=cur<0?'none':'flex';
views.forEach(function(v,i){v.f.style.display=i===cur?'block':'none';});}
function back(){var v=views[cur];if(!v)return;try{if(v.f.contentWindow.history.length>1){v.f.contentWindow.history.back();return;}}catch(e){}closeView(cur);}
function closeView(i){var v=views[i];if(!v)return;if(v.f.parentNode)v.f.parentNode.removeChild(v.f);views.splice(i,1);cur=views.length?Math.min(views.length-1,Math.max(0,i-1)):-1;render();}
S.view=function(u){
var abs=new URL(u,location.href).toString();
for(var i=0;i<views.length;i++)if(views[i].url===abs){cur=i;render();return;}
if(!document.body){location.href=abs;return;}
if(!layer)render();
var f=el('iframe','position:absolute;left:0;top:0;width:100%;height:100%;border:0;background:Canvas');f.src=abs;
frames.appendChild(f);views.push({url:abs,name:label(abs),f:f});cur=views.length-1;render();};
S.open=function(u){if(same(u))location.href=u;else window.open(u,'_blank','noopener');};
var WO=window.open;
window.open=function(u){if(u&&same(u)){S.view(u);return null;}return WO.apply(window,arguments);};
/* ---- downloads: fetch -> Blob -> temporary a[download] */
var note=null,noteT=0;
function toast(msg,actions){
if(!note){note=el('div','position:fixed;left:8px;right:8px;bottom:8px;z-index:2147483600;padding:8px 12px;background:#2a3b4d;color:#fff;border-radius:6px;font:14px system-ui,sans-serif;display:flex;gap:10px;align-items:center;flex-wrap:wrap;box-shadow:0 2px 8px rgba(0,0,0,.4)');document.body.appendChild(note);}
note.textContent='';note.style.display='flex';note.appendChild(el('span',null,msg));
(actions||[]).forEach(function(a){var b=el('button',BCSS,a[0]);b.type='button';b.onclick=a[1];note.appendChild(b);});
var c=el('button',BCSS,'OK');c.type='button';c.onclick=function(){note.style.display='none';};note.appendChild(c);
CT(noteT);noteT=ST(function(){if(note)note.style.display='none';},20000);}
function fname(r,a,u){var d=r.headers.get('content-disposition')||'',m=/filename\*=UTF-8''([^;]+)/i.exec(d)||/filename="?([^";]+)"?/i.exec(d);
if(m){try{return decodeURIComponent(m[1]);}catch(e){return m[1];}}
return (a&&a.getAttribute('download'))||label(u)||'download';}
function showText(blob,name){blob.text().then(function(t){
var w=el('div','position:fixed;left:0;right:0;top:0;bottom:0;z-index:2147483640;background:Canvas;color:CanvasText;display:flex;flex-direction:column');
var h=el('div','padding:6px;background:#2a3b4d;color:#fff;display:flex;gap:8px;align-items:center');h.appendChild(el('span',null,name));
var c=el('button',BCSS,'Close');c.type='button';c.onclick=function(){w.parentNode.removeChild(w);};h.appendChild(c);
var p=el('textarea','flex:1;width:100%;box-sizing:border-box;font:12px monospace');p.readOnly=true;p.value=t.length>500000?t.slice(0,500000)+'\n... (cut)':t;
w.appendChild(h);w.appendChild(p);document.body.appendChild(w);});}
S.download=function(url,a){
toast('Preparing download...');
return F(url,{credentials:'same-origin',cache:'no-store'}).then(function(r){
if(failure(r)){recover();return;}
if(!r.ok)throw new Error('HTTP '+r.status);
var name=fname(r,a,url);
return r.blob().then(function(b){
var href=URL.createObjectURL(b),t=document.createElement('a');t.href=href;t.download=name;t.style.display='none';document.body.appendChild(t);t.click();
ST(function(){document.body.removeChild(t);},0);ST(function(){URL.revokeObjectURL(href);},120000);
var acts=[];if(/^text\/|json|xml|csv|gpx/i.test(b.type||''))acts.push(['Show',function(){showText(b,name);}]);
else acts.push(['Open',function(){S.view(href);}]);
toast('Saved '+name+' ('+Math.max(1,Math.round(b.size/1024))+' KB). If nothing was saved, use Show / Open.',acts);});
}).catch(function(e){toast('Download failed: '+(e&&e.message||e));});};
document.addEventListener('click',function(ev){
if(ev.defaultPrevented||ev.button>0||ev.ctrlKey||ev.metaKey||ev.shiftKey)return;
var a=ev.target&&ev.target.closest?ev.target.closest('a[href]'):null;if(!a)return;
var h=a.getAttribute('href');if(!h||h.charAt(0)==='#'||/^(javascript|blob|data|mailto):/i.test(h))return;
if(a.hasAttribute('download')&&same(a.href)){ev.preventDefault();S.download(a.href,a);return;}
if(a.target==='_blank'&&same(a.href)){ev.preventDefault();S.view(a.href);}},true);
})();"""

SESSION_GUARD_TAG = "<script>" + SESSION_GUARD_JS + "</script>"
