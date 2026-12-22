"""A single-use browser session. All Playwright objects stay on the search worker."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any, TypeVar
from urllib.parse import urljoin

from stealth.core.errors import StealthError
from stealth.forms.plan import Field, Plan, Seen, allowed
from stealth.scan.assisted import WAIT, SearchWindow

T = TypeVar("T")
CHANGED = "The form has changed or the window has closed. Please check it yourself."

READ = r"""() => {
 const forms=[];
 let robot=false;
 const marker=new RegExp(
   "captcha|turnstile|challenge|robot|press (?:and|&) hold|image puzzle|"+
   "select all (?:the )?(?:images|squares)|verify (?:you are|you're) (?:a )?human","i");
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
               robot_check:robot,other_forms:forms.length>1};
 if(forms.length!==1) return result;
 const {form,path}=forms[0];
 result.url=form.ownerDocument.URL;
 result.action=form.action;
 result.method=form.method;
 for(const [i,e] of [...form.elements].entries()){
   const key=JSON.stringify([...path,i]);
   const type=e.localName==='select'?'select':e.type;
   if(type==='hidden'||e.localName==='fieldset'||type==='reset') continue;
   const visible=!!e.getClientRects().length &&
      e.checkVisibility({visibilityProperty:true,opacityProperty:true});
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
}"""

ELEMENT = """key=>{
 const path=JSON.parse(key), index=path.pop();
 let doc=document;
 for(const i of path) doc=doc.querySelectorAll('iframe')[i].contentDocument;
 return doc.forms[0].elements[index];
}"""


class FormWindow(SearchWindow):
    def __init__(self, *, headless: bool = False, demo_origin: str | None = None) -> None:
        super().__init__(headless=headless)
        self.demo_origin = demo_origin
        self.domains: set[str] = set()
        self._left = False
        self._page: Any = None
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
            if not self.accepts(req.url) and (
                self.demo_origin
                or (req.is_navigation_request() and req.frame == self._page.main_frame)
                or (req.method != "GET" and req.frame == self._page.main_frame)
            ):
                self._left = True
                r.abort()
            else:
                r.continue_()

        def watch(frame: Any) -> None:
            if frame == self._page.main_frame and not self.accepts(frame.url):
                self._left = True

        self._context.route("**/*", route)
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

    def _read(self) -> Seen:
        raw = self._page.evaluate(READ)
        self._guard()
        return Seen(**{**raw, "fields": [Field(**f) for f in raw["fields"]]})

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
            return self._result()

        return self._call(work)
