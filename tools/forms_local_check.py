"""How many of the saved forms can Stealth's own form reader complete, and what stops it?

    python tools/forms_local_check.py survey-results/local-forms --src PATH/TO/src --label 052
    python tools/forms_local_check.py ... --on AVAILABLE,OTHER_SITES_ALLOWED --label 053-others

`--on` switches on what that code holds back (`forms.flow`), for this run only, and says so.

Offline. Each local copy (made by `tools/form_finder.py --copies`) is served from 127.0.0.1 and
opened with no window by the `FormWindow` of the code in `--src`, which reads it and asks its own
`plan()` what it would do for the tests' made-up person. It stops there: typing, clicking and
sending are switched off for the whole process, `flow` is never used, and a request to anywhere
but the local server is refused and counts against the copy.

The plan is then checked again here, more strictly than the reader does: every box the form marks
as needed has to be filled in, and the kind of request chosen where the form asks for one.

Writes `local-check-<label>.json` and `.md` beside the folder of copies. If `finder.jsonl` is
there too, each copy is served with the title and the nearest headings recorded on its real page
(a copy keeps headings only as plain text, and the reader goes by them), and the results also say
what is on the real page that the copy leaves out.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote, unquote, urlsplit

COMPLETE, ROBOT = "complete", "complete up to the robot check"
FIRST, CANNOT = "first step only", "cannot"
ELSEWHERE = "needs OTHER_SITES_ALLOWED"
SWITCHES = ("AVAILABLE", "OTHER_SITES_ALLOWED")
OUTCOMES = (COMPLETE, ROBOT, FIRST, CANNOT)
HANDS = """click dblclick tap fill clear type press press_sequentially check uncheck
set_checked select_option select_text set_input_files set_files dispatch_event down up
insert_text drag_to drag_and_drop drop"""
CLASSES = "Page Frame ElementHandle Locator Mouse Keyboard Touchscreen FileChooser"
# The reasons a better reader should not do away with: what they are, and how the reader says so.
STANDS = (
    ("a file, a photo or proof of identity", r"proof of identity"),
    ("a device or advertising ID", r"advertising ID|\bMAID\b|device identifier"),
    ("a signature or a payment", r"signature|payment"),
    ("an account or a password", r"password|an account"),
    ("agreeing to terms, marketing or more than the request", r"agrees to|declaration"),
    ("a detail this company isn't given", r"isn't given|\bUS state\b"),
    ("the page that lists the person, or a detail Stealth doesn't hold", r"doesn't hold: "),
    ("the company asks for it to be done by hand", r"done by hand"),
    ("not the company's removal form", r"contact or sign-up form"),
)
# What a box asks for that the reader could never answer, by its own words.
NOT_HELD = re.compile(
    r"\burl\b|page url|profile url|business (?:e-?mail|street)|company name|job title|"
    r"number of employees|social security|\bssn\b|e-?signature",
    re.I,
)
# What the finder saw on the real page that means the same.
FLAGS = {
    "identity document or number": STANDS[0][0],
    "asks for the listing's address": STANDS[6][0],
    "asks for business details": STANDS[6][0],
    "general contact form": STANDS[8][0],
}
# Read by eye in the copies, because it is behind a choice nobody has made or in a home-made list.
BY_EYE = {
    "privaterecords": "its removal choice opens boxes for a US state, ZIP code and date of birth",
    "outbrain": "a home-made list for the country, which this company isn't given",
    "pubmatic": "needs the country, which this company isn't given, and a code by email",
}
PLACE = re.compile(r"\b(?:address|state|city|town|zip|postal code|postcode|country)\b", re.I)
SITE = re.compile(r"approved (?:sites|ones)|in the records file")
AGREEING = re.compile(r"\bagree|\bconsent|\bi (?:confirm|certify|acknowledge)|\bterms\b", re.I)
SEARCH = re.compile(r"(?:s|q|query|search|keywords?)", re.I)
ERASE = re.compile(r"\b(?:delet|eras|remov|forgot|suppress|opt(?:ing)?[- ]?out|do not sell)", re.I)
NOT_ERASE = re.compile(r"\bopt[- ]?in\b|do not delete|\baccess\b|\bcopy of\b", re.I)

# The form as it is, asked separately from the reader so that the two can be compared.
AUDIT = r"""() => {
 const cut=(s,n)=>String(s||'').replace(/\s+/g,' ').trim().slice(0,n);
 const all=(root,css)=>[...Element.prototype.querySelectorAll.call(root,css)];
 const get=(form,name)=>Object.getOwnPropertyDescriptor(HTMLFormElement.prototype,name)
   .get.call(form);
 const seen=e=>!!e.getClientRects().length&&
   e.checkVisibility({visibilityProperty:true,opacityProperty:true});
 const byIds=(e,at)=>(e.getAttribute(at)||'').split(/\s+/).filter(Boolean)
   .map(i=>document.getElementById(i)?.innerText||'').join(' ');
 const label=e=>cut([...(e.labels||[])].map(l=>l.innerText).join(' ')||
   byIds(e,'aria-labelledby')||e.getAttribute('aria-label')||e.placeholder,160);
 const near=e=>{ for(let n=e.parentElement,i=0;n&&i<3;n=n.parentElement,i++){
     if(all(n,'input:not([type=hidden]),select,textarea').length>1) break;
     const t=cut(n.innerText,160); if(t) return t; }
   return cut(e.previousElementSibling?.innerText,160); };
 const tag=e=>cut(e.cloneNode(false).outerHTML,230);
 const box=(e,i)=>({key:JSON.stringify([i]),tag:e.localName,
   type:e.localName==='select'?'select':e.type,name:e.name||e.id||'',label:label(e),near:near(e),
   needed:!!e.required||e.getAttribute('aria-required')==='true'||
     /\*|\brequired\b/i.test(label(e)),
   visible:seen(e)||(['radio','checkbox'].includes(e.type)&&[...(e.labels||[])].some(seen)),
   off:e.matches(':disabled'),html:tag(e)});
 const isButton=e=>['submit','button','image','reset'].includes(e.type);
 const isBox=e=>e.matches('input,select,textarea')&&!isButton(e)&&e.type!=='hidden';
 const form=document.forms[0], inside=form?[...get(form,'elements')]:[];
 const button=e=>({text:cut(e.innerText||e.value||e.getAttribute('aria-label'),80),type:e.type||'',
   visible:seen(e),off:e.matches(':disabled'),skips:!!e.formNoValidate,
   target:e.getAttribute('formtarget')||'',html:tag(e)});
 const buttons=form?all(form,'button,input[type=submit],input[type=image],input[type=button]')
   :all(document.body,'button,input[type=submit],input[type=button]');
 return { forms:document.forms.length, tag:form?tag(form):'',
   method:form?form.getAttribute('method'):null, novalidate:!!form&&get(form,'noValidate'),
   target:form?get(form,'target'):'',
   boxes:inside.map((e,i)=>[e,i]).filter(([e])=>isBox(e)).map(([e,i])=>box(e,i)),
   loose:all(document.body,'input,select,textarea').filter(e=>!e.form&&isBox(e))
     .map((e,i)=>box(e,'loose '+i)),
   buttons:buttons.filter(b=>b.type!=='reset').map(button),
   custom:all(document.body,'[role=combobox],[role=listbox],[role=radio],[role=checkbox],'+
     '[role=option],[contenteditable=true]')
     .filter(e=>seen(e)&&!e.matches('input,select')).slice(0,40)
     .map(e=>({role:e.getAttribute('role')||'editable',label:cut(byIds(e,'aria-labelledby')||
       e.getAttribute('aria-label')||e.innerText,120),
       needed:/\*|\brequired\b/i.test(byIds(e,'aria-labelledby')+(e.getAttribute('aria-label')||''))
         ||e.getAttribute('aria-required')==='true',html:tag(e)})) };
}"""


class Forbidden(RuntimeError):
    pass


def _refuse(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise Forbidden("This check only reads. It never types, ticks, clicks or sends.")


def no_hands() -> None:
    from playwright import sync_api

    for name in CLASSES.split():
        for method in HANDS.split():
            if hasattr(getattr(sync_api, name), method):
                setattr(getattr(sync_api, name), method, _refuse)


class Server:
    """One page at one path, on this computer. Anything posted is kept, and shouldn't happen."""

    def __init__(self) -> None:
        self.path, self.page = "/", ""
        self.posts: list[str] = []
        me = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def _answer(self, code: int, text: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(text.encode())

            def do_GET(self) -> None:
                found = unquote(urlsplit(self.path).path) == unquote(me.path)
                self._answer(200 if found else 404, me.page if found else "")

            def do_POST(self) -> None:
                me.posts.append(self.path)
                self._answer(200, "Received")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


def use(src: Path, switched: tuple[str, ...] = ()) -> dict[str, str]:
    """Import Stealth from `src` and from nowhere else, and say exactly which code that is."""
    sys.path.insert(0, str(src))
    import stealth
    import stealth.core.jurisdictions
    import stealth.forms.plan
    import stealth.forms.window
    import stealth.profiles.models
    import stealth.registry.details
    import stealth.registry.loader

    for name, module in list(sys.modules.items()):
        if name == "stealth" or name.startswith("stealth."):
            where = getattr(module, "__file__", None)
            if where and not Path(where).resolve().is_relative_to(src):
                raise SystemExit(f"{name} came from {where}, not from {src}")
    digest = hashlib.sha256()
    for file in sorted((src / "stealth" / "forms").glob("*.py")):
        digest.update(file.read_bytes())
    git = ["git", "-C", str(src), "log", "-1", "--format=%h %cI"]
    said = subprocess.run(git, capture_output=True, text=True, check=False)  # noqa: S603
    from stealth.forms import flow

    for name in switched:
        if not isinstance(getattr(flow, name, None), bool):
            raise SystemExit(f"{name} isn't a switch in this code")
        setattr(flow, name, True)
    return {
        "switched on for this run": ", ".join(switched) or "nothing",
        "src": str(src),
        "stealth": str(stealth.__file__),
        "version": str(getattr(stealth, "__version__", "")),
        "last_commit_of_the_folder_it_is_in": said.stdout.strip(),
        "sha256_of_forms": digest.hexdigest()[:16],
    }


def window_for(origin: str) -> Any:
    """The app's own form window, without a window, hands or any way out but the local server."""
    from stealth.forms.window import FormWindow

    class LookOnly(FormWindow):
        fill = send = picture = _element = _refuse

        def __init__(self) -> None:
            self.outside: list[str] = []
            super().__init__(headless=True, demo_origin=origin)

        def _start(self) -> None:
            super()._start()
            self._context.on("request", self._note)

        def _note(self, request: Any) -> None:
            if not request.url.startswith((origin + "/", "data:", "blob:", "about:")):
                self.outside.append(request.url[:120])

        def audit(self) -> Any:
            return self._call(lambda: self._apart(AUDIT))

    return LookOnly()


class Checker:
    def __init__(self, folder: Path) -> None:
        from stealth.core.jurisdictions import for_country
        from stealth.profiles.models import Person
        from stealth.registry.loader import load_registry

        self.folder = folder
        self.uk = for_country("GB")
        self.brokers = load_registry()
        self.person = Person(  # made up: tests/conftest.py's person
            display_name="Test Person",
            names=["Test Person", "T. Person"],
            emails=["test.person@example.org", "old.address@example.org"],
            addresses=["1 Example Road, London, SW1A 1AA"],
            phones=["07700 900123"],
        )
        self.rows: dict[str, Any] = {}
        found = folder.parent / "finder.jsonl"
        if found.exists():
            for line in found.read_text("utf-8").splitlines():
                row = json.loads(line)
                self.rows[row["id"]] = row

    def details(self, company: str) -> Any:
        """What the app would let this company have (as `registry.loader.select` picks a tier)."""
        from stealth.registry.details import for_broker

        broker = self.brokers.get(company)
        core = broker and broker.tier == "core" and self.uk.law_tags & set(broker.laws)
        return for_broker(broker, "core" if core else "extended")

    def plan(self, seen: Any, details: Any, origin: str) -> Any:
        from stealth.forms.plan import plan

        return plan(seen, self.person, None, details, self.uk, set(), demo_origin=origin)

    def record(self, company: str) -> Any:
        """What the records file says about this form, if this code has a file and uses it."""
        from stealth.forms import flow

        broker = self.brokers.get(company)
        find = getattr(flow, "recorded", None)
        return find(broker) if find and broker else None

    def sends_to(self, company: str, note: dict[str, Any]) -> str:
        if row := self.rows.get(company):
            chosen = row["pages"][row["chosen"]["page"]]["forms"][row["chosen"]["form"]]
            return re.split(r"[?#]", chosen["action"])[0]
        return f"https://{note['action_host']}/"

    def opened(self, company: str, address: str, to: str) -> dict[str, bool]:
        """Whether the app would really open the form at its own address, by its switches: from
        the records file where it goes by that, or else from the broker list."""
        from stealth.forms import flow
        from stealth.forms.plan import allowed

        broker = self.brokers.get(company)
        settings = {"AVAILABLE": (True, False), "AVAILABLE and OTHER_SITES_ALLOWED": (True, True)}
        if not hasattr(flow, "OTHER_SITES_ALLOWED"):
            settings = {"AVAILABLE": (True, False)}
        out = {}
        before = {n: getattr(flow, n) for n in SWITCHES if hasattr(flow, n)}
        for name, values in settings.items():
            for switch, value in zip(SWITCHES, values, strict=True):
                if switch in before:
                    setattr(flow, switch, value)
            record = self.record(company)
            goes = record.url if record else (broker.form_url if broker else "") or ""
            # And be let to send it, by the same rule as the window.
            listed = record.pages if record else ()
            sends = allowed(to, broker.all_domains if broker else ()) or to in listed
            out[name] = same_page(goes, address) and sends
        for switch, value in before.items():
            setattr(flow, switch, value)
        return out

    def real_page(self, company: str, note: dict[str, Any], copy: str) -> dict[str, Any]:
        """What is true of the company's real page and can't be seen in the copy."""
        from stealth.forms.plan import allowed

        broker, row = self.brokers.get(company), self.rows.get(company)
        out: dict[str, Any] = {"title": "", "headings": [], "stops": []}
        domains = set(broker.all_domains) if broker else set()
        address = note["frame"] if note["frame"].startswith("http") else note["from"]
        record = self.record(company)
        out["address_from"] = "the records file" if record else ""
        if record and address.split("?")[0].rstrip("/") == record.url.rstrip("/"):
            chosen = row["pages"][row["chosen"]["page"]]["forms"][row["chosen"]["form"]]
            to = chosen["action"].split("#")[0].split("?")[0]
            if note["action_host"] and to not in record.pages and not allowed(to, domains):
                out["stops"].append("it sends to an address that isn't in the records file")
        elif not allowed(address, domains):
            out["stops"].append("the form's own address isn't on the company's approved sites")
        elif note["action_host"] and not allowed(f"https://{note['action_host']}/", domains):
            out["stops"].append("it sends to a site that isn't one of the company's approved ones")
        if urlsplit(note["frame"]).netloc not in ("", urlsplit(note["from"]).netloc):
            out["stops"].append("the form is in another site's frame")
        if row:
            page = row["pages"][row["chosen"]["page"]]
            tags = [f for f in page["forms"] if f["tag"]]
            chosen = page["forms"][row["chosen"]["form"]]
            others = sum(not only_searches(f) for f in tags if f is not chosen)
            if others > 0:
                out["stops"].append("there are other forms on the page")
                out["other_forms"] = others
            nearest = page["forms"][row["chosen"]["form"]]["heading"]
            if not note["frame"]:
                out["title"] = page["title"]
                out["headings"] = [page["h1"]] if page["h1"] != nearest else []
            out["headings"] = [h for h in [*out["headings"], nearest] if h.strip()]
            # A heading that isn't among the copy's words was out of sight on the real page, and
            # the reader would have gone on to the next one, which the copy no longer has as one.
            words = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(copy))).lower()
            real = [h for h in out["headings"] if re.sub(r"\s+", " ", h).lower()[:70] in words]
            if out["headings"] and not real and page["title"]:
                out["heading_guessed_from_title"] = True
                real = [page["title"]]
            out["headings"] = real
        listed = urlsplit(broker.form_url or "") if broker else urlsplit("")
        here = urlsplit(note["from"])
        same = [(p.netloc.removeprefix("www."), p.path.rstrip("/")) for p in (listed, here)]
        out["app_has_this_address"] = same[0] == same[1]
        if same[0] == same[1] and not out["address_from"]:
            out["address_from"] = "the broker list"
        return out

    def check(self, file: Path, server: Server) -> dict[str, Any]:
        from stealth.core.errors import StealthError

        company = file.stem
        note = json.loads(file.with_suffix(".json").read_text("utf-8"))
        text = file.read_text("utf-8")
        real = self.real_page(company, note, text)
        address = note["frame"] if note["frame"].startswith("http") else note["from"]
        server.path = urlsplit(address).path or "/"
        title = f"<title>{html.escape(real['title'])}</title>"
        server.page = re.sub(r"<title>.*?</title>", lambda _m: title, text, count=1, flags=re.S)
        heads = "".join(f"<h2>{html.escape(h)}</h2>" for h in real["headings"])
        server.page = server.page.replace("<body>", "<body>" + heads, 1)
        body = text.split("<body>", 1)[-1]
        row: dict[str, Any] = {
            "id": company,
            "shape": hashlib.sha256(body.encode()).hexdigest()[:12],
            "real_page": real,
            "flags": note["flags"],
            "stops": [],
        }
        details = self.details(company)
        row["allowed_details"] = sorted(details)
        window = window_for(server.origin)
        seen = found = None
        try:
            window.open(server.origin + quote(server.path, safe="/%:@!$&'()*+,;=~-._"))
            seen = window.read()
            found = window.audit()
        except StealthError as exc:
            row["stops"].append(stop(f"The page couldn't be read: {exc}"))
        finally:
            window.close()
        if window.outside:
            row["stops"].append(stop("The copy asked for something outside", window.outside[0]))
        if seen is not None and found is not None:
            try:
                self.verdict(row, seen, found, note, details, server.origin)
            except (TypeError, ValueError, AttributeError) as exc:
                hides = [n for n in ("action", "method") if not isinstance(getattr(seen, n), str)]
                why = f"a box named {hides[0]!r} hides the form's own" if hides else ""
                row["stops"] = [stop(f"The reader crashed: {type(exc).__name__}", "", "", why)]
        reader = seen is not None and seen.robot_check
        row["robot"] = {"reader": reader, "finder": note["robot"]}
        steps = "several steps" in note["flags"]
        row["later_steps_unseen"] = steps
        others = [s for s in row["stops"] if "only the first step" not in s["reason"]]
        row["stands"] = standing(row, others) if others else []
        if len(others) < len(row["stops"]) and not row["stands"]:
            row["outcome"] = FIRST
        elif row["stops"]:
            row["outcome"] = CANNOT
        elif steps:
            row["outcome"] = FIRST
        else:
            row["outcome"] = ROBOT if reader or note["robot"] else COMPLETE
        row["would_open"] = self.opened(company, note["from"], self.sends_to(company, note))
        # The copy is on this computer, so the reader can't see that the real form is on, or
        # goes to, a site this code doesn't let it use.
        if row["outcome"] != CANNOT and any(SITE.search(s) for s in real["stops"]):
            row["but_for_the_site"], row["outcome"] = row["outcome"], CANNOT
            row["stands"] = [ELSEWHERE]
        return row

    def verdict(
        self,
        row: dict[str, Any],
        seen: Any,
        found: dict[str, Any],
        note: dict[str, Any],
        details: Any,
        origin: str,
    ) -> None:
        from stealth.registry.details import FULL

        plan = self.plan(seen, details, origin)
        row["blockers"] = plan.blockers
        boxes = {f.key: f for f in seen.fields}
        row["would_fill"] = [
            {
                "box": boxes[key].label or boxes[key].name,
                "type": boxes[key].type,
                "with": next((t for v, t in boxes[key].options if v == value), value),
            }
            for key, value in plan.values.items()
        ]
        row["would_press"] = seen.buttons.get(plan.send, "") if plan.send else ""
        blockers = Counter(plan.blockers)
        # Which box is behind each reason: ask about the form with only that box in it.
        base = Counter(self.plan(replace(seen, fields=[]), details, origin).blockers)
        blamed = defaultdict(list)
        for f in seen.fields:
            alone = self.plan(replace(seen, fields=[f]), details, origin).blockers
            for reason in set(alone) - set(base):
                if reason in blockers:
                    blamed[reason].append(f)
        for reason in blockers:
            if fields := blamed[reason]:
                for f in fields:
                    full = self.plan(replace(seen, fields=[f]), FULL, origin)
                    piece, shape = box_shape(f, found)
                    row["stops"].append(stop(reason, piece, shape, why_box(f, reason, full)))
            else:
                row["stops"] += [
                    stop(reason, piece, shape, why)
                    for why, piece, shape in cause(reason, seen, found)
                ]
        if not plan.blockers:
            row["stops"] += self.missed(plan, seen, found, note)
        else:
            # What would be wrong even if the reader had nothing against the form: not counted as
            # a reason, but nobody should think the form is one fix away when it isn't.
            free = self.without_objections(seen, details, origin)
            known = {s["shape"] for s in row["stops"]}
            row["behind_that"] = [
                s for s in self.missed(free, seen, found, note) if s["shape"] not in known
            ]
            plan = free
        row["left_empty"] = [
            b["label"] or b["near"] or b["name"]
            for b in found["boxes"]
            if b["visible"] and b["key"] not in plan.values
        ]
        row["fields"] = [
            {k: v for k, v in asdict(f).items() if k in ("label", "name", "type", "required")}
            | {"visible": f.visible}
            for f in seen.fields
        ]

    def without_objections(self, seen: Any, details: Any, origin: str) -> Any:
        """What it would put in each box it knows, if nothing about the form had stopped it."""
        kinder = {"method": "post", "buttons": {"go": "Submit"}, "purpose": True, "hidden": ()}
        kinder |= {"action": f"{origin}/submit"}
        kinder |= {
            k: v for k, v in {"sends": (), "adds": False, "words": ""}.items() if hasattr(seen, k)
        }
        whole = self.plan(replace(seen, **kinder, fields=[]), details, origin)
        values: dict[str, Any] = {}
        for f in seen.fields:
            values |= self.plan(replace(seen, **kinder, fields=[f]), details, origin).values
        return replace(whole, values=values, send="go")

    def missed(self, plan: Any, seen: Any, found: dict[str, Any], note: dict[str, Any]) -> Any:
        """What the reader was content with, and shouldn't have been."""
        out = []
        if not plan.send:
            out.append(stop("MISSED: no single send button"))
        fields = {f.key: f for f in seen.fields}
        done_names = {fields[k].name for k in plan.values if fields[k].type == "radio"}
        read_robot = re.compile(r"captcha|security code|characters|robot", re.I)
        for b in found["boxes"]:
            if not (b["needed"] and b["visible"] and not b["off"]) or b["key"] in plan.values:
                continue
            if b["type"] == "radio" and b["name"] in done_names:
                continue
            if b["key"] not in fields and read_robot.search(b["label"] + b["name"] + b["near"]):
                continue  # the robot check's own box, which is the person's
            out.append(
                stop("MISSED: a box the form needs would be left empty", b["label"], b["html"])
            )
        for c in found["custom"]:
            if c["needed"]:
                out.append(
                    stop("MISSED: a home-made control the form needs", c["label"], c["html"])
                )
        chosen = [w["with"] for w in self_chosen(plan, fields)]
        asked = note["request_options"]
        if asked and not any(ERASE.search(c) and not NOT_ERASE.search(c) for c in chosen):
            out.append(stop("MISSED: the kind of request isn't chosen", " / ".join(asked)[:160]))
        return out


