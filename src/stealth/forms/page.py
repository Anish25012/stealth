"""The scripts Stealth runs in a company's page: read its form, lock it, see what it says.

They run in a script world of Stealth's own, which the page's scripts can't reach. The page can
still name its boxes after a form's own properties (a hidden box called `action` is common, and
makes `form.action` return the box), so everything is read through the browser's own getters.
"""

from __future__ import annotations

import json

# Robot checks. MARKS are the providers' own names, looked for in the addresses of scripts and
# frames, in ids and classes, and in the names of boxes; WORDS are what a person is shown. Neither
# is a loose word: "robot" alone is in the name of a font, and "challenge" in ordinary text.
# One list, used before filling, before sending and after sending.
MARKS = (
    "captcha|turnstile|arkose|geetest|datadome|perimeterx|awswaf|aws-waf|cf-chl|"
    "challenges\\.cloudflare|challenge-platform|"
    "(?:^|[^a-z])(?:robots?|challenge(?:[-_]?(?:form|running|stage|widget|container))?)(?:[^a-z]|$)"
)
WORDS = (
    "captcha|\\ba robot\\b|\\brobot check\\b|press (?:and|&) hold|image puzzle|"
    "select all (?:the )?(?:images|squares)|(?:you are|you're|you\u2019re) (?:a )?human\\b|"
    "unusual traffic|security check|just a moment"
)

# Shared by the scripts below. `path` is the way to the form's own frame from the top page.
_SAFE = (
    (
        r"""
 const own=(proto,name,thing)=>{
   for(let p=proto;p;p=Object.getPrototypeOf(p)){
     const d=Object.getOwnPropertyDescriptor(p,name);
     if(d) return d.get ? d.get.call(thing) : d.value;
   }
 };
 const F=(form,name)=>own(HTMLFormElement.prototype,name,form);
 const D=(doc,name)=>own(Document.prototype,name,doc);
 const all=(root,css)=>[...(root.nodeType===9?Document:Element).prototype.querySelectorAll
    .call(root,css)];
 const attr=(e,name)=>Element.prototype.getAttribute.call(e,name);
 const framed=doc=>all(doc,'iframe').filter(f=>f.contentDocument);
 const marks=new RegExp(__MARKS__,'i'), words=new RegExp(__WORDS__,'i');
 // A search box is a form too, and never the one meant: it only fetches a page, and there is
 // nothing in it but words to look for. With nothing else on the page it is left as it is.
 const typed='input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=image])'+
   ':not([type=reset]),textarea';
 const seeks=f=>F(f,'method')==='get' && (()=>{ const boxes=all(f,typed);
   return boxes.length>0 && boxes.every(e=>e.localName==='input' &&
     (e.type==='search' || (e.type==='text' && /^(?:s|q|query|search|keywords?)$/i.test(e.name))));
 })();
 const theirs=doc=>all(doc,'form').filter(f=>!seeks(f));
 // A frame of another site can't be looked into. Its address, name and title say what it is;
 // one inside the form itself that Stealth can't name is taken for a check, to be safe.
 const looked=f=>!!f.contentDocument && !(/^(?:https?:)?\/\//i.test(attr(f,'src')||'') &&
   D(f.contentDocument,'URL')==='about:blank'); // refused by the gate, so it stayed empty
 const checked=doc=>words.test(D(doc,'body')?.innerText||'') ||
   all(doc,'[data-sitekey]').length>0 ||
   all(doc,'[class],[id]').some(e=>marks.test(attr(e,'id')||'')||marks.test(attr(e,'class')||''))||
   all(doc,'script[src]').some(e=>marks.test(attr(e,'src').replace(/[?#].*/,''))) ||
   all(doc,'iframe').some(f=>['src','name','title'].some(n=>marks.test(attr(f,n)||'')) ||
     (looked(f) ? checked(f.contentDocument) : !!f.closest('form')));
 const within=(path)=>{
   let doc=document;
   for(const i of path){ const f=all(doc,'iframe')[i]; doc=f&&f.contentDocument;
     if(!doc) return null; }
   return doc;
 };
"""
    )
    .replace("__MARKS__", json.dumps(MARKS))
    .replace("__WORDS__", json.dumps(WORDS))
)

