"""What a company's reply means, read the way a careful person would.

Rules, not a model: every decision can be traced to a phrase, the same email always gives the same
answer, and nothing leaves the computer. It is deliberately cautious. A reply is only "confident"
when one meaning clearly wins; mixed messages ("we've deleted your marketing data but keep your
account under a legal obligation") come out unsure, and a person reads them.

Replies quote the letter they answer, and that letter is full of words like "erase", "identity" and
"one month". Quoted text is cut off before anything is scored, so a company quoting our request back
can't make it look as if they agreed to it.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from email.message import Message
from html.parser import HTMLParser

from stealth.custom.email_extract import registrable
from stealth.inbox import names, understood

REMOVED = "removed"
NO_DATA = "no_data"
ID_REQUESTED = "id_requested"
INFO_REQUESTED = "info_requested"
EXTENDED = "extended"
FORM_REQUIRED = "form_required"
VERIFY_LINK = "verify_link"  # "click the link to confirm your request"
REFUSED = "refused"
# "We only know people by their phone's advertising ID or a cookie": they can't find you by name
# and email, so for this request they hold nothing they can tie to you (Article 11).
CANT_IDENTIFY = "cant_identify"
SUPPRESSED = "suppressed"  # kept so as to be left alone: nobody has said that it's deleted
PROCESSOR = "processor"  # "we only process data for our clients: contact them"
RELATIONSHIP = "relationship"  # "what relationship do you have with us?"
ACKNOWLEDGED = "acknowledged"  # "we've got it, we'll reply": nothing to do
AUTO_REPLY = "auto_reply"  # out of office and the like: nothing to do
OPT_OUT_ONLY = "opt_out_only"
SENDER_ONLY = "sender_only"
UNKNOWN = "unknown"

LABELS = {
    OPT_OUT_ONLY: "They only pointed you at their opt-out page",
    SENDER_ONLY: "They only searched the address the letter came from",
    REMOVED: "They've deleted your data",
    NO_DATA: "They hold nothing about you",
    ID_REQUESTED: "They want proof of identity",
    INFO_REQUESTED: "They want more details",
    EXTENDED: "They're taking extra time",
    FORM_REQUIRED: "They want you to use their web form",
    VERIFY_LINK: "They want you to click a link to confirm",
    REFUSED: "They've refused",
    CANT_IDENTIFY: "They can only find people by a device ID",
    PROCESSOR: "They say another company controls your data",
    RELATIONSHIP: "They asked how you know them",
    ACKNOWLEDGED: "Just confirming they got it",
    AUTO_REPLY: "An automatic reply",
    UNKNOWN: "Not sure",
}
LABELS[SUPPRESSED] = "They mention suppressing your data, which isn't the same as deleting it"
MARKETING_STOPPED = "They've stopped marketing emails"  # all that some "removed" replies say

STRONG = 2.0
OUTSTANDING_FIRST = [
    ID_REQUESTED,
    INFO_REQUESTED,
    FORM_REQUIRED,
    VERIFY_LINK,
    REFUSED,
    RELATIONSHIP,
    PROCESSOR,
    CANT_IDENTIFY,
    EXTENDED,
    REMOVED,
    SENDER_ONLY,
    OPT_OUT_ONLY,
    NO_DATA,
]  # a score this high, unopposed, is a confident reading
NEGATION = re.compile(
    r"\b(not|unable|cannot|can't|won't|will not|haven't|have not|hasn't|has not|yet to|"
    r"no longer able|refuse|decline)\b"
)

_ = r"[\s\S]{0,40}?"  # a few words in between, lazily


@dataclass(frozen=True)
class Rule:
    kind: str
    pattern: re.Pattern[str]
    weight: float
    negatable: bool = True  # a "not" just before it cancels it


def _r(kind: str, pattern: str, weight: float = 2.0, *, negatable: bool = True) -> Rule:
    return Rule(kind, re.compile(pattern), weight, negatable)


DEVICE = re.compile(
    r"\b(cookie|device|browser|advertising|digital|online)[ -]+(ids?|identifiers?)\b"
)
CHOICES = re.compile(
    r"\bto (review|see|view) (the |your )?opt[- ]out choices\b[^.!?]{0,100}"
    r"\bplease visit\b[^!?]{0,80}\b(porta\s?l|page)\b"
)
# Begun, with a promise to finish: the best guess is "deleted", never a sure one (`NOT_FINISHED`).
STARTED = re.compile(
    r"\bwe (?:have )?already initiated the necessary procedures to remove your personal data "
    r"from [^.!?]{1,60}database\b"
)
COMMITTED = re.compile(
    r"\bthis process will be completed within the next few business days\.\s+"
    r"all relevant data (?:[^.!?]{0,60} )?will be permanently deleted from our systems\."
)
EXPECTED = re.compile(
    r"\byou (should|will) receive an? e-?mail\b[^.!?]{0,100}\.\s+"
    r"please click (on )?the links? in that e-?mail\b"
)
# A reading that settles a case ("deleted", "held nothing", "can't identify you") is recorded by
# itself when the reply is proven, so wording that puts it in doubt makes it unsure and a person
# checks. Each line is a way a reply used the words of an answer without giving one.
DOUBT = re.compile(
    r"\b("
    # still being looked at, or not known yet
    r"(reviewing|under review|awaiting|await|pending|in progress|being (processed|reviewed|"
    r"considered))\b|will (respond|reply|be in touch|update you|let you know)\b|"
    r"will confirm (once|when|after|whether|if)\b|not yet\b|depends? on\b|"
    r"(establish\w*|determin\w*|check\w*|investigat\w*|know|sure|clear|confirm\w*) whether\b|"
    # not done yet: "will have deleted", "will be deleted"
    r"will (have|be) (deleted|erased|removed|purged)\b|"
    # a different person, account or address; or perhaps held somewhere else
    r"(previous|another|other|different) (tenant|customer|person|user|individual|account)\b|"
    r"(another|other|different) (e-?mail )?address(es)?\b|may (hold|have|still)\b|"
    r"(but|however|although)\b[^.!?]{0,60}\bmay\b|"
    # a ticket or message was deleted, not the data
    r"(ticket|case|message|e-?mail|enquiry|inquiry|query|thread) (has|have|was|were) "
    r"(been )?(deleted|removed)\b|"
    r"(deleted|removed) (your|the|this) (ticket|case|message|e-?mail|enquiry|inquiry|query|"
    r"thread)\b|"
    # a refusal, or a denial of having answered
    r"(decline|refuse|reject)s?\b|never said\b"
    r")"
)
# Something is kept. "Will not be retained" and "no copies are kept" say the opposite.
KEPT = re.compile(
    r"\b(still (hold|holds|store|stores|have|has|keep|keeps|process|processes|retain|retains|"
    r"use|uses|need|needs|share|shares|sell|sells)|"
    r"continues? to (hold|store|have|keep|process|retain|use|share|sell)|"
    r"(records?|data|information|details|invoices|history|accounts?) (will )?(stays?|remains?)"
    r"(?! (deleted|removed|erased|suppressed|off|out)\b)|"
    r"(cop(y|ies)|backups?) (\w+ )?(remains?|stays?|exists?)|records? (still )?exists?|"
    r"(is|are|been|be) (retained|kept)|"
    r"(will|shall|must|to) (keep|retain)(?! you\b)|we (retain|keep)(?! you\b)|"
    r"remains? (active|open))\b"
)
NOT_KEPT = re.compile(r"\b(no|not|never|nothing|none|neither|nor)\b")
# "Deleted" and "completed" are also the words of a promise, a denial and half an answer. Only a
# finished action, on all of the data, settles a case, so each of these makes "deleted" unsure
# wherever it stands in the reply, and "held nothing" unsure in the sentence that says so.
_DONE = (
    r"(deleted|erased|removed|purged|suppressed|anonymi[sz]ed|completed|complete|processed|"
    r"actioned|fulfilled)"
)
_IS_DONE = rf"(has|have|had|is|are|was|were|been|be)(\s+\w+){{0,4}}?\s+{_DONE}\b"
_SAME_CLAUSE = r"(?:(?!\b(?:and|as|because|since|but|so)\b)[^.!?;:,])"
_CHANNEL = r"(marketing|newsletters?|mailing|advertising|sales|promotional|email|e-mail)"
# What is left on a "do not contact" list is there to keep the rest deleted.
_NOT_THE_LIST = r"(?![^.!?]{0,120}\b(suppress|do[- ]not[- ](contact|mail)|opt[- ]?out\s+list))"
_EXCEPT = r"(only|except\w*|excluding|apart from|aside from|other than|beyond|with the exception)"
NOT_FINISHED = re.compile(
    # "We will write when your data has been deleted", "it should have been deleted by March".
    rf"\b(when|whenever|once|until|till|before|after|as soon as|by the time|"
    r"whether(?!\s+or\s+not\b)|if|in case)\b"
    rf"{_SAME_CLAUSE}{{0,100}}?\b{_IS_DONE}|"
    r"\bassuming\b|"
    rf"\b(should|would|could|might|must|shall|ought to|needs? to|expected to|due to|"
    rf"scheduled to)\s+(\w+\s+)?(have\s+)?(be|been)\s+(\w+\s+)?{_DONE}\b|"
    rf"\bwill\s+(\w+\s+){{0,2}}?(have|be)\s+(\w+\s+){{0,2}}?{_DONE}\b|"
    r"\bwill\s+(\w+\s+)?be\s+(carried\s+out|done|finali[sz]ed|dealt\s+with)\b|"
    rf"\bto\s+have\s+(been\s+)?(\w+ly\s+)?{_DONE}\b|"
    # "We will confirm that it has been deleted", "please check that it has been deleted".
    r"(\b(will|shall)|'ll)\s+(\w+\s+){0,3}?"
    r"(confirm\w*|notif\w+|tell|told|inform\w*|send|sent|see|let)\b"
    rf"{_SAME_CLAUSE}{{0,80}}?\b{_DONE}\b|"
    r"\b(please|you\s+(can|may|could|should|must))\s+(\w+\s+)?"
    r"(check|confirm|verify|ensure|make\s+sure|see|ask)\b"
    rf"{_SAME_CLAUSE}{{0,80}}?\b{_DONE}\b|"
    rf"\b{_DONE}\s+will\s+be\b|\b(have|has)\s+(\w+\s+)?(started|begun)\b|"
    r"\b(our|the)\s+(aim|goal|target|intention|plan)\b|"
    r"\b(usually|normally|typically|generally|ordinarily|in\s+(most|many|some)\s+cases)\b"
    rf"[^.!?]{{0,80}}\b{_DONE}\b|"
    r"\b(was|were|been|is|are)\s+(\w+\s+)?(restored|reinstated)\b|"
    # Dealt with by one desk and handed to the next.
    r"\b(passed|forwarded|sent|referred|escalated|transferred|handed)\s+(\w+\s+){0,3}?to\s+"
    r"(our|the)\s+(\w+\s+){0,3}?(teams?|departments?|office|officer|desk|dpo)\b|"
    r"\bis\s+now\s+with\s+(our|the)\b|"
    # "No personal data has been deleted", "none of it was erased". ("No longer" is no denial.)
    rf"\b(no(?!\s+longer)|none|neither|nothing|never|nobody|not\s+(any|all|every\w*))\b"
    rf"{_SAME_CLAUSE}{{0,80}}?\b{_IS_DONE}|"
    rf"\b(not|never|n't|in\s+no\s+way)\s+(\w+\s+){{0,3}}?(been\s+)?{_DONE}\b|"
    rf"\bwithout\s+(any|your)\b{_SAME_CLAUSE}{{0,60}}?\b{_DONE}\b|"
    # "We cannot confirm that it has been deleted", "it is incorrect that we have deleted it".
    r"\b(not|cannot|n't|unable\s+to|never)\s+(\w+\s+){0,2}?"
    r"(confirm\w*|say|said|claim\w*|believe|think|sure|certain|aware|true|correct|the\s+case)\b"
    rf"[^.!?]{{0,100}}\b{_DONE}\b|"
    rf"\b(incorrect|untrue|false|wrong|mistaken|inaccurate)\b[^.!?]{{0,60}}\b{_DONE}\b|"
    r"\b(cannot|unable\s+to|(can|could|did|were|was|are)\s*(not|n't)(\s+able\s+to)?)\s+"
    r"(\w+\s+)?(delete|erase|remove|purge)\b"
    r"(?![^.!?]{0,80}\b(third[- ]part|other\s+(compan|organi|websites?|sites?)|elsewhere))|"
    # "Processed and declined", "processed: unsuccessful".
    r"\b(declined|refused|rejected|denied|unsuccessful|turned\s+down)\b|"
    r"\brequest\b[^.!?]{0,40}\b(cancell?ed|withdrawn)\b|"
    r"\b(partial|partially|partly|in\s+part)\b|"
    # "Completed for marketing records", "deleted from our newsletter list", "by our UK team only".
    rf"\b{_DONE}\s+(for|from|in|on|by|within)\s+(our\s+|the\s+|your\s+)?(\w+\s+)?"
    rf"{_CHANNEL}\b(?!\s+address)|"
    rf"\b{_DONE}\s+(all\s+)?(of\s+)?(your|the)\s+(personal\s+)?"
    r"(marketing|newsletter|mailing|advertising|promotional)\b|"
    rf"\b{_DONE}\b[^.!?]{{0,80}}\b{_EXCEPT}\b{_NOT_THE_LIST}|"
    r"\b(apart from|aside from|except(\s+for)?|excluding|other than|with the exception)\b"
    rf"{_NOT_THE_LIST}[^.!?]{{0,100}}\b{_DONE}\b|"
    r"\b(where|wherever|as\s+far\s+as|insofar\s+as)\s+(it\s+is\s+|it\s+was\s+)?"
    r"(possible|permitted|allowed|we\s+(can|could|are\s+able|were\s+able))\b|"
    r"\bto\s+the\s+extent\b|"
    r"\bnot\s+(\w+\s+)?(required|obliged|obligated)\s+to\s+(keep|retain|hold|store)\b|"
    r"\bone\s+of\s+(our|the)\s+(\w+\s+)?(systems|databases|platforms|brands|services|lists|"
    r"records|companies)\b|"
    rf"\b{_DONE}\s+your\s+((phone|mobile|telephone)\s+number\b(?!\s+and\b)|"
    r"(old|second|duplicate)\b)|"
    r"\b(some|part|parts|most|much|half) of (your|the) (personal\s+)?"
    r"(data|information|details|records?)\b|"
    r"\b(is|are|remains?|stays?)\s+(unaffected|unchanged|not affected)\b|"
    r"\b(first|initial|next|one)\s+(stage|phase|step|part|batch|team)\b|"
    rf"\b{_DONE}\s+(for|in)\s+(the\s+)?(uk|eu|eea|us|usa|united kingdom|united states)\b"
)
# "Your request has been completed" is the answer only if the reply says what was asked for: the
# data deleted, not just any request dealt with.
DELETION_NAMED = re.compile(r"\b(delet|eras|remov|purg|anonymi|suppress|forg[eo]t)\w*")
REQUEST_DONE = re.compile(
    r"\brequest\b[\s\S]{0,30}\b(has been|is now|was)\s+"
    r"(completed|complete|processed|actioned|fulfilled)"
)
# "We have nothing in our CRM. Please send your membership number so that we can check the other
# system": they haven't finished looking.
STILL_LOOKING = re.compile(
    r"\b(please|kindly|(can|could|would) you)\s+(\w+\s+)?"
    r"(send|provide|give|supply|share|confirm|reply|respond|tell us)\b[^.!?]{0,120}?"
    r"\b(so (that )?we (can|could|may)|(to|will) (allow|enable|help|let) us|"
    r"(membership|customer|account|order|reference|policy|phone) (number|id)|"
    r"(user ?name|identifier)s?)\b|"
    r"\b(do|did|have|might|could) you\b[^.!?]{0,60}\b(another|other|different|else)\b"
    r"[^.!?]{0,60}\?"
)
# Not a statement that nothing is held: asked, wondered about, only of one use or one place, or
# of something else that wasn't found ("we did not find your request").
ASKED = re.compile(r"\?\W*$|\bwhether\b(?! or not\b)")
# "Any data held" is "none" only after a "not" that is about finding or holding it.
NONE_HELD = re.compile(
    r"\b(no|nothing|none|neither|nor)\b|"
    r"(\b(not|cannot|never|unable\s+to|without)|n't)\s+(\w+\s+){0,5}?"
    r"(find\w*|found|locat\w+|hold\w*|held|hav(e|ing)|had|stor\w+|keep|kept|identif\w+|see|"
    r"seen|aware|trace\w*|retriev\w+|return\w*|reveal\w*|show\w*|match\w*|detect\w*|"
    r"discover\w*|uncover\w*|process\w*|retain\w*|in|on|within|present|listed)\b"
)
HELD_IN_PART = re.compile(
    rf"\b{_EXCEPT}\b{_NOT_THE_LIST}|\b(longer\s+than|outside|unless)\b|"
    r"\b(may|might)\s+(well\s+)?not\b|\bpossible\s+that\b|\b(possibly|perhaps|probably)\b|"
    r"\b(data|information|records?|details|profiles?)\b[^.!?]{0,40}\b"
    r"(for\s+(\w+\s+){0,2}?(purposes?|marketing|advertising|profiling|longer|more\s+than)|"
    rf"(in|on|within)\s+(our|the|this)\s+(\w+\s+)?{_CHANNEL})\b|"
    r"\b(find|found|locat\w+|identif\w+)\s+(any\s+|your\s+|the\s+|an?\s+)?(\w+\s+)?"
    r"(requests?|messages?|attachments?|enquir\w+|reasons?|grounds?|basis|tickets?|letters?)\b|"
    r"\b(information|details|data|records?)\s+(about|on|of|regarding|relating\s+to|for)\s+"
    r"(your\s+(\w+\s+)?request|how|when|why|the\s+(deletion|request|status|process|progress))\b|"
    r"\binformation\s+to\s+(share|give|provide|add)\b|\bon\s+your\s+behalf\b|\byet\b|"
    r"\b(in|within)\s+(this\s+(mailbox|inbox)|(your|the)\s+"
    r"(e-?mail(?!\s+(address|list|system))|message|attachment))\b|"
    r"\b(but|however|although|though)\b[^.!?]{0,60}\b(does|do\s+(hold|have)|holds?|keeps?)\b"
    rf"{_NOT_THE_LIST}|\bidentify\s+you\W*$"
)
# Our own request, said back to us: "you asked us to delete...".
ECHO = re.compile(
    r"(?<!\bas )\byou(?: have| had|'ve)? (asked|requested|want(ed)?) (us|that|for|to)\b"
)
# A confident "refused" has Autopilot send a formal complaint, and a confident "wants ID" has
# it push back. These make either reading unsure: the reply says the opposite, or only what
# would happen.
# "n't" has no word boundary before it ("haven't", "aren't", "don't"), so it stands apart.
_NOT = r"(?:\b(?:not|never)|n't)"
NOT_REFUSED = re.compile(
    rf"({_NOT}\s+(yet\s+)?(been\s+)?(refus|declin|reject)\w*|\bnot\s+manifestly|"
    r"\bif we (are |were )?(unable|not able|refuse|decline|reject|cannot|can't)|"
    r"\b(still|currently)\s+(working|processing|reviewing|looking|dealing)|"
    r"\bwe (hold|have|store) (none|nothing))\b"
)
# A sure refusal needs one sentence that plainly refuses this request (`_plain_refusal`). Stock
# wording only talks about refusing: "there is no fee unless a request is manifestly unfounded",
# "we have no reason to refuse your request", "we reserve the right to refuse requests that...".
# Any of these words beside the refusal's own leaves the reading unsure, so the person reads it.
REFUSAL_DOUBT = re.compile(
    r"(\b(if|unless|where|when|whenever|whether|only|would|may|might|could|should|can|"
    r"rarely|seldom|unlikely|reserve|entitled to|right to|policy|in the event|in case|"
    r"not|never|no|neither|nor|without|cannot)|n't)\b"
)
# About requests in general, or what one may cost: policy, not an answer to this one.
GENERAL_REFUSAL = re.compile(r"\b(a request|any request|requests|a fee|charge)\b")
LIST_MARK = re.compile(r"^[ \t]*(?:[-*•]|\d+[.)])", re.MULTILINE)
NUMBER_ALONE = re.compile(r"^[ \t]*\d+\.$", re.MULTILINE)
# A refusal's own "not", like "not able to erase": "...unfounded and we will not act on it".
NO_ACTION = re.compile(
    r"\bmanifestly (unfounded|excessive),? and (we )?(will not|won't) (be acting|act) on it\b"
)
NO_ID_WANTED = re.compile(
    rf"(\b(if|should|where|in case) we (need|require)|(?:\bno|{_NOT})\s+(need|require)\w*|"
    r"\b(may|might|could)\s+(also\s+|still\s+|later\s+)?"
    r"(need|require|ask|request|have to|contact|be\s+(asked|required|requested))|"
    r"\bif\s+(necessary|needed|required)|"
    r"\b(verification|check)\s+(is\s+|was\s+|has been\s+)?(now\s+)?"
    r"(complete|completed|successful|passed|done)|"
    r"\bidentity\s+(has been|was|is)\s+(now\s+)?(verified|confirmed)|"
    r"\b(have|has)\s+(now\s+)?(successfully\s+)?verified your identity)\b"
)
# What the law allows, or what might happen, isn't the company taking its extension.
POSSIBLE_EXTENSION = re.compile(
    r"\b((may|might|can|could)\s+(need\s+to\s+|have\s+to\s+)?(be\s+)?extend\w*|"
    r"(may|might|can|could)\s+(\w+\s+){0,4}?be\s+extended|"
    r"(may|might|could)\s+(need|take|require)|"
    r"(allows?|permits?|entitle[sd]?)\s+(us|them|companies|organisations|organizations)\s+to\s+"
    r"extend|(allows?|permits?|provides?\s+for)\s+(an?\s+)?extension|reserves?\s+the\s+right|"
    r"in\s+some\s+cases|where\s+(requests|necessary|a request)|"
    r"if\s+(we|your\s+request|the\s+request|it))\b"
)
WITHIN_THE_MONTH = re.compile(
    r"\bwill\s+(respond|reply)\s+within\s+(one|a|1)\s+(calendar\s+)?month\b"
)
NOT_PROCESSOR = re.compile(rf"{_NOT}\s+(\w+\s+){{0,2}}?an?\s+(data\s+)?processor\b")
SETTLES = (REMOVED, NO_DATA, CANT_IDENTIFY)
# Of those, the ones that need the whole reply to be understood, and what it must plainly say.
ANSWERED = {REMOVED: understood.DELETED, NO_DATA: understood.NOTHING_HELD}
MARKETING_LIST = re.compile(
    r"\b(removed|unsubscribed|taken)\s+(you\s+|your\s+[\w\s]{0,25}?)?(from|off)\s+[\w\s]{0,30}"
    r"\b(lists?|e-?mails|marketing|newsletters?|campaigns?|promotions?)\b"
)
# Any word of the data, of deleting or keeping it, or of the request being finished. Wide on
# purpose: it only ever stops a chase, and then a person reads the reply.
ABOUT_THE_DATA = re.compile(
    r"\b(delet|eras|remov|destr|wip(e|ing)|purg|anonymi|redact|retain|retention|dispos|clear|"
    r"scrub|expung|forg[eo]t|complet|action|fulfil|compl(y|ied)|honou?r|clos(e|ing|ure))\w*|"
    r"\b(keep|kept|hold|held|store[sd]?)\b|"
    r"\b(data|information|details|records?|profiles?|accounts?)\b"
)
# What the company has, said without any of those words: "we do not have anything else about
# you", "that is all we had", "you were only on that list", "the rest is gone". Whether that
# means the rest is gone, never existed or is being kept is not for a list of wordings to say,
# so the person reads it.
#
# Every rule needs the company speaking of what it has or where the person is. None is a bare
# word, and two wider tries were taken back: "nothing", "anything", "yours", "the rest", "gone"
# and "only" fill everyday replies ("if you need anything else", "nothing more you need to do",
# "yours sincerely", "enjoy the rest of your day", "it hasn't gone to spam", "we have only
# just unsubscribed you"), and those are still chased. So this misses some statements. It is
# for the commonest ones.
#
# "Nothing" or "anything" that is only about what is left to do or to say.
_TO_DO = (
    r"(?!\s+(else\s+|more\s+|further\s+|left\s+)?(for\s+you\s+)?("
    r"(that\s+)?(you|we)\s+(need|have\s+to|must|should|can|could)\b|"
    r"to\s+(do|add|say|report|worry|be\s+done|pay|discuss)\b|wrong\b|"
    r"needs?\s+(to\s+be|doing)\b|"
    r"((is|was|will\s+be)\s+)?(needed|required|necessary)\b))"
)
# Emails still to go out: "no more emails scheduled", "some emails in the queue".
_TO_SEND = (
    r"(some\s+|a\s+few\s+|a\s+couple\s+of\s+|more\s+)?(e-?mails?|messages?|mailings?)\s+"
    r"(are\s+)?(scheduled|planned|queued|in\s+the\s+queue|to\s+send|going\s+out|lined\s+up|due)\b"
)
# "No further questions", as in "if we have any further questions we will be in touch".
_QUESTIONS = (
    r"(?!\s+(questions?|queries|concerns?|enquir\w+|inquir\w+|issues?|problems?|comments?|"
    r"doubts?|trouble|difficult\w+|action|steps?|news|updates?\s+(for|to)\b|"
    r"ways?\b|means\b|" + _TO_SEND + r"))"
)
_HAVE = r"(have|had|hold|held|got|keep|kept|store[sd]?)"
WHAT_THEY_HAVE = re.compile(
    # Every wording starts at the start of a word: said once here, so the rest isn't tried at
    # each of the other letters. It takes a third of the time.
    r"\b(?=[a-z])(?:"
    # "We have nothing else", "we don't have anything", "we hold no other...", "I've got none".
    rf"\b(we|i)('ve|'d)?(\s+[\w']+){{0,3}}?\s+{_HAVE}\s+("
    rf"(nothing|anything){_TO_DO}|(no|any)\s+(other|more|further){_QUESTIONS}|none)\b|"
    # "We still have your orders", "we never had more than that", "we only ever held one".
    rf"\b(we|i)\s+(do\s+)?still\s+(have|hold|keep|store)\b(?!\s+{_TO_SEND})|"
    r"\b(we|i)('ve)?\s+(have\s+)?never\s+(had|held|kept|stored)\b|"
    r"\b(we|i)('ve)?\s+(have\s+|had\s+)?only\s+(ever\s+)?(had|have|held|hold|got|kept|stored)\b"
    r"(?!\s+(a\s+)?(small|little|tiny|limited)\s+(\w+\s+)?(team|staff|office|crew|group)\b)|"
    # "There is nothing left", "there isn't anything else", "nothing else is stored".
    rf"\bthere('s|\s+(is|are|was|were))\s+(nothing|no\s+more)\b{_TO_DO}(?!\s+{_TO_SEND})|"
    rf"\bthere('s\s+not|\s+(is|are|was|were)(\s+not|n't))\s+anything\b{_TO_DO}|"
    r"\bnothing\s+(else\s+|more\s+|further\s+)?(is|are|was|were)\s+"
    r"(stored|held|kept|left|here|recorded|remaining|on\s+file)\b|"
    r"\b(not|n't|no\s+longer)\s+(on|in|part\s+of|listed\s+(on|in))\s+(anything|any\s+other)\b|"
    r"\b(not|n't)\s+aware\s+of\s+(anything|any)\b|\banything\s+(else\s+)?under\s+your\b|"
    # "That is all we had", "everything we hold", "the only thing we had", "only on that list".
    rf"\b(all|everything)\s+(that\s+)?(we|i)('ve)?\s+(ever\s+)?{_HAVE}\b(?!\s+(to|done|been)\b)|"
    r"\bthe\s+only\s+(place|thing|record|list|item|entry|detail|trace)\s+(that\s+|where\s+)?"
    r"(we|i)\b(?!\s+(ask|need|require|request|want)\b)|"
    r"\byou\s+(were|are|have\s+been|had\s+been)\s+only\s+(ever\s+)?(on|in)\b|"
    r"\bthat('s|\s+is)\s+it\s+from\s+(our|my)\s+(side|end)\b|"
    # "The rest is gone", "nowhere else", "no trace of you", "never been a customer".
    r"\bthe\s+rest\s+(is|are|has|have|was|were|will|stays?|remains?)\b(?!\s+up\s+to\b)|"
    r"\b(is|are|has|have|all)\s+(all\s+|now\s+|also\s+)?gone\b"
    r"(?!\s+(to|through|out|wrong|there|ahead|live)\b)|"
    r"\b(anywhere|nowhere)\s+else\b|\bnowhere\b|\bno\s+trace\b|"
    r"(?<!\byou subscribed )(?<!\byou signed up )(?<!\byou registered )"
    r"(?<!\bplease look )(?<!\bplease see )\belsewhere\b|"
    r"\bnever\s+been\s+(a|an|one\s+of\s+our)\s+(customers?|clients?|members?|users?|subscribers?)\b|"
    r"(?<!\bif you are )(?<!\bif you're )"
    r"\bnot\s+(a|an|one\s+of\s+our)\s+(customers?|clients?|members?|users?)\b|"
    # "Stays with us", "is still here", "is still active".
    r"\b(stays?|remains?)\s+(with\s+us|on\s+(our|file)|in\s+our|stored|held)\b|"
    r"(?<!\blink )(?<!\blinks )(?<!\bteam )(?<!\bwe )\b(is|are)\s+still\s+"
    r"(here|there|with\s+us|on\s+(our|file)|held|stored|active|open)\b|"
    # "Anything about you", "what we have on you", "linked to you", "that is yours".
    r"(?<!\bit's )(?<!\bit is )\b(anything|nothing|everything|else|all|things?|what|whatever)\s+"
    r"(about|on|regarding|concerning)\s+you\b|"
    r"\b(relating|related|belonging|linked|connected|associated|attached)\s+to\s+you\b|"
    r"\b(linked|associated)\s+with\s+you\b|"
    r"(?<!\bstay )(?<!\bkeep )(?<!\bbe )\bconnected\s+with\s+you\b|"
    r"(?<!\bchoice )(?<!\bdecision )(?<!\bcall )\b(of|is|are|was|were)\s+yours\b"
    r")"
)
# Where data is kept. Looked for in the list wording too: "removed you from our database and
# mailing list" is more than a mailing list.
WHERE_DATA_IS = re.compile(r"\b(databases?|systems?|crm|files?|servers?)\b")
ERASED = re.compile(
    r"\b(deleted|erased|purged|anonymi[sz]ed)\b(?!\s+(your|the|this)\s+(subscription|ticket|"
    r"message|e-?mail|enquiry|query))|"
    r"\bremoved\s+(all\s+)?(of\s+)?(your|the)\s+(personal\s+)?"
    r"(data|information|details|records?|profile|account)\b"
)
CONDITIONAL = re.compile(r"\b(if|once|unless|until|provided that|subject to|after you)\b")

RULES = [
    _r(
        SENDER_ONLY,
        r"\bwe (have not|haven't) processed your request for (the )?other "
        r"e-?mail addresses\b",
    ),
    _r(
        SENDER_ONLY,
        r"\bwe can only process requests for the e-?mail address "
        r"(the request was|you) sent (it )?from\b",
    ),
    _r(INFO_REQUESTED, r"\bplease (provide|send) (us )?(an additional|another) identifier\b"),
    _r(
        ACKNOWLEDGED,
        r"\bwe (have )?submitted a (delete my personal information|deletion) "
        r"request (on your behalf|for your e-?mail address)\b",
    ),
    _r(
        NO_DATA,
        r"\bwe did not locate the (listed )?identifiers you provided in "
        r"[^.!?]{1,60}systems?\b",
    ),
    _r(
        NO_DATA,
        r"\bwe do not (process or hold|hold or process) any matching personal "
        r"(data|information)( or profiles)? in our systems?\b",
    ),
    _r(
        REMOVED,
        r"\byour request to have your personal data (under our control )?"
        r"deleted from our systems has been completed\b",
    ),
    # Removed -------------------------------------------------------------------------------
    _r(
        REMOVED,
        r"\b(have|has|had)\s+(now\s+)?(been\s+)?(permanently\s+|successfully\s+)?"
        r"(deleted|erased|removed|suppressed|anonymi[sz]ed|purged)",
    ),
    _r(
        REMOVED,
        r"\b(deleted|erased|removed|purged)\s+(all\s+)?(of\s+)?(your|the)\s+(personal\s+)?"
        r"(data|information|details|records?|profile|listing|account)",
    ),
    _r(
        REMOVED,
        r"\b(request|erasure|deletion|removal)\b[\s\S]{0,30}\b(has been|is now|was)\s+"
        r"(completed|complete|processed|actioned|fulfilled)",
    ),
    _r(
        REMOVED,
        r"\b(added|placed|put)\s+(you|your\s+[\w\s]{0,25}?)\s+(to|on)\s+(our\s+)?"
        r"(suppression|do[- ]not[- ](contact|mail|sell)|opt[- ]out)",
    ),
    _r(
        REMOVED,
        r"\bno longer\s+(appear|be (listed|visible|shown|displayed|searchable)|"
        r"(hold|process|use|sell|share)\s+(any\s+)?(of\s+)?your)",
        2.0,
    ),
    _r(REMOVED, r"\b(opted|unsubscribed)\s+(you\s+)?out\b", 1.5),
    # Marketing stopped: part of it, not erasure. Weak on its own, so it reads as unsure.
    _r(REMOVED, r"\bno longer\s+(receive|be sent|get)\s+[\w\s]{0,20}(marketing|emails|mail)", 1.0),
    _r(
        REMOVED,
        r"\b(unsubscribed|removed)\s+(you\s+)?from\s+[\w\s]{0,30}(list|emails|marketing)",
        1.0,
    ),
    _r(REMOVED, r"\bsuccessfully\s+(deleted|removed|erased)", 2.0),
    # Held nothing ---------------------------------------------------------------------------
    _r(
        NO_DATA,
        r"\b(do|does|did)\s*(not|n't)\s+(hold|have|store|keep|process|retain)\s+"
        r"(or\s+(hold|have|store|keep|process|retain)\s+)?(any\s+)?(matching\s+)?"
        r"(personal\s+)?(data|information|records?|details|profiles?)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(no|any)\s+(personal\s+)?(data|information|records?|matches|match|results?)\b"
        r"[\s\S]{0,40}\b(found|located|held|matching|associated|relating|linked)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(could|were|was)\s*(not|n't)\s+(able to\s+)?(find|locate|identify|match)\s+"
        r"(any|you|your|a record|an account|a profile)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(not|n't)\s+(appear\s+to\s+be\s+)?(in|on|within)\s+our\s+"
        r"(database|systems?|records|files)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(did|have|has)\s*(not|n't)\s+(find|found|locate|located|identify|identified)\s+"
        r"(any|you|your)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(were|was|have been|had been)\s+unable\s+to\s+(find|locate|identify|match)\s+"
        r"(any|you|your)(?![\s\S]{0,40}\bwithout\b)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(not|n't)\s+(stored|held|kept|present|listed|found)\s+(in|on|within)\s+our\s+"
        r"(database|systems?|records|files)",
        negatable=False,
    ),
    _r(
        NO_DATA,
        r"\b(did|could|have|were)\s*(not|n't)\s+(able to\s+)?(locate|find|identify|match)\s+"
        r"(the\s+|any\s+(of\s+the\s+)?)?(listed\s+|provided\s+)?"
        r"(identifiers?|details|information|data)\s+(that\s+)?you\s+(provided|supplied|gave|sent)"
        r"\s+(in|on|within)\b[^.!?]{0,80}\b(systems?|databases?|records|platform)\b",
        negatable=False,
    ),
    _r(NO_DATA, r"\bhold no\s+(personal\s+)?(data|information|records?)", negatable=False),
    _r(NO_DATA, r"\b(nothing|no data)\s+(to delete|to remove|held)", negatable=False),
    # Proof of identity ----------------------------------------------------------------------
    _r(
        ID_REQUESTED,
        r"\b(verify|confirm|prove|validate|authenticate)\s+(your\s+)?(identity|who you are)",
    ),
    _r(
        ID_REQUESTED,
        r"\b(proof|copy|scan|photo)\s+of\s+(your\s+)?(id\b|identity|identification|"
        r"address|passport|driv\w+ licen[cs]e|utility bill|bank statement)",
    ),
    _r(ID_REQUESTED, r"\b(photo|photographic|government[- ]issued|valid)\s+(id|identification)\b"),
    _r(ID_REQUESTED, r"\bidentity\s+(verification|check|documents?)", 2.0),
    _r(
        ID_REQUESTED,
        r"\bverify\s+that\s+you\s+(own|are the (owner|subscriber|account holder))",
        negatable=False,
    ),
    _r(ID_REQUESTED, r"\b(passport|driving licen[cs]e|driver'?s licen[cs]e)\b", 1.0),
    # More details ---------------------------------------------------------------------------
    _r(
        INFO_REQUESTED,
        r"\b(provide|send|give|confirm)\s+(us\s+)?(with\s+)?(some\s+)?"
        r"(more|additional|further)\s+(information|details)",
    ),
    _r(
        INFO_REQUESTED,
        r"\b(which|what)\s+(email address|email|account|address|phone number|"
        r"username)\s+(you\s+)?(used|registered|did you use)",
    ),
    _r(
        INFO_REQUESTED,
        r"\b(unable|not able)\s+to\s+(locate|identify)[\s\S]{0,40}\bwithout\b",
        2.0,
        negatable=False,
    ),
    _r(INFO_REQUESTED, r"\bplease\s+(clarify|specify|tell us which)", 1.5),
    # More time ------------------------------------------------------------------------------
    _r(
        EXTENDED,
        r"\b(extend|extension|extending)\b[\s\S]{0,60}\b(two|2|further|additional)\s+months?",
    ),
    _r(EXTENDED, r"\b(additional|further|extra)\s+(two|2)\s+months?"),
    _r(
        EXTENDED,
        r"\b(complex|complexity|number of requests)\b[\s\S]{0,80}\b(extend|extension|"
        r"additional time|more time|further two)",
    ),
    _r(EXTENDED, r"\barticle\s+12\s*\(\s*3\s*\)[\s\S]{0,60}\bext", 1.5),
    # Web form -------------------------------------------------------------------------------
    _r(
        FORM_REQUIRED,
        r"\b(please|kindly|you (will )?need to|you must)\s+(use|complete|submit|fill"
        r" (in|out)|go to|visit)\s+(our|the)\s+(online\s+|dedicated\s+|secure\s+)?"
        r"(form|web ?form|portal|privacy (portal|cent(er|re))|request form|dsar form)",
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\b(can|could|are unable to|do)\s*(not|n't)?\s*(accept|process|action|"
        r"handle)\s+(these\s+|such\s+)?(requests?\s+)?(by|via|over|through)\s+e-?mail",
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\b(submit|make|raise|send)\s+(your|the|a|this)\s+request\s+(via|through|"
        r"using|on|at)\s+(our|the)\s+[\w\s]{0,20}(form|portal|page|website|link)",
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\bprivacy\s+(portal|request form|request centre|request center)\b",
        1.5,
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\b(visit|visiting|use|go to)\s+(our|the|this|[\w.]+'s)\s+[\w\s]{0,30}?(privacy|consumer|"
        r"user choice|opt[- ]?out)\s+(request\s+|choice\s+)?(portal|page|centre|center|tool)",
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\b(visit|visiting)\s+(this|our|the)\s+page\b[\s\S]{0,60}?\bopt[- ]?out",
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\brequest\s+the\s+(removal|deletion|suppression)\s+[\s\S]{0,40}?\b(at|via|using|"
        r"through|by completing)\b",
        negatable=False,
    ),
    _r(
        FORM_REQUIRED,
        r"\bby\s+completing\s+(this|our|the)\s+(online\s+)?(form|web ?form)",
        negatable=False,
    ),
    # Click to confirm -----------------------------------------------------------------------
    # The request, or the email address, must be confirmed by visiting a link. Not "verify your
    # identity": that's proof of ID, above.
    _r(
        VERIFY_LINK,
        r"\b(click|tap|follow|use|visit|open)\s+(on\s+)?(the|this|our)\s+(link|button|url)\b"
        r"[\s\S]{0,60}?\b(confirm|verify|validate|complete|activate|finali[sz]e)\b",
    ),
    _r(
        VERIFY_LINK,
        r"\b(confirm|verify|validate)\s+(your\s+|this\s+|the\s+)?(email address|e-?mail|"
        r"request|removal|opt[- ]?out|suppression|submission|deletion)\b[\s\S]{0,60}?"
        r"\b(link|button|clicking|below)\b",
    ),
    _r(VERIFY_LINK, r"\b(verification|confirmation)\s+link\b", 1.5),
    # Refused --------------------------------------------------------------------------------
    _r(
        REFUSED,
        r"\b(unable|not able|cannot|can't|will not|won't|not in a position)\s+to\s+"
        r"(comply|delete|erase|remove|action|fulfil|fulfill|grant|agree)",
        negatable=False,
    ),
    _r(
        REFUSED,
        r"\b(decline|refuse|reject)\w*\s+(your|this|the)\s+(request|erasure)",
        negatable=False,
    ),
    _r(
        REFUSED,
        r"\b(legitimate interests?|legal obligation|exemption|exempt)\b[\s\S]{0,80}\b"
        r"(retain|continue|keep|process|unable|not)",
        1.5,
        negatable=False,
    ),
    _r(REFUSED, r"\bmanifestly unfounded|\bmanifestly excessive", negatable=False),
    _r(
        REFUSED,
        r"\b(not|n't)\s+(subject to|covered by)\s+(the\s+)?(uk\s+)?(gdpr|data protection)",
        negatable=False,
    ),
    _r(
        REFUSED,
        r"\b(publicly available|public records?|open register|electoral roll)\b[\s\S]{0,80}"
        r"\b(continue|entitled|lawful|permitted|will (still )?(display|show|publish))",
        1.5,
        negatable=False,
    ),
    # Can only find people by a device ID -------------------------------------------------------
    _r(
        CANT_IDENTIFY,
        r"\b(advertising|device|online|digital|cookie|mobile)\s+(advertising\s+)?"
        r"(id|ids|identifiers?)\b",
        1.0,
        negatable=False,
    ),
    _r(
        CANT_IDENTIFY,
        r"\b(without|absence of|need|needs|require|requires|required|provide|resubmit)\b"
        r"[\s\S]{0,60}?\b(advertising|device|online|digital|cookie|mobile)\s+(advertising\s+)?"
        r"(id|ids|identifiers?)\b",
        negatable=False,
    ),
    _r(
        CANT_IDENTIFY,
        r"\b(do|does)\s*(not|n't)\s+(generally\s+)?(hold|maintain|collect|store|keep)\b"
        r"[\s\S]{0,40}?\b(such as|like)\s+(your\s+)?(first and last\s+|full\s+)?"
        r"(names?|e-?mail)",
        negatable=False,
    ),
    _r(
        CANT_IDENTIFY,
        r"\b(systems?|we|platform)\s+(only\s+)?(operate|operates|work|works|rely|relies)\s+on\s+"
        r"(digital|device|online|pseudonymous|cookie)\s+(ids|identifiers)",
        negatable=False,
    ),
    _r(CANT_IDENTIFY, r"\b(do|does|can)\s*(not|n't)\s+recogni[sz]e\s+you", 1.5, negatable=False),
    # Another company controls the data -------------------------------------------------------
    _r(
        PROCESSOR,
        r"\b(as|are|is)\s+(only\s+|solely\s+)?an?\s+(service provider\s*/\s*)?"
        r"(data\s+)?processor\b",
        negatable=False,
    ),
    _r(
        PROCESSOR,
        r"\b(contact|reach out to|direct your request to|submit your request to)\s+(the|our|your|"
        r"that)\s+(relevant\s+)?(data\s+)?(controller|client|customer|app developer|publisher)",
        1.5,
        negatable=False,
    ),
    # How do you know us? ---------------------------------------------------------------------
    _r(
        RELATIONSHIP,
        r"\b(understand|know|tell us|clarify|confirm)\s+(what|which)\s+(relationship|"
        r"connection|interaction)\s+you\s+(have|had)",
        negatable=False,
    ),
    _r(
        RELATIONSHIP,
        r"\bare you\b[\s\S]{0,12}?\ban?\s+(former|current|existing)\s+(or\s+(current|former)\s+)?"
        r"(employee|customer|client|user)",
        1.5,
        negatable=False,
    ),
    # Just acknowledging ---------------------------------------------------------------------
    _r(
        ACKNOWLEDGED,
        r"\backnowledge\s+(receipt of\s+)?your\s+(request|e-?mail|message)",
        negatable=False,
    ),
    _r(ACKNOWLEDGED, r"\bwill\s+process\s+(it|your request|this request)\b", 1.5, negatable=False),
    _r(
        ACKNOWLEDGED,
        r"\b(we have|we've|we)\s+(successfully\s+)?received\s+your\s+(request|e-?mail|"
        r"message|enquiry|inquiry|correspondence)",
        negatable=False,
    ),
    _r(
        ACKNOWLEDGED,
        r"\byour\s+(request|e-?mail|message|enquiry|inquiry|ticket)\b[\s\S]{0,30}?\b"
        r"(has been|was)\s+(received|logged|registered|recorded)",
        negatable=False,
    ),
    _r(
        ACKNOWLEDGED,
        r"\b(will|aim to|endeavour to|endeavor to)\s+(respond|reply|get back|"
        r"(be|get) in touch|come back)\b[\s\S]{0,30}\b(within|in|as soon|at the earliest)",
        1.5,
        negatable=False,
    ),
    _r(
        ACKNOWLEDGED,
        r"\b(ticket|case|reference|request)\s*(number|no\.?|#|id)\s*[:#]?\s*\w*\d",
        1.0,
        negatable=False,
    ),
    _r(
        ACKNOWLEDGED,
        r"\b(automated|automatic)\s+(response|reply|message|acknowledg)",
        2.0,
        negatable=False,
    ),
    _r(
        ACKNOWLEDGED,
        r"\b(is being|will be)\s+(processed|reviewed|looked into|passed)",
        1.5,
        negatable=False,
    ),
    _r(
        ACKNOWLEDGED,
        r"\bthank(s| you)\s+for\s+(your|contacting|getting in touch)",
        0.5,
        negatable=False,
    ),
    # Out of office --------------------------------------------------------------------------
    _r(
        AUTO_REPLY,
        r"\bout of (the )?office\b|\bon (annual )?leave\b|\blimited access to (my )?e-?mail",
        2.5,
        negatable=False,
    ),
]

# More than "we've got it" ------------------------------------------------------------------
# An acknowledgement or an automatic reply is filed away without a word to the person, so it must
# hold nothing they need: nothing asked of them, no "we won't deal with it here", no "closed", no
# "write to someone else". Any of these makes the reading unsure, and a person looks.
_ASKED = r"\b(?:please|kindly),?\s+(?:\w+\s+)?"
_YOU_MUST = (
    # "You must not copy or disclose this message" is a footer; any other "must not" isn't.
    r"\byou\s+(?:must(?!\s+not\s+(?:copy|disclose|distribute|disseminate|print|forward|share|"
    r"rely|read|store|retain|take\s+any\s+action|"
    r"use(?:,|\s+(?:or|(?:this|the)\s+(?:message|e-?mail|information))))"
    # ...and not when the rest of the sentence is about requests or where to send them.
    r"(?![^.]*\b(?:requests?|address|mailbox|inbox|team|form|line|us|data|delet\w+|matters?|"
    r"purposes?)\b))|"
    r"(?:will\s+)?need\s+to(?!\s+know\b)|(?:will\s+)?have\s+to|"
    r"(?:are|will\s+be)\s+required\s+to)\b"
)
_CONTACT = r"(?:reply|respond|call|phone|ring|write|contact|e-?mail|get\s+in\s+touch)\b"
_SIGN_IN = r"(?:log\s?in|sign\s?in)\b"
# "Please quote your reference in any reply" is a footer; "please quote your account number" isn't.
_GIVE = (
    r"(?:(?:confirm|complete|fill|send|re-?send|provide|supply|submit|return|forward|direct|address|"
    r"clarify|specify|verify|validate|upload|attach|sign(?!\s?in\b))\b|"
    r"(?:give|share)\s+(?:with\s+)?(?:us\s+)?(?:your|the|details|more|further|proof)\b|"
    r"(?:include|quote)\s+(?!(?:(?:the|this|your|our)\s+)?(?:\w+\s+)?"
    r"(?:ref|reference|case|ticket|request)\b))"
)
_LINK = r"(?:the|this|our|your)\s+(?:\w+\s+){0,3}(?:link|button|form|web\s?form|portal)\b"
_READ_ONLY = (
    r"(?!.{0,120}\b(?:unsubscribe|for\s+(?:more|further)|to\s+(?:learn|find|read|see|view))\b)"
)
# "Please send us an email" is getting in touch; "please send us your ID" is not.
_SEND_A_MESSAGE = r"send\s+(?:us\s+)?(?:an?\s+)?(?:e-?mail|message)\b(?!\s+(?:with|containing)\b)"
_LET_US_KNOW = r"(?:tell\s+us|let\s+us\s+know|advise)\b"

# Asks no courtesy excuses, wherever it stands: something has to be given, or done.
ASKS = re.compile(
    rf"{_ASKED}(?!{_SEND_A_MESSAGE}){_GIVE}|"
    rf"{_ASKED}(?:ensure|make\s+sure|be\s+sure|remember)\s+(?:that\s+)?(?:you|to)\s+(?:\w+\s+)?{_GIVE}|"
    rf"{_ASKED}(?:click|follow|tap|use)\s+(?:on\s+)?{_LINK}{_READ_ONLY}|"
    # "To exercise your rights, please visit...": where the request has to go.
    r"\bto\s+(exercise|delete|erase|request|submit|make(?!\s+a\s+complaint))\b[^.]{0,80}?\b"
    r"(please|kindly)\s+(\w+\s+)?(visit|use|go\s+to|e-?mail|contact|write|click|log\s?in)\b|"
    rf"{_ASKED}{_CONTACT}[^.]{{0,40}}?\bwith\s+(your|a|an|the|proof|details)\b|"
    # "Please visit our website for more information" is a footer; "...to submit your request"
    # is where the request has to go.
    rf"{_ASKED}(?:{_SIGN_IN}|(?:visit|use|go\s+to)\b).{{0,60}}?\band\s+{_GIVE}|"
    rf"{_ASKED}(?:{_SIGN_IN}|(?:contact|call|write|e-?mail|visit|use|go\s+to)\b).{{0,120}}?\bto\s+"
    r"(submit|make|complete|send|raise|lodge|file|exercise|request|delete|erase|remove)\b|"
    r"\b(could|can|would)\s+you\s+(please\s+|kindly\s+)?(confirm|provide|send|tell|let|supply|"
    r"clarify|specify|complete|fill|reply|respond|e-?mail|contact|give|share|upload|sign|include|"
    r"verify)\b|"
    rf"{_YOU_MUST}(?!\s+(?:{_CONTACT}|{_SIGN_IN}|visit\b))|"
    r"\byou\s+should\s+(send|submit|make|write|e-?mail|contact|complete|use)\b|"
    r"\byou\s+can\s+only\s+(send|submit|make)\b|"
    r"\bunless\s+you\s+(confirm|reply|respond|provide|send|contact|complete)\b|"
    # "If we need more information, we'll be in touch" asks for nothing yet.
    # "This is where we need..." and "in this case we need..." do ask.
    # So do "will need" and "still need", whatever comes before it.
    r"(?:(?<!\bif )(?<!\bshould )(?<!\bin case )(?:(?<!\bwhere )|(?<=\bis where ))|"
    r"(?=we\s+(?:will|shall|do|still)\b))"
    r"\bwe\s+((will|shall|would|do|still|also|just|now|first|therefore)\s+){0,3}(need|require)\s+"
    r"(you|your|a|an|the|some|further|more|additional|proof|confirmation)\b|"
    r"(?<!\bno )(?<!\bif )(?<!\bif any )"
    r"(?<!\bwhere )(?<!\bin case )\b(further|more|additional)\s+"
    r"(information|details?|proof)\s+(is|are)\s+(required|needed)\b|"
    r"\bbefore\s+we\s+(can|could|are\s+able|will|start|begin|proceed|process)\b|"
    r"(?<!no )(?<!free of )\b(fee|charge)\b[^.]{0,40}\b(payable|required|applies|due)\b"
)
# Two wordings that only look like "you need to", taken out before ASKS is tried: the reason in
# a courtesy ("if you need to update your request, please contact us"), and "there is nothing
# you need to do" where it ends its sentence or goes straight on to what they will do.
_NO_MORE = (
    r"(?:\s+(?:anything\s+)?(?:further|more|else|now|right\s+now|for\s+now|yet|at\s+present|"
    r"at\s+this\s+(?:time|stage|point)|in\s+the\s+meantime))*"
)
NOT_YOU_NEED_TO = re.compile(
    r"\bif\s+you\s+need\s+to\s+(update|change|amend|add|withdraw|cancel|check|track|view|"
    r"follow\s+up|get\s+in\s+touch|contact)\b|"
    rf"\bnothing\s+((further|more|else)\s+)?(that\s+)?you\s+need\s+to\s+do{_NO_MORE}"
    r"(?=\s*[.!]?\s*$|[;,:]?\s+(and\s+)?we\s+(will|shall)\b)"
)
# Getting in touch: an everyday footer when a courtesy is anywhere in the sentence ("please
# contact us if you have any questions").
ASKS_CONTACT = re.compile(rf"{_ASKED}{_CONTACT}")
# Signing in, telling them something, or having to get in touch: excused only by a courtesy that
# comes first ("if you want to track it, please log in").
ASKS_AFTER_COURTESY = re.compile(
    rf"{_ASKED}(?:{_SIGN_IN}|{_LET_US_KNOW}|{_SEND_A_MESSAGE})|"
    rf"{_ASKED}(?:visit|go\s+to)\s+(?:https?://|www\.){_READ_ONLY}|"
    rf"{_YOU_MUST}\s+(?:{_CONTACT}|{_SIGN_IN}|visit\b)"
)
# The sentence is only a courtesy: "if you have any questions, please contact us".
COURTESY = re.compile(
    r"\bif\s+you\s+(have|need|require|would\s+like|want)\s+(any|anything|further|more|other|"
    r"additional|help|assistance|support|questions?|queries|concerns?|"
    r"to\s+(discuss|speak|talk|know\s+more))\b|"
    r"\bif\s+you\s+(need|want|wish|would\s+like)\s+to\s+(update|change|amend|add|withdraw|cancel|"
    r"check|track|view|follow\s+up|get\s+in\s+touch|contact)\b|"
    r"\bshould\s+you\s+(have|need|require|wish)\b|"
    r"\b(if|should|where|in\s+case)\s+we\s+(need|require)\b|"
    r"\b(may|might)\s+(need|require|ask|contact)\b|\bif\s+you\s+did\s+not\b|"
    r"\bhesitate\b|\bfeel\s+free\b|\burgent(ly)?\b|\bfor\s+your\s+records\b|"
    # The message reached the wrong reader; not "you wrote to us by mistake, contact...".
    r"\bif\s+(you|this)\b((?!\b(us|our|we)\b)[^.]){0,60}"
    r"\b(received|reached\s+you|sent\s+to\s+you)\b"
    r"((?!\b(us|our|we)\b)[^.]){0,40}\b(in\s+error|by\s+mistake)\b|\bintended\s+recipient\b|"
    r"\b(nothing|no\s+(further\s+)?action)\b[^.]{0,30}\b(need|needed|required|necessary)\b"
)
# "Requests", "such requests", "privacy requests by email": what a company won't deal with here,
# as opposed to "we do not process your data for marketing".
_REQUESTS = r"(\w+\s+){0,3}(requests?|enquir\w+|inquir\w+|e-?mails?|messages?|correspondence)\b"
_MATTER = (
    r"(requests?|tickets?|cases?|matters?|files?|enquir(?:y|ies)|inquir(?:y|ies)|applications?)"
)
# "Your request 48213", "ticket #48213", "your request (ref: 48213)".
_NUMBERED = (
    r"(?:[\s(\[#]{1,3}(?:ref(?:erence)?|number|no|id|[\w-]{0,20}\d[\w-]{0,20})[.:)\]]{0,2}){0,3}"
)
_LATELY = (
    r"(?:(?:now|since|already|also|automatically|therefore|subsequently|then|shortly)\s+){0,2}"
)
_CLOSED = (
    r"(closed|rejected|declined|cancelled|canceled|denied|dismissed|refused|withdrawn|archived|"
    r"resolved|solved)"
)
_IT = rf"(it|them|((this|these|the|your)\s+)?(\w+\s+){{0,2}}{_MATTER})\b"
# What they won't do to the request, or to the data. This only keeps a reply from being filed:
# whether it's a refusal, which has Autopilot complain, is for RULES to say.
_ACT_ON_IT = (
    r"(delet|eras|remov|comply|fulfil|act(ing)?\s+(up)?on|proceed|progress|complet|grant|agree|"
    r"honou?r)\w*"
)
_WONT = (
    r"(?:(?:will|shall|can|could|do|does|did)\s*(?:not|n't)(?:\s+be\s+able\s+to)?|won't|can't|shan't|"
    r"(?:are|is|am)\s+(?:not\s+able|unable)\s+to|(?:are|is)n't\s+able\s+to|"
    r"(?:have|has)\s+(?:not\s+been\s+able|been\s+unable)\s+to)"
)
_DEALT_WITH = (
    r"(actioned|processed|read|answered|considered|responded|dealt|accepted|reviewed|completed|"
    r"fulfilled|granted|handled|verified)"
)
_PRIVACY = r"(data\s+protection|privacy|gdpr|erasure|deletion|subject\s+access)"
WONT_DEAL = re.compile(
    rf"\b(only|solely)\s+(accept|process|handle|action|deal\s+with|respond\s+to|consider)\s+"
    rf"{_REQUESTS}|"
    r"\b(we|our\s+\w+|this\s+(team|mailbox|address|inbox|office|department|company|account))\s+"
    rf"(therefore\s+|also\s+|now\s+)?{_WONT}\s+(be\s+)?"
    rf"({_ACT_ON_IT}|"
    r"(respond|reply|correspond|deal|answer|help|assist)\w*|"
    r"accept(?!\s+(any\s+)?(liability|responsibility))\w*|"
    rf"action\s+(this|it|your)\b|"
    rf"(process|handle|consider|action|read)\w*\s+{_REQUESTS})|"
    r"\b(requests?|e-?mails?|messages?|correspondence|enquir\w+|inquir\w+)\s+(\w+\s+){0,4}"
    r"(will\s+not|won't|cannot|can\s+not|can't|could\s+not|are\s+not|aren't)\s+(be\s+)?"
    rf"{_DEALT_WITH}\b|"
    rf"\b{_MATTER}{_NUMBERED}\s+(has|have|was|were|is|could|can|will)\s*not\s+(been?\s+)?"
    rf"{_DEALT_WITH}\b|"
    rf"\b{_MATTER}{_NUMBERED}\s+(is|was)\s+incomplete\b|"
    rf"\bwe\s+no\s+longer\s+(accept|(process|handle|take|answer)\s+{_REQUESTS})\b|"
    # Sent somewhere else: "privacy requests should be sent to...", "for data protection
    # requests please email...". A courtesy in the same sentence doesn't excuse these.
    r"\b(requests?|enquir\w+|inquir\w+)\s+(\w+\s+){0,3}(should|must|need\s+to|have\s+to)\s+be\s+"
    r"(sent|made|submitted|directed|addressed|raised)\b|"
    r"\b(requests|enquiries|inquiries)\s+(\w+\s+){0,2}go\s+to\b|"
    rf"\b{_PRIVACY}\s+(requests|matters|enquiries|inquiries|queries)\s+(are|can|may)\s+(\w+\s+)?"
    r"(handled|made|dealt\s+with|sent|submitted|managed)\s+(at|via|through|on|using|to|by\b.{0,60}@)|"
    rf"\b{_PRIVACY}\s+(\w+\s+)?(requests?|matters?|enquir\w+|inquir\w+|quer\w+|issues?)\b"
    r"[^.]{0,60}\b(please|kindly)\s+(\w+\s+)?(e-?mail|contact|write|send|use|visit|direct)\b|"
    r"\bwe\s+(\w+\s+){0,2}(take|taking|took|taken)\s+no\s+(further\s+)?action\b|"
    r"\bwe\s+(?:\w+\s+){0,2}?(?:not|\w+n't)\s+(?:be\s+)?(?:take|taking)\s+(?:any\s+)?"
    r"(?:further\s+)?action\b|"
    r"\bno\s+(further\s+)?action\s+will\s+be\s+taken\b|"
    r"\bwill\s+not\s+receive\s+a\s+(reply|response)\b|"
    # Whatever the subject ("your request 48213", "both of your requests", "our offices").
    rf"\b(has|have|had)\s+{_LATELY}been\s+{_LATELY}((marked|set|recorded|treated)\s+((as|to)\s+)?)?"
    rf"{_LATELY}{_CLOSED}\b|"
    rf"\b(it|{_MATTER}{_NUMBERED})\s+(is|was|are|were)\s+(being\s+)?{_LATELY}{_CLOSED}\b|"
    rf"\b(we|have|has|had)\s+{_LATELY}{_CLOSED}\s+{_IT}|"
    rf"\b(are|am|is|be)\s+{_LATELY}(clos|reject|declin|cancell?|refus|dismiss|archiv)ing\s+{_IT}|"
    rf"\b(will|shall|(decided|going|have)\s+to)\s+{_LATELY}(close|reject|decline|cancel|refuse|"
    rf"dismiss|archive)\s+{_IT}|"
    rf"\bmarked\s+{_IT}{_NUMBERED}\s+(as\s+)?{_LATELY}{_CLOSED}\b|"
    r"\b(is|are|been|placed|put)\s+(currently\s+)?on\s+hold\b|"
    rf"\b(consider|regard|treat)\w*\s+(this|the|your)\s+{_MATTER}\s+(as\s+)?(now\s+)?"
    r"(closed|resolved|complete|completed)\b|"
    rf"\b{_MATTER}{_NUMBERED}\s+will\s+{_LATELY}be\s+{_LATELY}(?!resolved|solved){_CLOSED}\b|"
    rf"{_NOT}\s+(been\s+)?delivered\b|\bundeliverable\b|"
    r"\bdoes\s+not\s+accept(?!\s+(any\s+)?(liability|responsibility))\b|"
    r"\b(have|has)\s+left\s+(the\s+)?(company|organisation|organization|business|firm|team)\b|"
    r"\bno\s+longer\s+(works?|employed|with\s+(the|us)|monitored|in\s+use|used|active|valid|"
    r"available)\b"
)
# Nobody reads that mailbox. Next to "please do not reply" it's an everyday footer; on its own
# it may mean nobody will read the request.
NOT_READ = re.compile(
    r"\b(mailbox|inbox|address|account)\s+is\s+not\s+(being\s+)?(monitored|read|checked)\b"
)
DO_NOT_REPLY = re.compile(r"\b(not|no\s+need\s+to)\s+(\w+\s+)?reply\b")
# A line that starts a new sentence, though the one before it had no full stop: a footer line
# can't excuse the line after it. A wrapped line ("...any questions,\nplease contact us") doesn't
# start with a capital.
NEW_LINE = re.compile(
    r"\n[^\S\n]*(?=(?:Please|Kindly|You|We|Your|Our|If|For|To|Should|Could|Can|Would|Before)\b)"
)
CONTRACTIONS = (
    (re.compile(r"\bwon't\b"), "will not"),
    (re.compile(r"\bcan't\b"), "cannot"),
    (re.compile(r"\bshan't\b"), "shall not"),
    (re.compile(r"n't\b"), " not"),
    (re.compile(r"'ll\b"), " will"),
    (re.compile(r"'re\b"), " are"),
    (re.compile(r"'ve\b"), " have"),
    (re.compile(r"'d\b"), " would"),
    (re.compile(r"\b(it|that|this|which)'s\b"), r"\1 is"),
)

# How much of an email is read. A company's own words run to a few thousand characters; the rest
# of a longer one stays unread, though the whole email is kept. Nothing is ever settled, filed or
# followed on part of an email: see `Classification.cut`.
MAX_HTML = 500_000  # as it arrived, tags and all
MAX_TAGS = 30_000  # what takes longest to read: a long newsletter has a few thousand
MAX_ATTRIBUTES = 60_000  # as slow, and a long newsletter has a few of them to a tag
LONG_TAG = 2 * MAX_ATTRIBUTES  # characters: no shorter tag has room for that many
MAX_WORDS = 60_000  # its own words, without the quoted letter
MAX_SENTENCE = 3_000
MAX_SENTENCES = 1_500

# Where quoted text starts. Everything from here down is ignored.
QUOTE_STARTS = [
    re.compile(r"^\s*on\s.{0,120}\bwrote:\s*$", re.IGNORECASE),
    re.compile(r"^\s*-{2,}\s*original message\s*-{2,}", re.IGNORECASE),
    re.compile(r"^\s*_{8,}\s*$"),
    re.compile(r"^\s*(from|sent|von):\s.+@", re.IGNORECASE),
    re.compile(r"^\s*to the data protection officer", re.IGNORECASE),  # our own letter, pasted
    re.compile(r"\bi am writing to exercise my rights under\b", re.IGNORECASE),  # ...mid-line
    re.compile(r"^\s*-{2,}\s*forwarded message", re.IGNORECASE),
]
AUTO_SUBJECT = re.compile(
    r"^\s*(automatic reply|auto(matic)?[- ]?reply|auto:|out of (the )?office)", re.IGNORECASE
)
# An ID request that names actual documents: only the person decides whether to send those.
DOCUMENTS = re.compile(
    r"\b(passport|driv\w* licen[cs]e|utility bill|bank statement|council tax|birth certificate|"
    r"(national )?(id|identity) card|proof of address|selfie|photo(graphic)? (id|identification)|"
    r"government[- ]issued|(carrier|phone|mobile|telephone)('s)? (bill|statement)|"
    r"(copy|scan|photo(graph)?|picture|image) of (your |an? )?(photo )?"
    r"(id|identity|identification|documents?)\b)",
    re.IGNORECASE,
)
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
# From an address's first character, and no longer than an address may be: without both, a long
# run of letters is looked through again from each one.
EMAIL_RE = re.compile(
    r"(?<![a-z0-9._%+-])[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,255}\.[a-z]{2,63}", re.IGNORECASE
)
# "Please send your number with the country code": a follow-up can give it in +44 form.
PHONE_FORMAT = re.compile(
    r"\b(phone|mobile|telephone)?\s*number\b[\s\S]{0,120}?\b(country code|international format)"
    r"|\b(country code|international format)\b[\s\S]{0,60}?\bnumber\b",
    re.IGNORECASE,
)


PHONE_GIVEN = re.compile(
    r"\b(thank you|thanks|grateful)\s+for\s+(providing|sending|supplying|confirming|giving|"
    r"sharing|letting us have|including)|"
    r"\bwe\s+(have\s+|'ve\s+)?(now\s+)?(received|got)\s+your\b",
    re.IGNORECASE,
)


def _sentence_up_to(text: str, start: int, end: int) -> str:
    """From the start of the sentence that `start` is in, to `end`."""
    begins = max(text.rfind(mark, 0, start) for mark in (".", "!", "?", "\n"))
    return text[begins + 1 : end]


# The one way a reply names the controller for Stealth to write to: on one line, "the controller
# is NAME, ADDRESS" or "contact our client NAME at ADDRESS". The word alone is not enough: help
# desks, footers and regulators are all mentioned next to "customer" or "controller". Read in the
# company's own capitals, since every word of a name starts with one.
_WHOSE = r"\b(?i:the|our)\s+(?:(?i:relevant)\s+)?(?:(?i:data)\s+)?"
_OF_YOUR_DATA = r"(?:\s+(?:of|for)\s+(?:your|this|the)\s+(?:personal\s+)?(?:data|information))?"
# Not "and": that would be two companies.
_NAME = r"[A-Z0-9][\w&'-]*(?:\s+(?:[A-Z0-9][\w&'-]*|&|of|the|ltd|plc)){0,6}"
_ITS_ADDRESS = (
    r"[\s,:(<\[-]{0,4}(?:(?i:at|via|by\s+e-?mail(?:\s+at)?|e-?mail(?:\s+address)?)\b[\s:(<]{0,3})?"
    # Whole, from its first character: a capital must not let the name before it take "S" and
    # leave "upport@", which no longer reads as a help desk's mailbox.
    r"(?<![A-Za-z0-9._%+-])(?P<address>[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,})"
)
NAMES_CONTROLLER = (
    re.compile(
        rf"{_WHOSE}(?i:controller|client|customer){_OF_YOUR_DATA}\s+is\s+"
        rf"(?P<name>{_NAME})?{_ITS_ADDRESS}"
    ),
    re.compile(
        r"\b(?i:contact|e-?mail|write\s+to|reach\s+out\s+to|"
        rf"(?:direct|send|submit)\s+your\s+request\s+to)\s+{_WHOSE}"
        # "our client Retail Ltd", but not "our Customer Hub": that's one name.
        rf"(?:(?i:controller|client|customer),|(?:[Cc]ontroller|client|customer)\b{_OF_YOUR_DATA})"
        rf"\s*(?P<name>{_NAME})?{_ITS_ADDRESS}"
    ),
)
# Not a name: a desk, a role, or somebody who only answers or acts for the company.
HELP_DESK = re.compile(
    r"\b(services?|support|care|success|help\w*|team|relations|experience|portal|cent(re|er)|desk|"
    r"queries|enquiries|inquiries|contact|happiness|feedback|complaints?|tickets?|accounts?|"
    r"manager|hotline|line|operations|representatives?|rep|officer|dpo|ico|commissioner|"
    r"solicitors?|lawyers?|attorneys?|law|legal|advocates?|liaison|onboarding|office|affairs|"
    r"department|dept|agents?|partners?|admin\w*|hub|privacy|data|you|your)\b",
    re.IGNORECASE,
)
# The same for a mailbox: "support@", "customer.care@".
HELP_DESK_MAILBOX = re.compile(
    r"(^|[._+-])(support|help\w*|tickets?|casework|services?|care|info|hello|contact|enquiries|"
    r"inquiries|sales|team|customers?|clients?|complaints?|accounts?|office|admin)($|[._+-])"
)
# Their addresses belong to whichever company rents the desk. An address under a company's own
# part of one (privacy@retail.zendesk.com) is dropped by the no-subdomain rule already.
HELP_DESK_HOST = re.compile(
    r"^(zendesk|fresh(desk|service|works)|helpscout|intercom|kayako|gorgias|happyfox|zohodesk|"
    r"servicenow|service-now|salesforce)\."
)
# "Please do not contact our client...", "to complain to the regulator, contact...".
NOT_ABOUT_THE_CONTROLLER = re.compile(
    rf"({_NOT}|\bcannot|\bno\s+need)\s+(\w+\s+){{0,3}}"
    r"(controller|contact|e-?mail|write|reach|direct|send|submit)\b|"
    r"\bsub-?\s?processors?\b|\bregulator|\bcomplain|"
    r"\bsupervisory\b|\bombudsman\b|\bcommissioner\b|\bdear\b"
)
# More than one controller, anywhere in the reply: which to write to is the person's choice.
SEVERAL_CONTROLLERS = re.compile(
    r"\bjoint(ly)?\b[^.]{0,20}\bcontroll|\bco-?controller|"
    r"\b(another|other|second)\s+(data\s+)?controllers?\b|"
    r"\balso\s+(a|the|our)\s+(data\s+)?(controller|client|customer)\b"
)
ANOTHER_NAMED = re.compile(r"^[\s)>\],]*(and|or|&)\s+(?!who\b|they\b|it\b)")
NO_REPLY = re.compile(
    r"(^|[._-])(no|do[-._]?not|never)[-._]?reply|"
    r"^(notifications?|mailer|bounces?|automated|auto|postmaster|system)\b"
)
# Anyone can have an address here, so its domain says nothing about the company.
PUBLIC_MAIL = re.compile(
    r"^(.+\.)?((gmail|googlemail|outlook|icloud|me|mac|mail|zoho|fastmail|tutanota|btinternet|sky|"
    r"virginmedia|hey|duck)\.com|tuta\.io|web\.de|qq\.com|mail\.ru|talktalk\.net|"
    r"(yahoo|ymail|hotmail|live|gmx|proton|protonmail|pm|aol|msn|yandex)\.[a-z]{2,3}(\.[a-z]{2})?)"
)
WEB_NAME = re.compile(
    r"(?<![\w/.@-])www\.[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){1,10}", re.IGNORECASE
)


@dataclass(frozen=True)
class Classification:
    kind: str
    confident: bool
    quote: str = ""  # the sentence that decided it, for showing the person
    scores: dict[str, float] = field(default_factory=dict)
    urls: tuple[str, ...] = ()
    documents: bool = False  # it asks for ID documents (passport, licence, bill...)
    phone_format: bool = False  # it asks for your phone number with its country code
    # Email addresses, and bare web names ("www.shop.example"), in their own words (not the
    # quoted letter): every company the reply mentions, with `urls`.
    addresses: tuple[str, ...] = ()
    # Of those, the ones given as the controller's own (NAMES_CONTROLLER). An address anywhere
    # else (a help-desk service's small print, a complaints line) isn't the controller's.
    controllers: tuple[str, ...] = ()

    expects_link: bool = False
    cut: bool = False  # too long to read to the end, so never sure
    notice: bool = False  # from an address mail systems write from, so never sure
    unreadable: bool = False  # something in it stopped Stealth reading it at all
    # "Removed", but every word of it is about marketing: a mailing list, "unsubscribed".
    marketing_only: bool = False

    @property
    def label(self) -> str:
        return LABELS[self.kind]

    @property
    def needs_nothing(self) -> bool:
        """Acknowledgements and out-of-office replies: no action, no "reply to read"."""
        return self.confident and self.kind in (ACKNOWLEDGED, AUTO_REPLY)


# An email Stealth couldn't make out at all.
UNREAD = Classification(UNKNOWN, False, unreadable=True)


_IS_HTML = re.compile(r"<((html|body|p|div|br|table)\b|a\s{1,9}href)", re.IGNORECASE)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._attributes = 0

    def parse_starttag(self, i: int) -> int:
        # Python's parser takes a tag whole before it says what is in it, and one tag can hold
        # every attribute an email has room for. A long one is counted first, roughly.
        end = self.check_for_whole_start_tag(i)
        if end - i > LONG_TAG and len(self.rawdata[i:end].split()) > MAX_ATTRIBUTES:
            raise AssertionError("too many attributes")
        return super().parse_starttag(i)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._attributes += len(attrs)
        if self._attributes > MAX_ATTRIBUTES:
            raise AssertionError("too many attributes")  # as the parser says of broken HTML
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in ("br", "p", "div", "li", "tr", "blockquote", "h1", "h2", "h3"):
            self.parts.append("\n")
        if tag == "blockquote":
            self.parts.append("\n-----Original Message-----\n")  # quoted mail in HTML

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


class UnreadableError(ValueError):
    """The HTML is too broken to say what a person would see."""


def without_tags(html: str) -> str:
    """The words of HTML the parser gives up on, roughly: to show, never to act on."""
    return re.sub(r"<[^<>]*>", " ", html)


def plain_text(body: str, *, strict: bool = False) -> str:
    """The words of an email. `strict`: raise if they can't be read properly."""
    if _IS_HTML.search(body):
        parser = _Text()
        try:
            parser.feed(body)
        except AssertionError as exc:  # what Python's parser does with a broken "<!["
            if strict:
                raise UnreadableError("broken HTML") from exc
            return without_tags(body)
        return "".join(parser.parts)
    return body