def self_chosen(plan: Any, fields: dict[str, Any]) -> list[dict[str, str]]:
    out = []
    for key, value in plan.values.items():
        f = fields[key]
        if f.type == "select":
            out.append({"with": next((t for v, t in f.options if v == value), "")})
        elif f.type in ("radio", "checkbox"):
            out.append({"with": f.label})
    return out


def same_page(one: str, other: str) -> bool:
    a, b = urlsplit(one), urlsplit(other)
    return (a.netloc.removeprefix("www."), a.path.rstrip("/")) == (
        b.netloc.removeprefix("www."),
        b.path.rstrip("/"),
    )


def only_searches(form: dict[str, Any]) -> bool:
    """A site's search box, by the same rule as the reader's own (`forms.page`)."""
    typed = [f for f in form["fields"] if f["tag"] != "select" and f["type"] != "hidden"]
    return (
        form["method"] == "get"
        and bool(typed)
        and all(
            f["type"] == "search" or (f["type"] == "text" and SEARCH.fullmatch(f["name"]))
            for f in typed
        )
    )


def standing(row: dict[str, Any], stops: list[dict[str, str]]) -> list[str]:
    """Which of the reasons should stand however good the reader is. Empty: a gap in the reader."""
    said = []
    for s in [*stops, *row.get("behind_that", [])]:
        words = f"{s['reason']} {s['cause']}"
        box = f"{s['piece']} {s['shape']}"
        if re.search(r"fill in the box|how to answer|MISSED: a (?:box|home)", s["reason"]):
            if "address" not in row["allowed_details"] and PLACE.search(s["piece"]):
                words += " isn't given"
            if NOT_HELD.search(box):
                words += " doesn't hold: "
            elif re.search(r"checkbox", box) and AGREEING.search(box):
                words += " declaration"
        said.append(words)
    found = [what for what, sign in STANDS if any(re.search(sign, w) for w in said)]
    found += [FLAGS[f] for f in row["flags"] if f in FLAGS and FLAGS[f] not in found]
    return found + ([BY_EYE[row["id"]]] if row["id"] in BY_EYE else [])