# The largest value a box may hold, and the most a form may hold in all, before it is left alone.
VALUE, FORM = 256 * 1024, 2 * 1024 * 1024

# `full` also asks which words are plainly on show, which means scrolling to each of them.
READ = (
    r"""full => {"""
    + _SAFE
    + r"""
 const forms=[];
 const robot=checked(document);
 function visit(doc,path) {
   for(const [i,frame] of all(doc,'iframe').entries())
     if(frame.contentDocument) visit(frame.contentDocument,[...path,i]);
   for(const form of theirs(doc)) forms.push({form,path});
 }
 visit(document,[]);
 const result={url:location.href,action:'',method:'',fields:[],buttons:{},
    robot_check:robot,other_forms:forms.length>1,hidden:[],sends:[],adds:false,words:'',
    headings:[],legends:[],near:[],page:'',clear:[],huge:false,off:[],others:[],invalid:[]};
 if(forms.length!==1) return result;
 const {form,path}=forms[0];
 { // Far more than a form needs: not read at all, so that it can't hold Stealth up.
   let size=0, most=0; const boxes=[...F(form,'elements')];
   for(const e of boxes){ const n=String(e.value??'').length+String(e.name||'').length;
     size+=n; most=Math.max(most,n); }
   if(boxes.length>2000||most>__VALUE__||size>__FORM__){
     return {...result,url:D(document,'URL'),action:'-',method:'-',huge:true}; }
 }
 const page=own(Node.prototype,'ownerDocument',form);
 const view=D(page,'defaultView');
 const stood=[window,view].map(w=>[w,w.scrollX,w.scrollY]);

 // Seen by a person: a real size, on the page, not squeezed, faded, covered or see-through.
 const alpha=c=>{ const m=/^rgba?\(([^)]*)\)$/.exec(c); if(!m) return 1;
   const n=m[1].split(/[\s,/]+/).filter(Boolean); return n.length>3?parseFloat(n[3]):1; };
 const light=c=>{ const n=(/\(([^)]*)\)/.exec(c)?.[1]||'0 0 0').split(/[\s,/]+/).map(parseFloat)
     .slice(0,3).map(v=>{v/=255;return v<=.03928?v/12.92:((v+.055)/1.055)**2.4});
   return .2126*n[0]+.7152*n[1]+.0722*n[2]; };
 function legible(e,style){ // what is typed here would show
   const ink=style.webkitTextFillColor||style.color;
   if(alpha(ink)<.3) return false;
   for(let up=e;up;up=up.parentElement){
     const s=view.getComputedStyle(up);
     if(s.backgroundImage!=='none') return true;
     if(alpha(s.backgroundColor)>.5){
       const [a,b]=[light(ink),light(s.backgroundColor)].sort((x,y)=>y-x);
       return !((a+.05)/(b+.05)<1.3);
     }
   }
   return !(light(ink)>=.7);
 }
 function onShow(e,small){
   if(!e.getClientRects().length ||
      !e.checkVisibility({visibilityProperty:true,opacityProperty:true})) return null;
   const win=D(e.ownerDocument,'defaultView'), root=D(e.ownerDocument,'documentElement');
   e.scrollIntoView({block:'center',inline:'nearest',behavior:'instant'});
   const box=e.getBoundingClientRect();
   if(box.width<small||box.height<small) return null;
   if(box.right+win.scrollX<=0||box.bottom+win.scrollY<=0||
      box.left+win.scrollX>=Math.max(root.scrollWidth,win.innerWidth)||
      box.top+win.scrollY>=Math.max(root.scrollHeight,win.innerHeight)) return null;
   let [left,top,right,bottom]=[box.left,box.top,box.right,box.bottom], faded=1;
   for(let up=e;up;up=up.parentElement){
      const style=win.getComputedStyle(up);
      faded*=parseFloat(style.opacity);
      if(up===e||style.display==='contents') continue;
      if(style.clipPath!=='none'&&/inset\(\s*(?:50|100)%|circle\(\s*0/.test(style.clipPath))
         return null;
      if(up===root||up===D(e.ownerDocument,'body')||style.overflow==='visible') continue;
      const around=up.getBoundingClientRect();
      [left,top]=[Math.max(left,around.left),Math.max(top,around.top)];
      [right,bottom]=[Math.min(right,around.right),Math.min(bottom,around.bottom)];
   }
   if(faded<.3||right-left<small||bottom-top<small) return null;
   return {left,top,right,bottom};
 }
 function reached(e,box,also){ // nothing lies on top of it
   const doc=e.ownerDocument, y=(box.top+box.bottom)/2;
   const hits=[.12,.5,.88].map(part=>{
     const x=box.left+(box.right-box.left)*part;
     const hit=Document.prototype.elementFromPoint.call(doc,x,y);
     return !!hit&&(hit===e||e.contains(hit)||also.some(l=>l.contains(hit)));
   });
   return hits.filter(Boolean).length>=2;
 }
 function shown(e){
   const tick=['checkbox','radio'].includes(e.type);
   const box=onShow(e,tick?4:8);
   if(!box) return false;
   if(!reached(e,box,tick?[...(e.labels||[])]:[])) return false;
   const typed=e.localName==='textarea'||e.localName==='select'||
      (e.localName==='input'&&!tick&&!['submit','button','image'].includes(e.type));
   return !typed||legible(e,view.getComputedStyle(e));
 }
 let frames=true; // the frames around the form can be seen as well
 { let doc=document;
   for(const i of path){ const f=all(doc,'iframe')[i], box=onShow(f,8);
     frames&&=!!box&&reached(f,box,[]); doc=f.contentDocument; } }

 // Words a person can see. Buttons are left out: their own words are read with them.
 function said(root,skip='script,style,noscript,template,button,select,textarea'){
   const walk=page.createTreeWalker(root,NodeFilter.SHOW_TEXT); let out='',last=null;
   for(let n=walk.nextNode();n;n=walk.nextNode()){
     const e=n.parentElement;
     if(!e||e.closest(skip)||!n.data.trim()) continue;
     if(!e.checkVisibility({visibilityProperty:true,opacityProperty:true})) continue;
     let block=e; while(block!==root&&/^(inline|contents)/.test(
        view.getComputedStyle(block).display)) block=block.parentElement||root;
     out+=(last&&last!==block?'\n':'')+n.data.replace(/\s+/g,' '); last=block;
   }
   return out.trim();
 }
 // Every word drawn on the page, in order: also the ones the style draws (`content`), the ones in
 // a shadow root, and those in frames of the company's own. Each has the text node or the element
 // it came from, and where it stands: before the form (0), in it (1) or after it (2).
 const css=(e,p)=>D(e.ownerDocument,'defaultView').getComputedStyle(e,p);
 const SKIP=/^(?:script|style|noscript|template|textarea|select|datalist|object|title|head)$/;
 const quoted=text=>[...text.matchAll(/"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)'/g)]
    .map(m=>(m[1]??m[2]).replace(/\\(.)/g,'$1')).join('');
 const above=e=>e.parentElement||own(Node.prototype,'getRootNode',e).call(e).host||null;
 const inSight=e=>{
   if(css(e).visibility!=='visible') return false;
   let up=e; while(up&&css(up).display==='contents') up=above(up);
   return !up||up.checkVisibility({visibilityProperty:up===e,opacityProperty:true});
 };
 const drawn=[]; let block=0, nodes=0, zone=0;
 function put(text,n,e,heading){
   text=text.replace(/\s+/g,' ');
   if(text.trim()) drawn.push({text,n,e,block,zone,heading}); }
 function walk(root,heading){
   for(const n of Node.prototype.hasChildNodes.call(root)?own(Node.prototype,'childNodes',root):[]){
     if(++nodes>60000){ result.huge=true; return; }
     if(n.nodeType===3){ const e=n.parentElement||root.host;
       if(n.data.trim()&&e&&inSight(e)) put(n.data,n,e,heading); continue; }
     if(n.nodeType!==1||SKIP.test(n.localName)) continue;
     if(n.localName==='br'){ if(drawn.length) drawn[drawn.length-1].text+=' '; continue; }
     if(n===form) zone=1;
     const style=css(n), apart=!/^(?:inline|contents)/.test(style.display);
     const head=heading||n.matches(heads);
     if(apart) block++;
     if(inSight(n)) for(const p of ['::marker','::before'])
       put(quoted(css(n,p).content),null,n,head);
     if(style.display==='list-item'&&/^["']/.test(style.listStyleType))
       put(quoted(style.listStyleType),null,n,head);
     const shadow=own(Element.prototype,'shadowRoot',n);
     if(shadow) walk(shadow,head);
     if(n.localName==='iframe'){ const inner=n.contentDocument, body=inner&&D(inner,'body');
       if(body&&n.checkVisibility()) walk(body,head); }
     else walk(n,head);
     if(inSight(n)) put(quoted(css(n,'::after').content),null,n,head);
     if(apart) block++;
     if(n===form) zone=2;
   }
 }
 const lines=items=>{ const out=[]; let last=null;
   for(const d of items){ if(d.block===last) out[out.length-1][0]+=d.text;
     else out.push([d.text,!!d.heading]); last=d.block; }
   return out.map(([t,h])=>[t.trim(),h]).filter(([t])=>t); };
 // Whether nothing lies over some words, and they could be read. Compared later with the same
 // question asked again, so what matters is that the answer is the same each time.
 let ghosts=null; // painted things the mouse goes through, which a page can hide words behind
 const painted=s=>alpha(s.backgroundColor)>.5||s.backgroundImage!=='none';
 const solid=e=>{ const s=css(e);
   return painted(s)||/^(?:img|svg|canvas|video)$/.test(e.localName); };
 function bare(d){
   const e=d.e, box=onShow(e,1);
   if(!box||!legible(e,css(e))) return false;
   for(let up=e,i=0;up&&i<4;up=above(up),i++) for(const p of ['::before','::after']){
     const s=css(up,p);
     if(!/^(?:none|normal)$/.test(s.content)&&/absolute|fixed/.test(s.position)&&painted(s))
       return false; }
   let boxes=[box].map(b=>({left:b.left,top:b.top,width:b.right-b.left,height:b.bottom-b.top}));
   if(d.n){ const range=e.ownerDocument.createRange(); range.selectNodeContents(d.n);
     boxes=[...range.getClientRects()].filter(r=>r.width>0&&r.height>0); }
   let tried=0;
   for(const i of new Set([0,boxes.length>>1,boxes.length-1])){
     const r=boxes[i]; if(!r) continue;
     let x=r.left+r.width/2, y=r.top+r.height/2, doc=e.ownerDocument;
     const win=D(doc,'defaultView');
     if(x<0||y<0||x>=win.innerWidth||y>=win.innerHeight) continue;
     tried++;
     const root=own(Node.prototype,'getRootNode',e).call(e);
     if((root.elementFromPoint?root:doc).elementFromPoint(x,y)!==e) return false;
     for(const g of ghosts){ if(g.ownerDocument!==doc||g.contains(e)) continue;
       const b=g.getBoundingClientRect();
       if(x>=b.left&&x<b.right&&y>=b.top&&y<b.bottom) return false; }
     for(let f=D(doc,'defaultView').frameElement;f;f=D(f.ownerDocument,'defaultView').frameElement){
       const b=f.getBoundingClientRect(); x+=b.left+f.clientLeft; y+=b.top+f.clientTop;
       if(Document.prototype.elementFromPoint.call(f.ownerDocument,x,y)!==f) return false; }
   }
   return tried>0;
 }
 // Marked as needed only by its style: a star drawn beside the label, or the site's own class.
 const needed=/(?:^|[\s_-])(?:required|mandatory)(?:$|[\s_-])/i, not=/(?:not|un|non)[_-]?required/i;
 const starred=e=>{
   const near=[e,...(e.labels||[])];
   for(let up=e.parentElement;up&&up!==form&&
       all(up,'input:not([type=hidden]),select,textarea').length===1;up=up.parentElement)
     near.push(up);
   return near.some(x=>{ const c=attr(x,'class')||''; return needed.test(c)&&!not.test(c); }) ||
     near.some(x=>x!==e&&[x,...x.children].some(y=>['::before','::after'].some(p=>
       /\*|required/i.test(view.getComputedStyle(y,p).content))));
 };
 // The words round a box that has no name of its own: its row or line, with no other box in it.
 function beside(e){
   for(let up=e.parentElement,i=0;up&&up!==form&&i<4;up=up.parentElement,i++){
     if(all(up,'input:not([type=hidden]),select,textarea,button').length>1) break;
     const text=said(up); if(text) return text.slice(0,300);
   }
   return '';
 }
 // The same name given twice, to those who see it and to those who hear it, is one name.
 const bare1=t=>t.toLowerCase().replace(/[^\p{L}\p{N}]+/gu,' ').trim().replace(/ required$/,'');
 const once=names=>names.filter((n,i)=>names.findIndex(m=>bare1(m)===bare1(n))===i);
 const heads='h1,h2,h3,h4,h5,h6,[role=heading]';
 const before=all(page,heads+',form').filter(e=>e!==form&&
    form.compareDocumentPosition(e)&Node.DOCUMENT_POSITION_PRECEDING&&!e.contains(form));
 for(const e of before.reverse()){
   if(e.localName==='form') break;
   const text=said(e); if(text) result.headings.push(text);
   if(result.headings.length>=4) break;
 }
 result.legends=all(form,heads+',legend').map(e=>said(e)).filter(Boolean);
 const elements=[...F(form,'elements')];
 const lists=elements.filter(e=>e.localName==='select').flatMap(e=>[...e.options].map(o=>o.label));
 walk(D(document,'body'),false);
 result.page=lines(drawn).map(([t])=>t).join('\n');
 result.words=[...lines(drawn.filter(d=>d.zone===1)).map(([t])=>t),...lists].join('\n');
 { // The form, and what stands round it: from the heading over it to the next heading.
   const first=drawn.findIndex(d=>d.zone===1), after=drawn.findIndex(d=>d.zone===2);
   let from=first<0?drawn.length:first, to=after<0?drawn.length:after;
   while(from>0&&!drawn[from-1].heading) from--;
   if(from>0){ const its=drawn[from-1].block;
     while(from>0&&drawn[from-1].block===its) from--; }
   while(to<drawn.length&&!drawn[to].heading) to++;
   const near=drawn.slice(from,to);
   result.near=lines(near);
   if(full){
     ghosts=[]; const look=doc=>{ for(const e of all(doc,'*'))
         if(css(e).pointerEvents==='none'&&solid(e)&&inSight(e)) ghosts.push(e);
       framed(doc).forEach(f=>look(f.contentDocument)); };
     look(document); ghosts=ghosts.slice(0,300);
     result.clear=near.slice(0,500).filter(bare).map(d=>d.text.trim());
   }
 }

 result.url=D(page,'URL');
 result.action=F(form,'action');
 result.method=F(form,'method');
 let go=null;
 for(const [i,e] of elements.entries()){
   const key=JSON.stringify([...path,i]);
   const type=e.localName==='select'?'select':e.type;
   if(type==='hidden'){ result.hidden.push(String(e.name||e.id||'')); continue; }
   if(e.localName==='fieldset'||e.localName==='output'||type==='reset') continue;
   const tick=type==='checkbox'||type==='radio';
   // A file box is often hidden behind words to press, which are then what asks for the file.
   const visible=frames&&(shown(e)||(type==='file'&&[...(e.labels||[])].some(l=>onShow(l,4))));
   const aria=[...(attr(e,'aria-labelledby')||'').split(/\s+/).filter(Boolean)
        .map(id=>Document.prototype.getElementById.call(page,id)?.innerText),
        attr(e,'aria-label')].filter(Boolean);
   const labels=[...(e.labels||[])].filter(l=>!tick||onShow(l,4)).map(l=>said(l)).filter(Boolean);
   const names=[...labels,...aria];
   const label=once(tick?labels:names).join(' ').trim() || (tick?'':(attr(e,'placeholder')||''));
   const near=tick||names.length?'':beside(e);
   const hint=[...(tick?aria:[]),attr(e,'placeholder'),attr(e,'title'),near]
      .filter(Boolean).join(' ');
   if(words.test([label,hint].join(' ')) || marks.test(e.name) || marks.test(e.id) ||
      e.closest('.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey]')){
      result.robot_check=true; continue;
   }
   if(type==='submit'||type==='image'||type==='button'){
      const text=(e.localName==='button'?said(e,'script,style'):e.value)||aria.join(' ');
      if(type==='button'){ // it sends nothing by itself, so it only matters if it says it does
         if(visible) result.others.push(text);
      } else if(type==='submit' && visible && !e.formNoValidate &&
         !attr(e,'formtarget') && !F(form,'target')){
         result.buttons[key]=text;
         if(e.matches(':disabled')) result.off.push(key); // until the form is filled in
         go=e;
         if(e.hasAttribute('formaction')) result.action=e.formAction;
         if(e.hasAttribute('formmethod')) result.method=e.formMethod;
      } else result.buttons[key]='';
      continue;
   }
   const off=e.matches(':disabled');
   // Without its own check the browser would send a box as it is, so Stealth looks instead.
   if(visible&&F(form,'noValidate')&&e.willValidate&&!e.validity.valid) result.invalid.push(key);
   result.fields.push({key,label,name:e.name||e.id||'',type:type||'unknown',hint,
      required:!!e.required||attr(e,'aria-required')==='true'||starred(e)||
         [...names,near].some(n=>/\*|\brequired\b/i.test(n)),
      options:[...(e.options||[])].filter(o=>!o.disabled).map(o=>[o.value,o.label]),
      visible:visible&&!off&&!e.readOnly,autocomplete:attr(e,'autocomplete')||'',
      max_length:e.maxLength??-1,checked:!!e.checked,
      value:off||(tick&&!e.checked)?'':String(e.value??'')});
 }
 // What it would send as it stands, counted here and then as the browser itself would, which
 // lets the page's scripts add to it. The two should be the same.
 const count=[], entry=(n,v)=>count.push([n,String(v)]);
 for(const e of elements){
   const name=e.name, type=e.type;
   if(!name||e.matches(':disabled')||e.closest('datalist')) continue;
   if(['fieldset','output','object'].includes(e.localName)||
      ['submit','image','button','reset'].includes(type)){
      if(e===go) entry(name,e.value); continue; }
   if(type==='file'){ entry(name,''); continue; } // with no file in it, sent empty
   if((type==='checkbox'||type==='radio')&&!e.checked) continue;
   if(e.localName==='select'){
      for(const o of e.options) if(o.selected&&!o.disabled) entry(name,o.value);
   } else entry(name,name==='_charset_'&&type==='hidden'?'UTF-8':e.value);
   if(attr(e,'dirname')) entry(attr(e,'dirname'),'ltr');
 }
 let real=count;
 try{ real=[...new view.FormData(form,go)].map(([n,v])=>
   [n,typeof v==='string'?v:v.size||v.name?'[file]':'']); }
 catch{ result.adds=true; }
 const tidy=list=>JSON.stringify(list.map(p=>p.map(t=>t.replace(/\r\n?/g,'\n'))).sort());
 result.adds||=tidy(real)!==tidy(count);
 result.sends=real;
 for(const [w,x,y] of stood) w.scrollTo({left:x,top:y,behavior:'instant'});
 if(JSON.stringify(result).length>2*__FORM__)
   return {...result,action:'-',method:'-',huge:true,fields:[],buttons:{},hidden:[],sends:[],
     words:'',headings:[],legends:[],near:[],page:'',clear:[]};
 return result;
}""".replace("__VALUE__", str(VALUE)).replace("__FORM__", str(FORM))
)

