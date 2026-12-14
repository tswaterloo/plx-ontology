import { DOOR_KINDS } from "./format";

// Shared by the server layout (which inlines it) and tests; not a client module.

/**
 * Runs inline in <head> (nonce-stamped, before Next.js hydrates and records the
 * URL): moves a #ticket= value into memory and removes the fragment. Kept
 * self-contained because it is serialised into the page.
 */
export const TICKET_BOOT_SCRIPT = `(()=>{try{var l=location,h=l.hash,m=h.match(/(?:^#|&)ticket=([^&]*)/);if(m){window.__plxTicket=decodeURIComponent(m[1]||"");history.replaceState(history.state,"",l.pathname+l.search);return}var s=l.search;if(/(?:^\\?|&)ticket=/.test(s)){var p=new URLSearchParams(s);window.__plxTicket=p.get("ticket")||"";p.delete("ticket");var q=p.toString();history.replaceState(history.state,"",l.pathname+(q?"?"+q:"")+h)}}catch(e){}})();`;

/**
 * Marks the page with the reader's system before it paints (<html data-os="win|mac|other">):
 * Windows draws text with ClearType, so its body text is set a touch heavier and its greys a
 * touch darker (globals.css).
 */
export const OS_BOOT_SCRIPT = `(()=>{try{var d=document.documentElement,u=navigator.userAgent;d.setAttribute("data-os",/Windows/.test(u)?"win":/Macintosh|Mac OS X|iPhone|iPad/.test(u)?"mac":"other");if(location.pathname!=="/signin"){d.setAttribute("data-shell","studio");d.setAttribute("data-w","")}}catch(e){}})();`;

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
  "/ask": "/api/ask/chats",
  "/assist": "/api/assist/jobs",
  "/insights": "/api/insights",
  "/artifacts": "/api/sharepoint/folders",
  "/ops": "/api/ops/status",
  "/templates": "/api/templates",
  "/data-health": "/api/trust",
  "/memory": "/api/memory",
  "/meetings": "/api/brief/meetings",
  "/activity": "/api/actions/log",
  "/team": "/api/team",
};
/** Routes whose page makes additional reads at once, started with the HTML too. */
export const EARLY_EXTRA_READS: Readonly<Record<string, readonly string[]>> = {
  "/assist": ["/api/suggestions", "/api/autopilot/drafts"],
  "/data-health": ["/api/data-health"],
};
const _compactMap = (m: Readonly<Record<string, string>>) =>
  Object.fromEntries(Object.entries(m).map(([k, v]) => [k, v.replace(/^\/api\//, "")]));
const _compactExtra = (m: Readonly<Record<string, readonly string[]>>) =>
  Object.fromEntries(Object.entries(m).map(([k, v]) => [k, v.map((u) => u.replace(/^\/api\//, ""))]));
export const EARLY_READS_SCRIPT = `(()=>{try{var w=window,l=location,P=JSON.parse,S=sessionStorage,B="/api/";if(typeof w.__plxTicket=="string"||/(?:^#|&)ticket=/.test(l.hash)||/(?:^\\?|&)ticket=/.test(l.search)||!w.fetch)return;var f=p=>{var h={Accept:"application/json","X-PLX-Wire":"1"},c=null;try{var v=S.getItem("plx.etag-session.v1  "+p),j=v&&P(v);if(j&&typeof j.etag=="string"&&typeof j.text=="string"){c=j;h["If-None-Match"]=j.etag}}catch(e){}return fetch(p,{credentials:"same-origin",headers:h}).then(r=>{var g=k=>{try{return r.headers?.get?.(k)??null}catch(e){return null}},x=()=>{try{r.body?.cancel?.()}catch(e){}},d=g("x-plx-door"),u=g("x-plx-session"),W=g("x-plx-wire")==="1",q=(o,s,b,t,e,D=d)=>({ok:o,status:s,body:b,text:t,etag:e,wire:W&&s!==304,door:D,session:u});if(r.status===304&&c){x();try{return q(!0,304,P(c.text),c.text,g("etag")||c.etag,d||(typeof c.door=="string"?c.door:null))}catch(e){return{ok:!1,status:304}}}if(!r.ok){x();return q(!1,r.status)}var e=g("etag");return r.text?r.text().then(t=>q(!0,r.status,P(t),t,e)):r.json().then(b=>q(!0,r.status,b,void 0,e))}).catch(()=>({ok:!1,status:0}))},p=l.pathname,E={at:Date.now(),config:f(B+"auth/config")},A=u=>E["r:"+B+u]=f(B+u);if(p==="/signin"){w.__plxEarly=E;return}E.me=f(B+"me");var va=!1;try{va=!!S.getItem("plx-view-as")}catch(e){}if(!va){A("sidebar");var M=${JSON.stringify(_compactMap(EARLY_ROUTE_READS))}[p],X=${JSON.stringify(_compactExtra(EARLY_EXTRA_READS))}[p],O=/^\\/object\\/([A-Za-z][A-Za-z0-9_]{0,59})\\/([^\\/]+)\\/?$/.exec(p);if(M)A(M);if(X)X.forEach(A);if(O){var id;try{id=decodeURIComponent(O[2])}catch(e){id=O[2]}if(id&&id.length<=700){var b="object/"+O[1]+"/"+encodeURIComponent(id),D=${JSON.stringify(DOOR_KINDS)}[O[1]];A(b+"?quick=1&core=1");A(b+"?quick=1");if(D&&id.indexOf(O[1]+":")===0)A("biz/page?"+new URLSearchParams({kind:D,record:id}))}}}w.__plxEarly=E}catch(e){}})();`;