SUPPRESSES = re.compile(r"\bsuppress(?:ed|ing|es)?\b")
# The list that a company keeps an address on so as not to write to it again. Being put on it is no
# deletion either, but most real deletions mention it.
_ON_THE_LIST = re.compile(r"\bsuppression\b")
# Our own letters, quoted back, say "suppressing" and "suppression", and never these.
_SUPPRESSED_IT = re.compile(r"\bsuppress(?:ed|es)?\b")
_QUOTED = re.compile(r"^[ \t]*(?:>[ \t]?)+", re.M)
# Any talk of an ID, a device or a cookie, or of the one way they can find people. By the root of
# the word, wherever it stands: "deviceID", "device_id" and "cookie-IDs" are all written.
_BY_DEVICE = re.compile(
    r"device|cookie|browser|advertis|identif|pseudonym|idfa|gaid|aaid|maid|handset|"
    r"(?<![a-z])(?:ad|ads|app|mobile|phone|user|online|digital|unique|hashed|tracking|web|client|"
    r"customer|visitor|account|profile)?[\W_]{0,3}ids?(?![a-z])|"
    r"\bonly\b[^.!?]{0,60}\b(?:find|know|look|locate|recogni[sz]e|match|search|trace|track|hold)\b|"
    r"\b(?:find|know|look|locate|recogni[sz]e|match|search|trace|track)\b[^.!?]{0,60}\bonly\b"
)
_IS_GONE = re.compile(r"\b(?:deleted|erased|removed|purged|anonymi[sz]ed|destroyed)\b")