# What the page says, and whether it has settled. Looks at the form's own frame if it is still
# there, and at the page around it.
STATE = (
    r"""([path,names]) => {"""
    + _SAFE
    + r"""
 const docs=[document]; const inner=path.length?within(path):null;
 if(inner&&inner!==document) docs.unshift(inner);
 return {url:D(docs[0],'URL'), top:location.href,
    text:docs.map(d=>(D(d,'body')?.innerText||'').slice(0,1e6)).join('\n'),
    ready:docs.every(d=>D(d,'readyState')==='complete'&&!!D(d,'body')),
    parsed:docs.every(d=>D(d,'readyState')!=='loading'&&!!D(d,'body')),
    form:docs.some(d=>all(d,'form').some(f=>{ // the same form again, not a search box
      const has=[...F(f,'elements')].map(e=>e.name);
      return names.every(n=>has.includes(n)); })), robot:checked(document)};
}"""
)

# Set inside the page just before any detail is typed, run in every frame there is but a robot
# check's own. The browser enforces it, not the page, and a page can't take it back: the form may
# only be sent to these sites, redirects included, and no worker or socket may be started.
LOCK = (
    r"""sites => {"""
    + _SAFE
    + r"""
 const meta=document.createElement('meta');
 meta.httpEquiv='Content-Security-Policy';
 meta.content=`form-action ${sites.join(' ')}; connect-src ${sites.join(' ')}; `+
    `worker-src 'none'`;
 (D(document,'head')||D(document,'documentElement')).appendChild(meta);
}"""
)

