"""A single-use browser session. All Playwright objects stay on the search worker."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar
from urllib.parse import urljoin, urlsplit

from stealth.core.errors import StealthError
from stealth.forms.plan import Field, Plan, Seen, allowed
from stealth.scan.assisted import WAIT, SearchWindow

T = TypeVar("T")
CHANGED = "The form has changed or the window has closed. Please check it yourself."

# Robot checks, by every sign Stealth knows: the providers' own names, scripts and frames, and
# the words people are shown. One list, used before filling, before sending and after sending.
ROBOT = (
    "captcha|turnstile|challenge|robot|press (?:and|&) hold|image puzzle|"
    "select all (?:the )?(?:images|squares)|verify (?:you are|you're) (?:a )?human|"
    "arkoselabs|funcaptcha|geetest|datadome|captcha-delivery|perimeterx|px-captcha|"
    "awswaf|aws-waf-token|unusual traffic|security check|just a moment|cf-chl"
)
# What a removal form says about itself, somewhere in its title, headings, address or text.
PURPOSE = (
    "eras|delet|remov|opt[- ]?out|right to be forgotten|data subject|subject access|"
    "privacy request|data request|your (?:privacy|data) rights|do not sell|suppress|"
    "exercise your rights|gdpr|ccpa"
)

READ = r"""() => {
 const forms=[];
 let robot=false;
 const marker=new RegExp(__ROBOT__,"i");
 const purpose=new RegExp(__PURPOSE__,"i");
 function visit(doc,path) {
   robot ||= marker.test(doc.body?.innerText || '') ||
      [...doc.querySelectorAll('[class],[id],[data-sitekey],script[src]')].some(e=>
        e.hasAttribute('data-sitekey') || marker.test([e.id,e.className,e.src].join(' ')));
   for(const [i,frame] of [...doc.querySelectorAll('iframe')].entries()){
     if(marker.test(frame.outerHTML.split('>')[0]) || !frame.contentDocument){
        robot=true;
     } else visit(frame.contentDocument,[...path,i]);
   }
   for(const form of doc.forms) forms.push({form,path});
 }
 visit(document,[]);
 const result={url:location.href,action:'',method:'',fields:[],buttons:{},
               robot_check:robot,other_forms:forms.length>1,purpose:false,hidden:[]};
 if(forms.length!==1) return result;
 const {form,path}=forms[0];
 const page=form.ownerDocument;
 result.purpose=purpose.test([page.title,page.URL.split('?')[0],form.innerText,
    ...[...page.querySelectorAll('h1,h2,h3,legend')].map(h=>h.innerText)].join(' '));
 // Seen by a person: a real size, on the page, and inside nothing that is squeezed to nothing.
 function shown(e){
   if(!e.getClientRects().length ||
      !e.checkVisibility({visibilityProperty:true,opacityProperty:true})) return false;
   const view=e.ownerDocument.defaultView, root=e.ownerDocument.documentElement;
   const box=e.getBoundingClientRect();
   const small=['checkbox','radio'].includes(e.type)?4:8;
   if(box.width<small||box.height<small) return false;
   if(box.right+view.scrollX<=0||box.bottom+view.scrollY<=0||
      box.left+view.scrollX>=Math.max(root.scrollWidth,view.innerWidth)||
      box.top+view.scrollY>=Math.max(root.scrollHeight,view.innerHeight)) return false;
   for(let up=e.parentElement;up;up=up.parentElement){
      const style=view.getComputedStyle(up);
      if(style.display==='contents') continue;
      const around=up.getBoundingClientRect();
      if((around.width<2||around.height<2)&&style.overflow!=='visible') return false;
      if(style.clipPath!=='none'&&/inset\(\s*(?:50|100)%|circle\(\s*0/.test(style.clipPath))
         return false;
   }
   return true;
 }
 result.url=form.ownerDocument.URL;
 result.action=form.action;
 result.method=form.method;
 for(const [i,e] of [...form.elements].entries()){
   const key=JSON.stringify([...path,i]);
   const type=e.localName==='select'?'select':e.type;
   if(type==='hidden'){ result.hidden.push(String(e.name||e.id||'')); continue; }
   if(e.localName==='fieldset'||type==='reset') continue;
   const visible=shown(e);
   const doc=e.ownerDocument;
   const label=[...[...(e.labels||[])].map(l=>{
      const copy=l.cloneNode(true);
      copy.querySelectorAll('select,textarea,input').forEach(control=>control.remove());
      return copy.textContent.trim();
   }),
      ...(e.getAttribute('aria-labelledby')||'').split(/\s+/).filter(Boolean)
        .map(id=>doc.getElementById(id)?.innerText),e.getAttribute('aria-label')]
        .filter(Boolean).join(' ').trim() || e.placeholder || '';
   if(marker.test([label,e.name,e.id].join(' ')) ||
      e.closest('.g-recaptcha,.h-captcha,.cf-turnstile,[data-sitekey]')){
      result.robot_check=true; continue;
   }
   if(type==='submit'||type==='image'||type==='button'){
      if(type==='submit' && visible && !e.matches(':disabled') && !e.formNoValidate &&
         !form.noValidate && !e.formTarget && !form.target){
         result.buttons[key]=e.innerText||e.value||label;
         if(e.hasAttribute('formaction')) result.action=e.formAction;
         if(e.hasAttribute('formmethod')) result.method=e.formMethod;
      } else result.buttons[key]='';
      continue;
   }
   result.fields.push({key,label,name:e.name||e.id||'',type:type||'unknown',
      required:!!e.required||e.getAttribute('aria-required')==='true',
      options:[...(e.options||[])].filter(o=>!o.disabled).map(o=>[o.value,o.label]),
      visible:visible&&!e.matches(':disabled')&&!e.readOnly,autocomplete:e.autocomplete||'',
      max_length:e.maxLength??-1,checked:!!e.checked});
 }
 return result;
}""".replace("__ROBOT__", json.dumps(ROBOT)).replace("__PURPOSE__", json.dumps(PURPOSE))

ROBOT_NOW = r"""() => {
 const marker=new RegExp(__ROBOT__,"i");
 const seen=doc=>marker.test(doc.body?.innerText||'') ||
   [...doc.querySelectorAll('[class],[id],[data-sitekey],script[src],iframe')].some(e=>
     e.hasAttribute('data-sitekey') || marker.test([e.id,e.className,e.src].join(' ')) ||
     (e.localName==='iframe' && e.contentDocument && seen(e.contentDocument)));
 return seen(document);
}""".replace("__ROBOT__", json.dumps(ROBOT))

# Set inside the page just before any detail is typed. The browser enforces it, not the page,
# and a page can't take it back: the form may only be sent to these sites, redirects included.
LOCK = """sites=>{
 const meta=document.createElement('meta');
 meta.httpEquiv='Content-Security-Policy';
 meta.content="form-action "+sites.join(' ');
 document.head.appendChild(meta);
}"""

# Where a robot check's own frame and scripts come from. Allowed only while one is on the page.
ROBOT_HOSTS = (
    "google.com",
    "gstatic.com",
    "recaptcha.net",
    "hcaptcha.com",
    "challenges.cloudflare.com",
)

ELEMENT = """key=>{
 const path=JSON.parse(key), index=path.pop();
 let doc=document;
 for(const i of path) doc=doc.querySelectorAll('iframe')[i].contentDocument;
 return doc.forms[0].elements[index];
}"""


class FormWindow(SearchWindow):
    """One company's form, in a browser profile made for it and deleted afterwards.

    The page is not trusted. It is read from a separate script world, so its own scripts can't
    change what Stealth sees. Nothing but the company's own site may be opened, posted to or,
    once a detail has been typed, contacted at all (a robot check's own provider excepted).
    Service workers, downloads, pop-ups, dialogs and file pickers are refused.
    """

    LAUNCH: dict[str, Any] = {"service_workers": "block", "accept_downloads": False}  # noqa: RUF012

    def __init__(self, *, headless: bool = False, demo_origin: str | None = None) -> None:
        super().__init__(headless=headless)
        self.demo_origin = demo_origin
        self.domains: set[str] = set()
        self.robot_after = False  # a robot check turned up after the send button was pressed
        self._left = False
        self._armed = False  # a detail has been typed: nothing off the company's site from here
        self._page: Any = None
        self._cdp: Any = None
        self._seen: Seen | None = None
        self._sent = False

    def accepts(self, url: str) -> bool:
        return allowed(url, self.domains, self.demo_origin)

    def _call(self, fn: Callable[[], T]) -> T:
        try:
            return self._worker.submit(fn).result(timeout=WAIT)
        except StealthError:
            raise
        except Exception:
            raise StealthError(CHANGED) from None

    def open(self, url: str) -> None:
        self._call(lambda: self._open(url))

    def _open(self, url: str) -> None:
        if self._page is not None or not self.accepts(url):
            raise StealthError("This is not an approved form address.")
        self._start()
        self._page = self._context.pages[0] if self._context.pages else self._context.new_page()

        def route(r: Any) -> None:
            req = r.request
            if self.accepts(req.url):
                r.continue_()
            elif self.demo_origin or req.is_navigation_request() or req.method != "GET":
                # Any frame, any page: nothing is opened or posted off the company's site.
                if self._robot_host(req.url) and req.frame != self._page.main_frame:
                    r.continue_()  # the robot check's own frame, talking to its own maker
                    return
                if req.frame == self._page.main_frame or req.method != "GET":
                    self._left = True
                r.abort()
            elif self._armed and not self._robot_host(req.url):
                r.abort()  # after typing, not even a picture is fetched from anywhere else
            else:
                r.continue_()

        def popup(page: Any) -> None:
            if page != self._page:
                self._left = True
                with contextlib.suppress(Exception):
                    page.close()

        def dialog(box: Any) -> None:
            with contextlib.suppress(Exception):
                box.dismiss()

        def watch(frame: Any) -> None:
            if frame == self._page.main_frame and not self.accepts(frame.url):
                self._left = True

        self._context.route("**/*", route)
        with contextlib.suppress(AttributeError):  # older Playwright has no WebSocket routing
            self._context.route_web_socket(
                "**/*", lambda ws: ws.connect_to_server() if self.accepts(ws.url) else ws.close()
            )
        self._context.on("page", popup)
        self._page.on("dialog", dialog)
        self._page.on("filechooser", lambda _chooser: None)  # taken, so no picker ever opens
        self._page.on("framenavigated", watch)
        self._page.on("response", self._redirect)
        self._page.goto(url, timeout=20000)
        self._guard()
        self._page.bring_to_front()
        if not self.headless:
            self._raise_window(self._page)

    def _redirect(self, response: Any) -> None:
        if (
            response.request.is_navigation_request()
            and response.frame == self._page.main_frame
            and 300 <= response.status < 400
            and "location" in response.headers
            and not self.accepts(urljoin(response.url, response.headers["location"]))
        ):
            self._left = True

    def _guard(self) -> None:
        if self._left or not self.accepts(self._page.url):
            raise StealthError("The window left the company's approved site.")

    def _robot_host(self, url: str) -> bool:
        host = (urlsplit(url).hostname or "").lower()
        return bool(
            self._seen
            and self._seen.robot_check
            and not self.demo_origin
            and urlsplit(url).scheme == "https"
            and any(host == h or host.endswith("." + h) for h in ROBOT_HOSTS)
        )

    def _apart(self, script: str, arg: Any = None) -> Any:
        """Run `script` in a script world of Stealth's own, which the page's scripts can't touch."""
        if self._cdp is None:
            self._cdp = self._context.new_cdp_session(self._page)
        frame = self._cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        world = self._cdp.send("Page.createIsolatedWorld", {"frameId": frame})
        answer = self._cdp.send(
            "Runtime.evaluate",
            {
                "expression": f"({script})({json.dumps(arg)})",
                "contextId": world["executionContextId"],
                "returnByValue": True,
            },
        )
        if "exceptionDetails" in answer:
            raise StealthError(CHANGED)
        return answer["result"].get("value")

    def _read(self) -> Seen:
        raw = self._apart(READ)
        self._guard()
        return Seen(
            **{
                **raw,
                "fields": [Field(**f) for f in raw["fields"]],
                "hidden": tuple(raw["hidden"]),
            }
        )

    def read(self) -> Seen:
        self._seen = self._call(self._read)
        return self._seen

    def _element(self, key: str) -> Any:
        return self._page.evaluate_handle(ELEMENT, key).as_element()

    def _same(self) -> None:
        if self._read() != self._seen:
            raise StealthError(CHANGED)

    def fill(self, plan: Plan) -> None:
        def work() -> None:
            if not self._seen or plan.blockers or not self.accepts(self._seen.action):
                raise StealthError(CHANGED)
            self._same()
            self._armed = True
            sites = (
                [self.demo_origin]
                if self.demo_origin
                else sorted(f"https://{d}" for d in self.domains)
                + sorted(f"https://*.{d}" for d in self.domains)
            )
            self._apart(LOCK, sites)
            for f in self._seen.fields:
                if f.key not in plan.values:
                    continue
                self._same()
                e = self._element(f.key)
                value = plan.values[f.key]
                if f.type in ("checkbox", "radio") and value is True:
                    e.check(timeout=3000)
                    self._seen = replace(
                        self._seen,
                        fields=[
                            replace(item, checked=True) if item == f else item
                            for item in self._seen.fields
                        ],
                    )
                elif f.type == "select":
                    e.select_option(value=value, timeout=3000)
                elif f.type in ("text", "textarea", "email", "tel"):
                    e.fill(value, timeout=3000)
                else:
                    raise StealthError(CHANGED)
            self._same()

        self._call(work)

    def picture(self) -> bytes:
        return self._call(lambda: bytes(self._page.screenshot(full_page=True, timeout=30000)))

    def _result(self) -> tuple[str, str]:
        # A same-origin frame can navigate independently after the click.
        path = (
            json.loads(next(iter(self._seen.buttons)))[:-1]
            if self._seen and self._seen.buttons
            else []
        )
        url, text = self._page.evaluate(
            """path=>{
            let doc=document;
            for(const i of path) {
                const frame=doc.querySelectorAll('iframe')[i];
                if(!frame) return [location.href,document.body.innerText];
                doc=frame.contentDocument;
            }
            return [doc.URL,doc.body.innerText];
        }""",
            path,
        )
        self._guard()
        if not self.accepts(url):
            raise StealthError(CHANGED)
        return url, text

    def result(self) -> tuple[str, str]:
        return self._call(self._result)

    def send(self, plan: Plan) -> tuple[str, str]:
        def work() -> tuple[str, str]:
            if (
                self._sent
                or plan.blockers
                or plan.robot_check
                or not plan.send
                or not self._seen
                or self._seen.robot_check
                or plan.send not in self._seen.buttons
            ):
                raise StealthError(CHANGED)
            self._same()
            for key, value in plan.values.items():
                e = self._element(key)
                if (e.is_checked() if value is True else e.input_value()) != value:
                    raise StealthError(CHANGED)
            before = self._result()
            if self._seen.url != self._page.url:
                before = (self._page.url, self._page.inner_text("body"))
            self._same()
            self._sent = True
            self._element(plan.send).click(timeout=5000)
            from playwright.sync_api import TimeoutError as BrowserTimeout

            with contextlib.suppress(BrowserTimeout):
                self._page.wait_for_function(
                    "old=>location.href!==old[0] || document.body.innerText!==old[1]",
                    arg=list(before),
                    timeout=5000,
                )
            after = self._result()
            self.robot_after = bool(self._apart(ROBOT_NOW))
            return after

        return self._call(work)