_GONE_FROM = re.compile(rf"{_IS_GONE.pattern}|\bfrom\b|[.;!?]")
# Where all that they hold is. A list, a campaign and a "subscriber database" are only a part.
_THEIR_SYSTEMS = re.compile(
    r"\s+(?:(?:all|any|each|every|both|of|our|the|its|active|live|internal|own|customer|crm|"
    r"it|entire|whole) ){0,6}(?:systems?|records?|databases?|servers?|files)\b(?! (?:of|for)\b)"
)
# What was deleted has to be this: "removed your entry", or "you as a recipient", is no deletion.
_THE_DATA = re.compile(
    r"\b(?:data|information|details|accounts?|profiles?|records?|files?)\b"
    r"(?! (?:protection|subject))"
)
# "Removed your newsletter subscription" is about that, unless it says that all of it is gone.
_ABOUT_MARKETING = re.compile(
    r"\b(?:newsletters?|subscri\w+|mailings?|marketing|campaigns?|"
    r"promotion\w*|recipients?|lists?)\b"
)
_ALL_THEY_HAVE = re.compile(
    r"\ball (?:of )?(?:your|the) (?:personal )?(?:data|information|details|records)\b"
)
_ONTO_THE_LIST = re.compile(r"\b(?:to|on|onto|in|into) (?:[\w'-]+ ){0,5}suppression(?: lists?)?\b")


