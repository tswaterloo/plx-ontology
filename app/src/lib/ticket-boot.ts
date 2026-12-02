import { DOOR_KINDS } from "./format";

// Shared by the server layout (which inlines it) and tests; not a client module.

/**
 * Runs inline in <head> (nonce-stamped, before Next.js hydrates and records the
 * URL): moves a #ticket= value into memory and removes the fragment. Kept
 * self-contained because it is serialised into the page.
 */
export const TICKET_BOOT_SCRIPT = `(function(){try{var h=location.hash,m=h.match(/(?:^#|&)ticket=([^&]*)/);if(m){window.__plxTicket=decodeURIComponent(m[1]||"");history.replaceState(history.state,"",location.pathname+location.search);return}var s=location.search;if(/(?:^\\?|&)ticket=/.test(s)){var p=new URLSearchParams(s);window.__plxTicket=p.get("ticket")||"";p.delete("ticket");var q=p.toString();history.replaceState(history.state,"",location.pathname+(q?"?"+q:"")+location.hash)}}catch(e){}})();`;

/**
 * Marks the page with the reader's system before it paints (<html data-os="win|mac|other">):
 * Windows draws text with ClearType, so its body text is set a touch heavier and its greys a
 * touch darker (globals.css).
 */
export const OS_BOOT_SCRIPT = `(function(){try{var d=document.documentElement,u=navigator.userAgent;d.setAttribute("data-os",/Windows/.test(u)?"win":/Macintosh|Mac OS X|iPhone|iPad/.test(u)?"mac":"other");if(location.pathname!=="/signin"){d.setAttribute("data-shell","studio");d.setAttribute("data-w","")}}catch(e){}})();`;

/**
 * Starts the sign-in check's two reads (/api/auth/config, /api/me) while the page's scripts
 * are still loading, instead of one after the other once React has started (measured 11-22:
 * they began 170-270 ms after the page's first byte and every page read waited on them).
 * Both are the reader's own (no view-as header applies to either). Not when an access link's
 * ticket is being handed over: that sign-in may change who the session is, so its check is
 * read after it, as before. `lib/api.ts` (`takeEarly`) uses each answer once, only while young.
 * It also starts the sidebar read and, for the pages listed in its map, the page's main read
 * (W1; each URL must equal the fetch the page makes, `getJson` takes it once as `r:<path>`).
 * Runs after TICKET_BOOT_SCRIPT, nonce-stamped; self-contained because it is serialised.
 */
/** Each page's main read, started with the HTML: the route's path to the read's URL, which must equal the
 * fetch the page makes (lib/api.ts). One list, here, for the script and the tests. */
export const EARLY_ROUTE_READS: Readonly<Record<string, string>> = {
  "/": "/api/home/needs",
  "/assist": "/api/assist/jobs",
  "/ops": "/api/ops/status",
  "/templates": "/api/templates",
  "/data-health": "/api/trust",
  "/memory": "/api/memory",
  "/meetings": "/api/brief/meetings",
  "/activity": "/api/actions/log",
  "/team": "/api/team",
};
/** Routes whose page makes a second read of its own at once (not through useRead), started with the HTML too. */
export const EARLY_EXTRA_READS: Readonly<Record<string, readonly string[]>> = {
  "/data-health": ["/api/data-health"],
};
export const EARLY_READS_SCRIPT = `(function(){try{if(typeof window.__plxTicket==="string"||/(?:^#|&)ticket=/.test(location.hash)||/(?:^\\?|&)ticket=/.test(location.search)||typeof fetch!=="function")return;var f=function(p,et){var h={Accept:"application/json"},c=null;if(et){try{var raw=sessionStorage.getItem("plx.etag-session.v1  "+p);if(raw){var j=JSON.parse(raw);if(j&&typeof j.etag==="string"&&typeof j.text==="string"){c=j;h["If-None-Match"]=j.etag}}}catch(e){}}return fetch(p,{credentials:"same-origin",headers:h}).then(function(r){var g=function(k){try{return r.headers&&typeof r.headers.get==="function"?r.headers.get(k):null}catch(e){return null}};var door=g("x-plx-door"),sess=g("x-plx-session");if(r.status===304&&c){try{if(r.body&&r.body.cancel)r.body.cancel()}catch(e){}try{return{ok:true,status:304,body:JSON.parse(c.text),text:c.text,etag:g("etag")||c.etag,door:door||(typeof c.door==="string"?c.door:null),session:sess}}catch(e){return{ok:false,status:304}}}if(!r.ok){try{if(r.body&&r.body.cancel)r.body.cancel()}catch(e){}return{ok:false,status:r.status,door:door,session:sess}}var etag=g("etag");if(typeof r.text==="function"){return r.text().then(function(t){return{ok:true,status:r.status,body:JSON.parse(t),text:t,etag:etag,door:door,session:sess}})}return r.json().then(function(b){return{ok:true,status:r.status,body:b,etag:etag,door:door,session:sess}})}).catch(function(){return{ok:false,status:0}})};var E={at:Date.now(),config:f("/api/auth/config",true)};if(location.pathname==="/signin"){window.__plxEarly=E;return}E.me=f("/api/me",true);var va=false;try{va=!!sessionStorage.getItem("plx-view-as")}catch(e){}if(!va){E["r:/api/sidebar"]=f("/api/sidebar",true);var M=${JSON.stringify(EARLY_ROUTE_READS)}[location.pathname];if(M)E["r:"+M]=f(M,true);var X=${JSON.stringify(EARLY_EXTRA_READS)}[location.pathname];if(X)for(var i=0;i<X.length;i++)E["r:"+X[i]]=f(X[i],true);var O=/^\\/object\\/([A-Za-z][A-Za-z0-9_]{0,59})\\/([^\\/]+)\\/?$/.exec(location.pathname);if(O){var id;try{id=decodeURIComponent(O[2])}catch(e){id=O[2]}if(id&&id.length<=700){var b="/api/object/"+O[1]+"/"+encodeURIComponent(id);E["r:"+b+"?quick=1&core=1"]=f(b+"?quick=1&core=1",true);E["r:"+b+"?quick=1"]=f(b+"?quick=1",true);var D=${JSON.stringify(DOOR_KINDS)}[O[1]];if(D&&id.indexOf(O[1]+":")===0){var bz="/api/biz/page?"+new URLSearchParams({kind:D,record:id}).toString();E["r:"+bz]=f(bz,true)}}}}window.__plxEarly=E}catch(e){}})();`;