def stop(reason: str, piece: str = "", shape: str = "", why: str = "") -> dict[str, str]:
    """`why` is the cause to group by; `piece` and `shape` are the part of the form itself."""
    return {"reason": reason, "cause": why, "piece": piece[:200], "shape": shape}


def why_box(f: Any, reason: str, full: Any) -> str:
    """What about this box defeated the reader, in a few words."""
    if reason not in full.blockers:
        return "a detail this company isn't given"
    if not re.search(r"fill|answer|declaration|choices", reason):
        return ""
    words = re.sub(r"[^a-z0-9]+", " ", f.label.lower()).split()
    half = len(words) // 2
    if f.type in ("checkbox", "radio"):
        kind = "the kind of request" if ERASE.search(f.label) else "something else"
        return f"a {f.type} about {kind}"
    if not words:
        return "a box with no label the reader can find"
    if re.search(r"\bstates?\b|province", " ".join(words)):
        return "a US state"
    if len(words) > 1 and len(words) % 2 == 0 and words[:half] == words[half:]:
        return "the label is read twice (label and aria-label say the same)"
    if f.type == "select":
        return "a list it can't choose from"
    return "the label isn't one it knows"


def box_shape(f: Any, found: dict[str, Any]) -> tuple[str, str]:
    b = next((b for b in found["boxes"] if b["key"] == f.key), None)
    label = f.label or (f"(no label; near it: {b['near']})" if b else "(no label)")
    return f"{f.type} \u201c{label}\u201d", b["html"] if b else ""