def _says_gone(sentence: str) -> bool:
    """That something was deleted, in a sentence that speaks of suppression too. Deleted from
    their systems, or with no word on where from: taken off anything else isn't a deletion."""
    about = _ONTO_THE_LIST.sub(" ", sentence)
    if not _THE_DATA.search(about):
        return False
    if _ABOUT_MARKETING.search(about) and not _ALL_THEY_HAVE.search(about):
        return False
    gone = False
    for found in _GONE_FROM.finditer(sentence):
        if found.group() == "from":
            if gone and _THEIR_SYSTEMS.match(sentence, found.end()):
                return True
            gone = False
        elif found.group() in ".;!?":
            if gone:
                return True
        else:
            gone = True
    return gone


def says_gone(quote: str) -> bool:
    """Whether the sentence an answer was settled on says, by itself, that the data is gone."""
    return _says_gone(quote.lower()) and not SUPPRESSES.search(quote.lower())


def kind_kept(kind: str, confident: bool, quote: str) -> tuple[str, bool]:
    """How a reading kept by an earlier version counts now. Up to 0.5.3 "suppressed" was read as
    "deleted"."""
    said = quote.lower()
    surely_gone = confident and _says_gone(said)
    only_listed = _ON_THE_LIST.search(said) and not _says_gone(said)
    if kind == REMOVED and ((SUPPRESSES.search(said) and not surely_gone) or only_listed):
        return SUPPRESSED, False
    return kind, confident