# Make every frame of the company's own as tall as what is in it, so that a person looking at
# the window or its picture sees the whole form and not a strip of it.
GROW = (
    r"""() => {"""
    + _SAFE
    + r"""
 const grow=doc=>framed(doc).forEach(f=>{
   grow(f.contentDocument);
   const root=D(f.contentDocument,'documentElement');
   if(!root||!f.checkVisibility()) return;
   const box=f.getBoundingClientRect();
   if(box.width<8||box.height<8) return; // hidden on purpose: leave it so
   const need=Math.min(root.scrollHeight+4,20000);
   if(need>f.clientHeight){ f.style.setProperty('height',need+'px','important');
     f.style.setProperty('max-height','none','important'); }
 });
 grow(document);
}"""
)

# Whether the page has finished loading, how many boxes its forms have, and a mark that changes
# while they are still being built.
READY = (
    r"""() => {"""
    + _SAFE
    + r"""
 const forms=[]; let done=true;
 const look=doc=>{ done&&=D(doc,'readyState')==='complete';
   all(doc,'form').forEach(f=>forms.push([...F(f,'elements')].length));
   framed(doc).forEach(f=>look(f.contentDocument)); };
 look(document);
 return [done, forms.reduce((a,b)=>a+b,0), forms.join()];
}"""
)