def cause(reason: str, seen: Any, found: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Why the reader said this about the form as a whole: the cause, the words, the markup."""
    if not found["forms"]:
        loose = [b for b in found["loose"] if b["visible"]]
        said = " / ".join(b["label"] or b["near"] or b["name"] for b in loose)
        return [("the boxes aren't inside a <form>", said, loose[0]["html"] if loose else "")]
    if "send button" in reason:
        return no_button(seen, found)
    if "POST" in reason:
        given = found["method"]
        what = "no method written on the form (a script sends it)"
        why = what if given is None else f"method={given!r} written on the form"
        return [(why, "", found["tag"])]
    if "quietly" in reason:
        return [("a hidden or preset value", ", ".join(quiet(seen)), "")]
    if "adds something" in reason and (files := [b for b in found["boxes"] if b["type"] == "file"]):
        why = "it has a file box, sent empty by the browser and not counted by the reader"
        return [(why, ", ".join(b["name"] for b in files), files[0]["html"])]
    if "any boxes" in reason:
        shown = [b for b in found["boxes"] if b["visible"]]
        said = " / ".join(b["label"] or b["near"] for b in shown)
        return [("none of its boxes is one it knows", said, shown[0]["html"] if shown else "")]
    if "removal form" in reason:
        return [("", "headings: " + (str(getattr(seen, "heading", "")) or "(none)"), "")]
    if context := quoted(reason, seen):
        return [("words on the page", context, "")]
    return [("", "", "")]


def quiet(seen: Any) -> list[str]:
    """The names and values that sound like agreeing to something."""
    from stealth.forms import plan as module

    patterns = [getattr(module, n) for n in ("UNWANTED_HIDDEN", "AGREED") if hasattr(module, n)]
    said = [*seen.hidden, *(f"{n}={v}" for n, v in getattr(seen, "sends", ()))]
    return [t for t in said if any(p.search(module.normal(t) + " ") for p in patterns)]


def no_button(seen: Any, found: dict[str, Any]) -> list[tuple[str, str, str]]:
    out, tag = [], found["tag"]
    shown = [b for b in found["buttons"] if b["visible"]]
    real = [b for b in shown if b["type"] in ("submit", "image")]
    everything = " / ".join(b["text"] or "(no words)" for b in found["buttons"])
    if found["novalidate"]:
        out.append(("the form is marked novalidate", everything, tag))
    if found["target"]:
        out.append(("the form opens its answer elsewhere (target)", everything, tag))
    if not shown:
        out.append(("no button in sight inside the form", everything, tag))
    elif not real:
        out.append(("its button isn't type=submit", everything, shown[-1]["html"]))
    if len(found["buttons"]) > 1:
        out.append(("several buttons", everything, found["buttons"][0]["html"]))
    for b in real:
        said = re.sub(r"[^a-z0-9]+", " ", b["text"].lower()).strip()
        if b["off"]:
            why = "its button is switched off until the form is filled in"
            out.append((why, b["text"], b["html"]))
        if b["skips"]:
            out.append(("its button is marked formnovalidate", b["text"], b["html"]))
        if len(real) == 1 and said not in KNOWN_BUTTONS:
            out.append(("its button's words aren't on the list", b["text"], b["html"]))
    if not out and not seen.buttons:
        return [("the reader took the button for part of a robot check", everything, tag)]
    if not out and "" in seen.buttons.values():
        return [("the reader found the button hidden or covered", everything, tag)]
    return out or [("another reason", everything, tag)]


KNOWN_BUTTONS = {
    "submit",
    "submit request",
    "send",
    "send request",
    "submit my request",
    "submit erasure request",
}


def quoted(reason: str, seen: Any) -> str:
    """The words behind a reason that comes from the page's own words, in newer versions."""
    from stealth.forms import plan as module

    text = " ".join(str(getattr(seen, k, "")) for k in ("page", "words", "aside", "heading"))
    plain = getattr(module, "plain", str)
    text = re.sub(r"\s+", " ", plain(text))
    for pattern, said in [*getattr(module, "WORDS", ()), *getattr(module, "AGREES", ())]:
        if said == reason and (m := pattern.search(text)):
            return "\u2026" + text[max(0, m.start() - 40) : m.end() + 40] + "\u2026"
    return ""


# ---------------------------------------------------------------- the report


def tally(rows: Iterable[dict[str, Any]]) -> dict[str, dict[str, int]]:
    rows = list(rows)
    shapes = {r["shape"]: r for r in rows}
    return {
        o: {
            "companies": sum(r["outcome"] == o for r in rows),
            "distinct forms": sum(r["outcome"] == o for r in shapes.values()),
        }
        for o in OUTCOMES
    }


def grouped(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each reason, and for a reason about the form itself its cause, with who it stops."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        for s in r["stops"]:
            key = (s["reason"], s["cause"])
            g = groups.setdefault(key, {"ids": {}, "shapes": set(), "alone": set()})
            g["ids"].setdefault(r["id"], s)
            g["shapes"].add(r["shape"])
            if len({(x["reason"], x["cause"]) for x in r["stops"]}) == 1:
                g["alone"].add(r["shape"])
    out = []
    for (reason, why), g in groups.items():
        examples, used = [], set()
        shape_of = {r["id"]: r["shape"] for r in rows}
        for i, s in g["ids"].items():
            if shape_of[i] not in used and len(examples) < 3:
                used.add(shape_of[i])
                examples.append({"id": i, "piece": s["piece"], "shape": s["shape"]})
        out.append(
            {
                "reason": reason,
                "cause": why,
                "companies": len(g["ids"]),
                "distinct forms": len(g["shapes"]),
                "the only reason for (distinct forms)": len(g["alone"]),
                "examples": examples,
                "ids": sorted(g["ids"]),
            }
        )
    return sorted(out, key=lambda g: (-g["distinct forms"], -g["companies"], g["reason"]))


# Reasons to leave a form to the person that no better reader should do away with.
RIGHTLY = re.compile(
    r"proof of identity|advertising ID|signature|payment|password|isn't given|agrees to marketing"
)


def keys(row: dict[str, Any]) -> set[tuple[str, str]]:
    return {(s["reason"], s["cause"]) for s in [*row["stops"], *row.get("behind_that", [])]}


def within_reach(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The distinct forms with no rightful refusal, and the shortest way to each: which causes to
    put right next so that one more form can be completed, starting with the cheapest."""
    shapes = {r["shape"]: r for r in rows}
    left = {
        r["id"]: keys(r)
        for r in shapes.values()
        if not any(RIGHTLY.search(" ".join(k)) for k in keys(r))
    }
    out: dict[str, Any] = {"of": len(shapes), "forms": sorted(left), "steps": []}
    fixed: set[tuple[str, str]] = set()
    while left:
        need = min(left.values(), key=lambda k: (len(k - fixed), sorted(k - fixed)))
        new, fixed = need - fixed, fixed | need
        done = sorted(i for i, k in left.items() if k <= fixed)
        left = {i: k for i, k in left.items() if i not in done}
        out["steps"].append({"put right": [" - ".join(k) for k in sorted(new)], "then": done})
    return out


def cell(text: str) -> str:
    return re.sub(r"\s+", " ", text).replace("|", "\\|").replace("`", "'")


def report(out: Path, label: str, code: dict[str, str], rows: list[dict[str, Any]]) -> None:
    totals, reasons, reach = tally(rows), grouped(rows), within_reach(rows)
    same: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        same[r["shape"]].append(r["id"])
    shared = [ids for ids in same.values() if len(ids) > 1]
    stops = Counter(s for r in rows for s in r["real_page"]["stops"])
    clear = [r["id"] for r in rows if not r["real_page"]["stops"]]
    document = {
        "label": label,
        "code": code,
        "made": time.strftime("%Y-%m-%d %H:%M"),
        "totals": totals,
        "same_form": shared,
        "reasons": reasons,
        "within_reach": reach,
        "real_page_stops": dict(stops),
        "companies": rows,
    }
    text = json.dumps(document, ensure_ascii=False, indent=1) + "\n"
    (out / f"local-check-{label}.json").write_text(text, encoding="utf-8", newline="\n")
    md = [f"# What Stealth's form reader makes of the local copies: {label}", ""]
    md += [f"- {k}: {v}" for k, v in code.items()]
    md += ["", "| Outcome | Companies | Distinct forms |", "| --- | ---: | ---: |"]
    md += [f"| {o} | {t['companies']} | {t['distinct forms']} |" for o, t in totals.items()]
    md += [f"| all | {len(rows)} | {len(same)} |", ""]
    has = [r for r in rows if r.get("but_for_the_site", r["outcome"]) in (COMPLETE, ROBOT)]
    md += ["Of the forms the reader can fill in, the app would really open, at the address in the"]
    md += ["records file or the broker list, and be allowed to use:", ""]
    for setting in rows[0]["would_open"] if rows else ():
        ids = [r["id"] for r in has if r["would_open"][setting]]
        md.append(f"- with {setting} on: {len(ids)} ({', '.join(ids) or 'none'})")
    md.append("")
    md += ["The same form, counted once under distinct forms:", ""]
    md += [f"- {len(ids)}: {', '.join(ids)}" for ids in shared]
    md += ["", "## Why it stops", "", "A form can have several reasons, so these don't add up.", ""]
    md += ["| Reason | Cause | Companies | Distinct forms | Only reason for | Examples |"]
    md += ["| --- | --- | ---: | ---: | ---: | --- |"]
    for g in reasons:
        shown = "<br>".join(
            f"{e['id']}: {cell(e['piece'])} `{cell(e['shape'])[:230]}`" for e in g["examples"]
        )
        only = g["the only reason for (distinct forms)"]
        md.append(
            f"| {cell(g['reason'])} | {cell(g['cause'])} | {g['companies']} "
            f"| {g['distinct forms']} | {only} | {shown} |"
        )
    md += ["", "## Which reasons stand", ""]
    md += ["Forms it can't do, by whether a reason should stand however good the reader is:", ""]
    no = [r for r in rows if r["outcome"] == CANNOT]
    for what, some in (
        (ELSEWHERE, [r for r in no if r["stands"] == [ELSEWHERE]]),
        ("stands", [r for r in no if r["stands"] and r["stands"] != [ELSEWHERE]]),
        ("reader gap left", [r for r in no if not r["stands"]]),
    ):
        md.append(f"- {what}: {len(some)} companies, {len({r['shape'] for r in some})} forms")
        md += [f"  - {r['id']}: {'; '.join(r['stands']) or '(see below)'}" for r in some]
    md += ["", "## The shortest way to more forms", ""]
    md += [
        f"{len(reach['forms'])} of {reach['of']} distinct forms have no reason that should stand"
    ]
    md += ["(an upload, a device ID, a signature, a detail the company isn't given). In order:", ""]
    for step in reach["steps"]:
        what = "; ".join(step["put right"]) or "nothing more"
        md.append(f"1. {what} -> {', '.join(step['then'])}")
    md += ["", "## What the copies leave out", ""]
    md += ["On the real page the app would also meet these, which aren't counted above:", ""]
    md += [f"- {what}: {n} companies" for what, n in stops.most_common()]
    md += [f"- none of these: {len(clear)} companies", "", "## Each company", ""]
    md += ["| Company | Outcome | Would fill in | Would press | Stops | Behind that |"]
    md += ["| --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        fills = "; ".join(f"{w['box']} = {w['with']}" for w in r.get("would_fill", []))
        why = "<br>".join(
            dict.fromkeys(f"{s['reason']} {s['cause']}: {s['piece']}" for s in r["stops"])
        )
        press = r.get("would_press", "")
        behind = [f"{s['reason']}: {s['piece']}" for s in r.get("behind_that", [])]
        if left := r.get("left_empty"):
            behind.append("In sight and left empty: " + "; ".join(x[:40] for x in left))
        md.append(
            f"| {r['id']} | {r['outcome']} | {cell(fills)} | {cell(press)} | {cell(why)} "
            f"| {cell('<br>'.join(behind))} |"
        )
    path = out / f"local-check-{label}.md"
    path.write_text("\n".join(md) + "\n", encoding="utf-8", newline="\n")


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("copies", type=Path)
    args.add_argument("--src", type=Path, required=True)
    args.add_argument("--label", required=True)
    args.add_argument("--on", default="", help="switches of `forms.flow`, with commas between")
    args.add_argument("--only", help="just these companies, with commas between; no report")
    a = args.parse_args()
    folder, src = a.copies.resolve(), a.src.resolve()
    out = folder.parent
    # Never the real data folder: a private empty one, and a temp folder that can be cleared.
    for name, place in {"STEALTH_HOME": "home", "TEMP": "temp", "TMP": "temp"}.items():
        (out / "tmp" / place).mkdir(parents=True, exist_ok=True)
        os.environ[name] = str(out / "tmp" / place)
    sys.dont_write_bytecode = True  # `src` may be somebody else's folder
    switched = tuple(n for n in a.on.split(",") if n)
    code = use(src, switched)
    print(json.dumps(code, indent=1), flush=True)
    no_hands()
    checker, server = Checker(folder), Server()
    files = sorted(folder.glob("*.html"))
    if a.only:
        files = [f for f in files if f.stem in a.only.split(",")]
    rows = []
    for file in files:
        row = checker.check(file, server)
        rows.append(row)
        print(row["id"], "|", row["outcome"], "|", len(row["stops"]), flush=True)
        if a.only:
            print(json.dumps(row, ensure_ascii=False, indent=1))
    if server.posts:
        raise SystemExit(f"something was sent to the local server: {server.posts}")
    use(src)  # and nothing was imported from anywhere else since
    if not a.only:
        report(out, a.label, code, rows)
    print(json.dumps(tally(rows), indent=1))


if __name__ == "__main__":
    main()