def own_words(body: str, *, strict: bool = False) -> str:
    """The reply without the quoted letter underneath it."""
    return split_quote(body, strict=strict)[0]


def split_quote(body: str, *, strict: bool = False) -> tuple[str, str]:
    """The reply's own words, and everything from the line where quoted text starts."""
    kept = []
    lines = plain_text(body, strict=strict).splitlines()
    below = len(lines)
    for i, line in enumerate(lines):
        if line.lstrip().lower().startswith("from:"):
            fields = {s.partition(":")[0].strip().lower() for s in lines[i + 1 : i + 4] if ":" in s}
            if fields & {"sent", "date"} and fields & {"to", "subject"}:
                below = i
                break
        if any(start.search(line) for start in QUOTE_STARTS):
            below = i
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept), "\n".join(lines[below:])


def _tags(text: str) -> frozenset[str]:
    return frozenset(text.split())


_BLOCKS = _tags(
    "address article aside blockquote body br button caption center dd details div dl dt "
    "fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 header hr li main nav ol option p "
    "pre section select summary table tbody td textarea tfoot th thead tr ul"
)
_EMPTY = _tags("area base br col hr img input link meta param source track wbr")
_IN_A_HEAD = _tags("title style script meta link base noscript")
_ELSEWHERE = _tags("iframe frame frameset object embed applet template canvas")
# Every repeat in these is bounded: a style is as long as its sender likes.
_NONE = r"0(?![.\d]{0,9}[1-9])"
_HIDING = re.compile(
    rf"display:none|visibility:(?:hidden|collapse)|(?:opacity|zoom|font-size):{_NONE}|"
    r"font-size:[0-3]?(?:\.\d{1,9})?(?:px|pt)|mso-hide:|"
    rf"(?<![a-z-])(?:max-|line-)?(?:height|width):(?:{_NONE}|1(?:\.\d{{1,9}})?(?:px|pt))|"
    r"(?:left|top|right|bottom|text-indent):-(?:\d{3}|\d{2}(?:em|rem|%|vw|vh))|"
    r"(?<![a-z-])(?:clip|clip-path|transform):(?!none|auto)|"
    r"(?<![a-z-])content:[\"'](?=[^\"']{0,200}\w)|"
    r"(?<!-)color:(?:transparent|rgba\([\d.%]{1,9},[\d.%]{1,9},[\d.%]{1,9},0(?:\.0{0,9})?\))"
)
_LIGHT = (
    r"(?:white|snow|ivory|#f{3}(?![0-9a-f])|#(?:f[0-9a-f]){3}|"
    r"rgba?\((?:2[45]\d,){2}2[45]\d|hsla?\([^,)]{1,9},[^,)]{1,9},(?:9[5-9]|100)%)"
)
_LIGHT_WORDS = re.compile(rf"(?<![a-z-])color:{_LIGHT}")
_BACKGROUND = re.compile(r"background(?:-color|-image)?:([^;]{1,200})")
_IS_LIGHT = re.compile(_LIGHT)