# The words of a frame that can't be read from the page round it, read from inside it.
APART = (
    r"""() => {"""
    + _SAFE
    + r"""
 let reached=false; try{ reached=!!window.frameElement; }catch{}
 return reached?'':(D(document,'body')?.innerText||'').slice(0,1e5);
}"""
)

# The window's width and height, and how tall everything in it is.
SIZE = """() => [innerWidth,innerHeight,Math.max(document.documentElement.scrollHeight,
  document.body?.scrollHeight||0)]"""

# Which robot checks are on the page, by their own names.
ROBOTS = (
    r"""() => {"""
    + _SAFE
    + r"""
 const seen=[];
 const look=doc=>{ all(doc,'[class],[id],script[src],iframe[src]').forEach(e=>
      seen.push([attr(e,'id'),attr(e,'class'),attr(e,'src')].join(' ')));
   framed(doc).forEach(f=>look(f.contentDocument)); };
 look(document);
 const text=seen.join('\n');
 return {google:/recaptcha/i.test(text), hcaptcha:/h-?captcha/i.test(text),
         cloudflare:/turnstile|challenges\.cloudflare/i.test(text)};
}"""
)

# In the page's own world, because the browser driver can only type into things found there. A
# page could answer with another box, so what was typed where is checked afterwards with READ.
ELEMENT = (
    r"""key => {"""
    + _SAFE
    + r"""
 const path=JSON.parse(key), index=path.pop();
 return F(theirs(within(path))[0],'elements')[index];
}"""
)