class _Page(HTMLParser):
    """Everything a person would see of an HTML email, line by line, quoted lines with a ">".
    `odd`: something in it can't be told to be seen or not, so nobody but the person reads it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[str] = [""]
        self.odd = False
        self._open: list[tuple[str, bool, bool]] = []  # the tag, hidden, on a dark colour
        self._how_many: Counter[str] = Counter()  # of each tag, open now
        self._hiding: set[str] = set()  # names that a style sheet hides
        self._called: set[str] = set()  # names met so far
        self._deep = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.odd:
            return  # nothing more can change that, and the rest may be made to take long
        said = {name: value or "" for name, value in attrs}
        if self._how_many["head"] and tag not in _IN_A_HEAD:
            self.odd = True  # it was never closed, or closed late: what is shown is a guess
        self.odd = self.odd or tag in _ELSEWHERE
        if tag in _BLOCKS:
            self._line()
        hidden, coloured = self._open[-1][1:] if self._open else (False, False)
        style = "".join(said.get("style", "").lower().split())
        called = {f".{name}" for name in said.get("class", "").lower().split()}
        called.add("#" + said.get("id", "").strip().lower())
        self._called |= {tag, *called}
        for colour in (*_BACKGROUND.findall(style), said.get("bgcolor", "").strip().lower()):
            if colour and not colour.startswith(("none", "transparent", "inherit", "initial")):
                coloured = not _IS_LIGHT.match(colour)
        hidden = (
            hidden
            or "hidden" in said
            or said.get("aria-hidden", "").strip().lower() == "true"
            or "\\" in style
            or "/*" in style  # words may be hidden by what stands round a comment
            or _HIDING.search(style) is not None
            or not self._hiding.isdisjoint({tag, *called})
            or (
                not coloured
                and (
                    _LIGHT_WORDS.search(style) is not None
                    or _IS_LIGHT.match(said.get("color", "").strip().lower()) is not None
                )
            )
        )
        if tag == "input" and said.get("type", "").strip().lower() != "hidden":
            self._say(f"\n{said.get('value', '')}\n{said.get('placeholder', '')}\n", hidden)
        if tag not in _EMPTY:
            self._open.append((tag, hidden, coloured))
            self._how_many[tag] += 1
            self.odd = self.odd or len(self._open) > 500
        if tag == "blockquote":
            self._deep += 1
            self._line()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)  # "<p/>" opens a paragraph, whatever it looks like

    def handle_endtag(self, tag: str) -> None:
        if self.odd:
            return
        if tag in _BLOCKS:
            self._line()
        while self._how_many[tag]:
            closed = self._open.pop()[0]
            self._how_many[closed] -= 1
            self._deep -= closed == "blockquote"
            if closed == tag:
                break
        if tag == "blockquote":
            self._line()

    def _line(self) -> None:
        if self.lines[-1] or len(self.lines) < 2:
            self.lines.append("> " if self._deep else "")
        else:
            self.lines[-1] = "> " if self._deep else ""

    def _say(self, words: str, hidden: bool) -> None:
        if hidden:
            self.odd = self.odd or bool(understood.seen(words))
            return
        first, *others = words.split("\n")
        self.lines[-1] += first
        for line in others:
            self.lines.append(("> " if self._deep else "") + line)

    def handle_data(self, data: str) -> None:
        inside = self._open[-1][0] if self._open else ""
        if inside == "style":
            hides = _hidden_by(data)
            self._hiding |= hides
            # It counts for what stands above it too.
            self.odd = self.odd or not hides.isdisjoint(self._called)
        elif inside in ("script", "title"):
            return
        elif self._how_many["head"]:
            self.odd = self.odd or bool(understood.seen(data))
        else:
            self._say(data, bool(self._open) and self._open[-1][1])

    def handle_comment(self, data: str) -> None:
        # "<!--[if mso]> ... <![endif]-->" is shown by Outlook, and by nothing else.
        if data.lstrip().lower().startswith("[if"):
            inside = _Page()
            inside.feed(_without_settings(data[data.find(">") + 1 :]))
            self.odd = self.odd or inside.odd or bool(understood.seen("".join(inside.lines)))

    def unknown_decl(self, data: str) -> None:
        self.odd = self.odd or not data.strip().lower().startswith(("if", "endif"))


def _without_settings(words: str) -> str:
    """Without the "<xml>" and "<style>" that mail programs keep their settings in. One look at
    each: a pattern would look for the end again from every beginning."""
    for tag in ("xml", "style"):
        kept: list[str] = []
        rest = words
        while (start := rest.lower().find(f"<{tag}")) >= 0:
            end = rest.lower().find(f"</{tag}>", start)
            if end < 0 or len(kept) > 20:
                break  # what is left is read as words
            kept.append(rest[:start])
            rest = rest[end + len(tag) + 3 :]
        words = " ".join((*kept, rest))
    return words


def _hidden_by(sheet: str) -> frozenset[str]:
    """The tags, classes and ids that a style sheet hides somewhere, on any screen."""
    found: set[str] = set()
    for rule in sheet.lower().split("}"):
        named, _, style = rule.rpartition("{")
        if _HIDING.search("".join(style.split())):
            for one in named.rpartition("{")[2].split(","):
                last = one.split()[-1] if one.split() else ""
                found.update(re.findall(r"[.#]?[a-z_][\w-]*", last.partition(":")[0]))
    return frozenset(found)


_TO_FILL_IN = _tags("form input textarea select button datalist output meter progress")


# Another page, or a program's own drawing: nobody here can say what is on it.
_HOLDS_ANYTHING = _tags("script iframe object embed applet frame")
_SETTINGS = ("viewport", "generator", "format-detection", "color-scheme", "robots")


def _writes_words(style: str) -> bool:
    """Whether a style may put words of its own on the page, which no one reads here."""
    first, *rest = style.lower().split("/*")
    bare = "".join("".join([first, *(part.partition("*/")[2] for part in rest)]).split())
    return "content:" in bare or "\\" in bare


class _AllOfIt(_Page):
    """Every word of an HTML email, hidden or not, for a receipt. What is hidden stands on a line
    of its own, and has to be as harmless as the rest. `name`: the company's."""

    def __init__(self, name: re.Pattern[str] | None = None) -> None:
        super().__init__()
        self._name = name

    def _say(self, words: str, hidden: bool) -> None:
        super()._say(f"\n\n{words}\n\n" if hidden else words, False)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        said = {name: value or "" for name, value in attrs}
        # A form is there to be filled in, and a style can write words of its own.
        # Of two titles nobody knows which is shown, and a script may hold anything.
        self.odd = self.odd or len(said) < len(attrs) or tag in _HOLDS_ANYTHING
        # What stands in for a picture, or a part of one: "Phone us" is no picture's name.
        alt = label = said.get("alt", "")
        alt = " ".join((self._name.sub("", alt) if self._name else alt).lower().split())
        self.odd = self.odd or not _PLAIN_PICTURE.fullmatch(alt)
        # One to click on is a button, and what is drawn on it may be "Upload your passport".
        button = tag == "area" or (tag == "img" and self._how_many["a"] > 0)
        self.odd = self.odd or (button and (not label.strip() or alt in _ANY_PICTURE))
        if tag == "meta" and "http-equiv" not in said and said.get("name") not in _SETTINGS:
            self._say(said.get("content", ""), True)
        self.odd = self.odd or tag in _TO_FILL_IN or _writes_words(said.get("style", ""))
        for name in ("title", "aria-label", "aria-description", "placeholder", "summary", "label"):
            if said.get(name):
                self._say(said[name], True)

    def handle_data(self, data: str) -> None:
        inside = self._open[-1][0] if self._open else ""
        if inside == "style":
            self.odd = self.odd or _writes_words(data)
        elif inside != "script":
            self._say(data, bool(self._how_many["head"]) or bool(self._open and self._open[-1][1]))

    def handle_comment(self, data: str) -> None:
        if data.lstrip().lower().startswith("[if"):
            inside = _AllOfIt(self._name)
            inside.feed(_without_settings(data[data.find(">") + 1 :]))
            self.odd = self.odd or inside.odd
            self._say("\n".join(inside.lines), True)
        else:
            self._say(data, True)


def _seen(
    body: str, *, everything: bool = False, name: re.Pattern[str] | None = None
) -> str | None:
    """The words a person would see, quoted lines marked, or None if nobody can say.
    `everything`: and those they wouldn't. `name`: the company's."""
    if not _IS_HTML.search(body):
        return body
    page = _AllOfIt(name) if everything else _Page()
    page.feed(body)
    if "<" in page.rawdata:  # a tag, or a comment, that never ends
        return None
    page.close()
    return None if page.odd else "\n".join(page.lines)


# Struck out, a sentence says the opposite, or nothing: nobody can tell which from its words.
_STRUCK_OUT = re.compile(r"<(?:s|del|strike)[\s>]|line-through", re.IGNORECASE)
_PICTURES = re.compile(
    r"(?:logos?|images?|picture|photo|icons?|banner|header|footer|signature|our|the|of|facebook|"
    r"twitter|x|linkedin|instagram|youtube|tiktok|whatsapp|website|email|phone|follow|us|on)[.,]?",
    re.IGNORECASE,
)


_PLAIN_PICTURE = re.compile(
    r"(?:(?:company |our |the )?logo|image|picture|banner|icon|(?:facebook|twitter|x|linkedin|"
    r"instagram|youtube|tiktok)(?: (?:logo|icon))?)?"
)


_ANY_PICTURE = ("image", "picture", "banner", "icon")


class _Pictures(HTMLParser):
    """What the pictures of an email say in place of themselves."""

    def __init__(self) -> None:
        super().__init__()
        self.said: list[str] = []  # in words that aren't all a picture's

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        shown = tag in ("img", "area")
        words = " ".join((dict(attrs).get("alt") or "").split()) if shown else ""
        if len(words) > 200 or not all(_PICTURES.fullmatch(w) for w in words.split()):
            self.said.append(words)

    def handle_comment(self, data: str) -> None:
        if data.lstrip().lower().startswith("[if"):  # Outlook shows what is in it
            inside = _Pictures()
            inside.feed(data[data.find(">") + 1 :])
            self.said += inside.said


def _answers(
    subject: str,
    body: str,
    headers: Message | None,
    company: str,
    own_details: Iterable[str],
    letters: Callable[[], str] | None,
    receipt: bool = False,
    device: bool = False,
) -> dict[str, str]:
    """What the reply plainly says, with its subject, its pictures, its buttons and all that
    stands between and below the quoted lines read as well: nothing, unless every one of those is
    understood, and nothing in it is hidden. `receipt`: whether it is only a receipt. `device`:
    the same, for one that says too that they can only find people by a device ID."""
    if _STRUCK_OUT.search(body):
        return {}
    ours = letters() if letters else ""
    own_details = tuple(own_details)
    name = understood.company_name(headers, company)
    seen = _seen(body, everything=receipt, name=name)
    text = (
        None
        if seen is None
        else understood.their_words(
            seen,
            ours,
            receipt=receipt,
            own=own_details,
            name=name,
        )
    )
    if text is None:
        return {}
    pictures = _Pictures()
    if "<img" in body.lower() or "<area" in body.lower():
        pictures.feed(body)
    if not all(names.is_signature(name.sub("", p) if name else p) for p in pictures.said):
        return {}
    plain = dict(
        understood.answers(text, headers, company, own_details, receipt=receipt, device=device)
    )
    subject_is_plain = understood.receipt_subject if receipt else understood.subject_says_nothing
    if not plain or not subject_is_plain(subject, headers, company, own_details, ours):
        return {}
    return plain


def _normalise(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u00a0", " ")
    return re.sub(r"[ \t]+", " ", text.lower())


def _close_gaps(text: str) -> str:
    """Long gaps made short. A line that isn't there takes no time to read."""

    def shorter(gap: re.Match[str]) -> str:
        if "\n\n" in gap.group():
            return "\n\n"
        lines = gap.group().count("\n")
        return " " if not lines else "\n" if lines == 1 else "\n \n"

    return re.sub(r"\s{12,}", shorter, text)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n{2,}|\n(?=[-*•]\s)", text) if s.strip()]


def _spelled_out(text: str) -> str:
    """ "we'll" as "we will", "isn't" as "is not". Used only beside the original wording, and
    only where a match makes a reading less sure: it must never make one surer."""
    for pattern, words in CONTRACTIONS:
        text = pattern.sub(words, text)
    return text


def _more_than_received(words: str) -> bool:
    """The reply asks the person for something, or says the request won't be dealt with, is
    closed, or belongs somewhere else."""
    pieces = [_flat(piece) for s in _sentences(words) for piece in (s, *NEW_LINE.split(s))]
    said = dict.fromkeys(version for p in pieces for version in (p, _spelled_out(p)))
    if any(_hides_something(sentence) for sentence in said):
        return True
    whole = _spelled_out(_flat(words))
    return bool(NOT_READ.search(whole)) and not DO_NOT_REPLY.search(whole)


def _flat(text: str) -> str:
    return " ".join(_normalise(text).split())


def _hides_something(sentence: str) -> bool:
    """Whether a sentence asks, refuses, closes or sends the person elsewhere.

    The only excuse is a plain courtesy in the same sentence ("if you have any questions,
    please contact us"). Narrower excuses were tried and taken out again: a reason to get in
    touch ("for more information...", "if you do not hear from us...", "to view your
    request..."), what they will do themselves ("before we process your request we will check
    our records"), "nothing you have to do", and offices shut for a holiday. Five reviews each
    found a real ask or refusal that one of them let through, so those replies are shown."""
    if WONT_DEAL.search(sentence) or ASKS.search(NOT_YOU_NEED_TO.sub("", sentence)):
        return True
    courtesy = COURTESY.search(sentence)
    asked = ASKS_AFTER_COURTESY.search(sentence)
    if asked and not (courtesy and courtesy.start() < asked.start()):
        return True
    return bool(ASKS_CONTACT.search(sentence)) and not courtesy


def _controllers(words: str) -> tuple[str, ...]:
    """The addresses given as the controller's own, by the narrow rule at NAMES_CONTROLLER."""
    if SEVERAL_CONTROLLERS.search(_flat(words)):
        return ()
    found: list[str] = []
    for sentence in _sentences(words.replace("\u2019", "'").replace("\u00a0", " ")):
        if NOT_ABOUT_THE_CONTROLLER.search(sentence.lower()):
            continue
        for line in sentence.splitlines():
            for match in (m for rule in NAMES_CONTROLLER for m in rule.finditer(line)):
                address = match["address"].lower()
                local, domain = address.rsplit("@", 1)
                if not (
                    HELP_DESK.search(match["name"] or "")
                    or ANOTHER_NAMED.search(line[match.end() :])
                    or NO_REPLY.search(local)
                    or PUBLIC_MAIL.fullmatch(domain)
                    or HELP_DESK_MAILBOX.search(local)
                    or HELP_DESK_HOST.search(domain)
                    or registrable(domain) != domain
                ):
                    found.append(address)
    return tuple(dict.fromkeys(found))


def list_only(sentence: str) -> bool:
    """ "We have removed you from our mailing list": removal from a list, with no word of data
    being deleted in the same sentence ("but have not deleted your data" is no such word)."""
    if not MARKETING_LIST.search(sentence):
        return False
    return not any(not _negated(sentence, m.start()) for m in ERASED.finditer(sentence))


def _says_what_they_have(flat: str) -> bool:
    """Outside the marketing sentence itself, the reply speaks of what the company has, had
    or has left."""
    return bool(WHAT_THEY_HAVE.search(MARKETING_LIST.sub(" ", flat)))


def _kept(sentence: str) -> bool:
    """The sentence says something is kept, and doesn't say that nothing is."""
    return any(
        not NOT_KEPT.search(sentence[max(0, m.start() - 40) : m.start()])
        for m in KEPT.finditer(sentence)
    )


def _unfinished(sentences: list[str], erasures: list[str]) -> bool:
    """A reply that seems to say "deleted" only promises it, asks about it, denies it, or means
    part of the data. `erasures`: the sentences that seem to say it. Lines may wrap anywhere, so
    each sentence is read as one line."""
    for sentence in map(_flat, sentences):
        if NOT_FINISHED.search(sentence) or NOT_FINISHED.search(_spelled_out(sentence)):
            return True
    said = [s for s in erasures if not ASKED.search(s)]
    if erasures and not said:
        return True
    # Not "no longer hold your data" or "on our do-not-contact list", which say it otherwise.
    return (
        bool(said)
        and all(REQUEST_DONE.search(s) for s in said)
        and not any(DELETION_NAMED.search(s) for s in said)
    )


def _plainly_nothing(sentence: str) -> bool:
    """The sentence says that nothing at all is held, as a fact."""
    flat = _flat(sentence)
    return (
        _settles(NO_DATA, sentence)
        and not CONDITIONAL.search(sentence)
        and not ASKED.search(flat)
        and bool(NONE_HELD.search(flat))
        and not HELD_IN_PART.search(flat)
        and not re.search(r"\bplease (do not|don't)\b", flat)  # "please do not send any data held"
        and not NOT_FINISHED.search(flat)
    )


def _settles(kind: str, sentence: str) -> bool:
    return any(r.kind == kind and r.weight >= STRONG and _matches(r, sentence) for r in RULES)


def _plain_refusal(sentences: list[str], known: dict[str, list[Rule]]) -> bool:
    """Whether a sentence plainly refuses this request, as fact, and nothing in the reply says it
    was met. Without one, a "refused" reading is never sure: a formal complaint goes for a sure
    one, and must not go for talk of refusing. It only ever makes a reading less sure."""
    if any(_settles(REMOVED, s) or _settles(NO_DATA, s) for s in known):
        return False
    for i, sentence in enumerate(sentences):
        rules = [r for r in known[sentence] if r.kind == REFUSED]
        if not rules or sentence.endswith(":") or LIST_MARK.search(sentence):
            continue
        # The full stop in "1. ..." splits off the number as a sentence.
        if i and NUMBER_ALONE.search(sentences[i - 1]):
            continue
        words = _flat(sentence)
        if GENERAL_REFUSAL.search(words):
            continue
        for version in (words, _spelled_out(words)):
            # A refusal can supply its own negative, as in "not able to erase".
            rest = NO_ACTION.sub(" ", version)
            for rule in rules:
                rest = rule.pattern.sub(" ", rest)
            if REFUSAL_DOUBT.search(rest):
                break
        else:
            return True
    return False


def _negated(sentence: str, start: int) -> bool:
    return bool(NEGATION.search(sentence[max(0, start - 30) : start]))


def _matches(rule: Rule, sentence: str) -> bool:
    return any(
        not rule.negatable or not _negated(sentence, match.start())
        for match in rule.pattern.finditer(sentence)
    )


def links_in(words: str) -> list[str]:
    """The web addresses written out in a text, without the full stop of a sentence they end."""
    return [url.rstrip(".,;:!?*'") for url in URL_RE.findall(words)]


def classify(
    subject: str,
    body: str,
    headers: Message | None = None,
    links: Iterable[str] = (),
    company: str = "",
    own_details: Iterable[str] = (),
    letters: Callable[[], str] | None = None,
) -> Classification:
    """Raises `UnreadableError` for an email whose words can't be made out. `links`: those of an
    email with no address written out in its text, for when it asks for a click on one.
    `company`: the name on the case, for a reply that speaks of the company by it.
    `own_details`: the person's names and email addresses. `letters`: gives the words of our own
    letters, to know them when they're quoted back."""
    whole = len(body)
    body = body[:MAX_HTML]
    if body.count("<") > MAX_TAGS:
        body = "<".join(body.split("<", MAX_TAGS)[:MAX_TAGS])
    own, _below = split_quote(body, strict=True)
    words = _close_gaps(own)
    cut = len(body) < whole or len(words) > MAX_WORDS
    words = words[:MAX_WORDS]
    text = _normalise(words)
    urls = tuple(dict.fromkeys(links_in(words)))
    auto = AUTO_SUBJECT.search(subject or "") is not None
    if headers is not None:
        # As they arrived: having Python make sense of them can take it a while.
        for name, value in headers.raw_items():
            auto = auto or (
                (
                    name.lower() == "auto-submitted"
                    and str(value).strip().lower().startswith("auto-")
                )
                or (name.lower() == "x-autoreply" and bool(str(value).strip()))
            )
    scores: dict[str, float] = {}
    best: dict[str, tuple[float, str]] = {}
    sentences = _sentences(text)
    if len(sentences) > MAX_SENTENCES or any(len(s) > MAX_SENTENCE for s in sentences):
        cut, sentences = True, [s[:MAX_SENTENCE] for s in sentences[:MAX_SENTENCES]]
    erasures: list[str] = []  # the sentences that say something was deleted or removed
    extensions: list[str] = []  # the sentences that speak of an extension
    # Once for each sentence, however often the email says it.
    known = {s: [rule for rule in RULES if _matches(rule, s)] for s in dict.fromkeys(sentences)}
    # Only set aside device instructions if another sentence gives a definite search result.
    separate_result = any(
        not DEVICE.search(s)
        and not CONDITIONAL.search(s)
        and any(r.kind == NO_DATA and r.weight >= STRONG for r in known[s])
        for s in known
    )
    flat = " ".join(text.split())
    for sentence in sentences:
        device_note = separate_result and DEVICE.search(sentence)
        conditional = CONDITIONAL.search(sentence)
        choices = CHOICES.search(sentence)
        if choices:
            scores[OPT_OUT_ONLY] = STRONG
            best[OPT_OUT_ONLY] = (STRONG, sentence)
        started = STARTED.search(sentence)
        if (
            started
            and not _negated(sentence, started.start())
            and COMMITTED.search(flat)
            and not CONDITIONAL.search(text)
        ):
            scores[REMOVED] = STRONG
            best[REMOVED] = (STRONG, sentence)
        for rule in known[sentence]:
            if rule.kind == ACKNOWLEDGED and conditional and "submitted" in sentence:
                continue
            if choices and rule.kind == FORM_REQUIRED:
                continue
            if device_note and rule.kind in (FORM_REQUIRED, ID_REQUESTED, CANT_IDENTIFY):
                continue
            if rule.kind in (REMOVED, NO_DATA) and conditional:
                continue
            if rule.kind == REMOVED and rule.weight >= STRONG:
                erasures.append(sentence)
            if rule.kind == EXTENDED:
                extensions.append(sentence)
            scores[rule.kind] = scores.get(rule.kind, 0.0) + rule.weight
            if rule.weight > best.get(rule.kind, (0.0, ""))[0]:
                best[rule.kind] = (rule.weight, sentence)
    kind, confident = _decide(scores, auto)
    plain: dict[str, str] = {}
    listed = True
    if not cut and (kind in ANSWERED or not _strong(scores)):
        # What the whole reply plainly says, if every sentence in it is understood.
        plain = _answers(subject or "", body, headers, company, own_details, letters)
        if not _strong(scores) and (
            understood.DELETED in plain or understood.NOTHING_HELD in plain
        ):
            # An answer in words no rule above has: it still has to pass every check below.
            kind = REMOVED if understood.DELETED in plain else NO_DATA
            confident, listed = True, False
            sentence = plain[ANSWERED[kind]].lower()
            scores[kind] = STRONG
            best[kind] = (STRONG, sentence)
            if kind == REMOVED:
                erasures.append(sentence)
    if kind in ANSWERED and ANSWERED[kind] not in plain:
        # The rules above know the words of an answer. It settles a case only if nothing else in
        # the reply, down to the last sentence, is unknown.
        confident = False
    if kind == CANT_IDENTIFY and confident:
        # It puts an end to the case, so nothing in it may be unknown: they may want more.
        confident = not cut and understood.only_by_device(
            _answers(
                subject or "",
                body,
                headers,
                company,
                own_details,
                letters,
                receipt=True,
                device=True,
            )
        )
    # Everything from here on only ever makes it less sure.
    if kind in (NO_DATA, REMOVED) and re.search(
        r"\b(send (us )?(your )?id|need more information|about (our )?employees|"
        r"your marketing data|if you confirm|once you confirm)\b",
        text,
    ):
        confident = False
    if kind in SETTLES and (DOUBT.search(text) or any(_kept(_flat(s)) for s in known)):
        confident = False
    if confident and kind == REMOVED and _unfinished(list(known), erasures):
        confident = False  # promised, asked about, denied, or done in part
    if kind == NO_DATA and listed and not any(_plainly_nothing(s) for s in known):
        confident = False
    if kind in (REMOVED, NO_DATA) and (STILL_LOOKING.search(flat) or DOUBT.search(flat)):
        confident = False
    if kind in SETTLES and any(ECHO.search(s) for s in known):
        # Our request said back to us isn't an answer; one in a sentence of its own still is.
        said = [s for s in known if _settles(kind, s)]
        if all(ECHO.search(s) for s in said):
            confident = False
    # Both ways of writing it: these only ever make a reading less sure.
    either = f"{text}\n\n{_spelled_out(text)}"
    if kind == EXTENDED and (
        WITHIN_THE_MONTH.search(either) or all(POSSIBLE_EXTENSION.search(s) for s in extensions)
    ):
        confident = False  # only said to be possible, or they still mean to answer in the month
    if kind == PROCESSOR and NOT_PROCESSOR.search(text):
        confident = False  # "we are not acting as a processor here"
    if kind == REFUSED and (NOT_REFUSED.search(either) or not _plain_refusal(sentences, known)):
        confident = False
    if kind == REFUSED and (CANT_IDENTIFY in scores or _BY_DEVICE.search(either)):
        confident = False  # "we can't: we only know people by a device ID" is no refusal
    if kind == ID_REQUESTED and NO_ID_WANTED.search(either):
        confident = False
    if kind == REMOVED and erasures and all(list_only(sentence) for sentence in erasures):
        confident = False  # off a mailing list, and nothing else: that isn't erasure
    if kind == VERIFY_LINK:
        urls = tuple(dict.fromkeys(links)) or urls
    if kind == VERIFY_LINK and not urls:
        confident = False  # "click the link below", and no link: a person looks
    if kind in (ACKNOWLEDGED, AUTO_REPLY) and not cut and _more_than_received(words):
        confident = False  # never filed away as nothing to do: a person reads it
    if kind in (ACKNOWLEDGED, AUTO_REPLY) and confident:
        # Nor for what the rules above don't know: "Confirm your account number", "Enter your
        # PIN". It is filed only if every sentence in it is known to ask for nothing.
        confident = not cut and bool(
            _answers(subject or "", body, headers, company, own_details, letters, receipt=True)
        )
    if kind == REMOVED and best.get(REMOVED, (0.0, ""))[0] < STRONG:
        confident = False  # only "unsubscribed" or "no more marketing": not an erasure
    if cut:
        confident = False  # whatever it says next, a person reads it
    if kind == REMOVED and (not confident or understood.SUPPRESSED in plain):
        # "Suppressed" may mean kept, out of use. Unless the whole reply plainly says "deleted",
        # and nothing in it says "suppressed" and no more, it is never called a deletion.
        said = [s for s in known if SUPPRESSES.search(s)]
        gone = any(_says_gone(s) for s in erasures) and not _unfinished(list(known), erasures)
        if not said and not gone:
            said = [s for s in known if _ON_THE_LIST.search(s)]
        if not said:
            # In the subject, or on lines set in like a quote, which may be theirs.
            everywhere = plain_text(body, strict=True)[:MAX_WORDS]
            around = _sentences(
                _normalise(f"{(subject or '')[:MAX_SENTENCE]}.\n\n{_QUOTED.sub('', everywhere)}")
            )
            said = [s[:MAX_SENTENCE] for s in around if _SUPPRESSED_IT.search(s)]
        if said:
            kind, confident = SUPPRESSED, False
            best[kind] = (STRONG, said[0])
            scores[kind] = STRONG
    quote = best.get(kind, (0.0, ""))[1]
    documents = DOCUMENTS.search(text) is not None
    # "Thank you for providing your number with the country code" isn't a request for it.
    phone_format = any(
        not PHONE_GIVEN.search(_sentence_up_to(text, found.start(), found.end()))
        for found in PHONE_FORMAT.finditer(text)
    )
    mentioned = EMAIL_RE.findall(words) + WEB_NAME.findall(words)
    addresses = tuple(dict.fromkeys(a.lower() for a in mentioned))
    return Classification(
        kind,
        confident,
        _tidy(quote, words),
        scores,
        urls,
        documents,
        phone_format,
        addresses,
        _controllers(words),
        expects_link=kind == ACKNOWLEDGED and bool(EXPECTED.search(flat)),
        cut=cut,
        marketing_only=kind == REMOVED
        and not cut
        and all(list_only(sentence) for sentence in erasures)
        and (bool(erasures) or best.get(REMOVED, (0.0, ""))[0] < STRONG)
        # Nothing else in the reply is about the data, whatever it says: deleted in other
        # words, begun, refused, not yet, finished. All of that is for the person to read.
        and not ABOUT_THE_DATA.search(MARKETING_LIST.sub(" ", flat))
        and not WHERE_DATA_IS.search(flat)
        and not _says_what_they_have(flat),
    )


def _strong(scores: dict[str, float]) -> set[str]:
    return {k for k, v in scores.items() if v >= STRONG and k not in (ACKNOWLEDGED, AUTO_REPLY)}


def _decide(scores: dict[str, float], auto: bool) -> tuple[str, bool]:
    strong = _strong(scores)
    if SENDER_ONLY in strong:
        strong -= {NO_DATA, ID_REQUESTED, CANT_IDENTIFY}
    # Pairs where one meaning explains the other.
    if FORM_REQUIRED in strong:
        strong.discard(REFUSED)  # "we can't accept requests by email" is a pointer, not a refusal
    if NO_DATA in strong:
        strong.discard(REMOVED)  # "we hold nothing, and we've added you to our suppression list"
        strong.discard(REFUSED)  # "unable to delete, as we hold nothing"
    if ID_REQUESTED in strong:
        strong.discard(INFO_REQUESTED)
    if NO_DATA in strong:
        strong.discard(CANT_IDENTIFY)  # "we searched and found nothing": that's the answer
        strong.discard(PROCESSOR)  # "nothing as a controller; as a processor, ask the app"
    if CANT_IDENTIFY in strong:
        # "Without your advertising ID we're unable to act" isn't a refusal, a form or a request
        # for your details: they can't find anyone by name and email.
        strong -= {REFUSED, FORM_REQUIRED, INFO_REQUESTED}
    if PROCESSOR in strong:
        strong -= {REFUSED, INFO_REQUESTED}  # "we can't act: contact the controller"
    if RELATIONSHIP in strong:
        strong.discard(INFO_REQUESTED)
    if EXTENDED in strong and REMOVED not in strong:
        strong.discard(ID_REQUESTED)  # rarely both; the extension is the news
    if len(strong) == 1:
        return strong.pop(), True
    if strong:
        # Mixed message ("deleted X, but need ID for Y"): the part still outstanding is the
        # best guess, and a person checks it.
        return min(strong, key=OUTSTANDING_FIRST.index), False
    if scores.get(AUTO_REPLY, 0) >= STRONG:
        return AUTO_REPLY, True
    if scores.get(ACKNOWLEDGED, 0) >= STRONG or (auto and scores.get(ACKNOWLEDGED, 0) > 0):
        weak = {k: v for k, v in scores.items() if k not in (ACKNOWLEDGED, AUTO_REPLY) and v >= 1}
        return ACKNOWLEDGED, not weak
    if auto:
        return AUTO_REPLY, True
    if scores:
        top = max(scores, key=lambda k: scores[k])
        if top not in (ACKNOWLEDGED, AUTO_REPLY):
            return top, False
    return UNKNOWN, False


def _tidy(quote: str, original: str) -> str:
    """The deciding sentence as the company wrote it, not lower-cased, and not too long."""
    if not quote:
        return ""
    flat = re.sub(r"\s+", " ", original)
    probe = re.sub(r"\s+", " ", quote)[:40]
    index = _normalise(flat).find(probe)
    text = flat[index : index + len(quote)] if index >= 0 else quote
    text = text.strip()
    return text if len(text) <= 220 else text[:217].rstrip() + "..."
