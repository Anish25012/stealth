"""Whether a reply is understood to the last sentence.

"We have deleted your data" closes a case by itself, so what stands beside it matters as much:
"some of it", "except your invoices", "correction: we have not". A list of bad wordings can't be
complete, so this is the other way round. A reply settles a case only if every sentence in it is
one of these two kinds:

- a plain statement of the finished thing, about all of the person's data (`_CLAUSES`); or
- one known to be harmless: a greeting, thanks, a reference, a sign-off, how to get in touch, a
  confidentiality footer (`_HARMLESS`).

Every pattern is matched against a WHOLE sentence and has no free words in it, so nothing can
hide inside one. (Names and footers can't be listed: their shape and their vocabulary are limited
instead.) Anything else, in any language, leaves the reading unsure and a person reads the
reply. When adding a wording, ask what else would fit it: a refusal or a condition never may.

How a wording is built: a strict core (who did what to ALL the data, finished), then only words
from closed lists: how thoroughly, where from, when. A part named instead of the whole ("our live
systems", "our platform", "your account") is on none of them, and `tests/test_whole_reply.py` has
each wording beside itself with a word changed.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from email.message import Message
from email.utils import parsedate_to_datetime

from stealth.core import clock
from stealth.custom.email_extract import registrable
from stealth.inbox import names

DELETED = "deleted"
NOTHING_HELD = "nothing held"
# "Suppressed" and no more: kept so as to be left alone, which not every company means by it. It
# counts only where the older rules (`classifier.RULES`) know the wording as an answer too, and
# there it settles as removed (decided).
SUPPRESSED = "suppressed"
RECEIPT = "receipt"  # "we have received your request", and no more
# What a reply that can find people only by a device ID is made of (`only_by_device`).
NO_NAMES = "no names kept"  # "we don't hold names or emails", which alone says nothing more
WANTS_DEVICE = "a device ID is wanted"
ASKS_FOR_DEVICE = "a device ID is asked for"  # "please send us it": the person may answer that
CANT_WITHOUT_IT = "nothing without it"  # and only another sentence says what "it" is
CANT_WITHOUT = "nothing without a device ID"

MAX_SENTENCE = 700  # longer than any plain answer
MAX_SAME = 12  # times one word, or one mark, may stand in a sentence
MAX_SECONDS = 0.4  # then the rest is left to the person
MAX_LINES = 60  # in one paragraph
JUST_GONE = timedelta(days=31)  # how long ago "on 3 December" may be
MAX_WRAPPED = 24  # lines one sentence may run over


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# The pieces. A sentence is matched in lower case, on one line, with "we've" and the like spelled
# out, the company's own name as "@co", an email address as "@mail" and a web address as "@url".
_CO = r"@co(?:,? (?:ltd|limited|plc|inc|llc|llp|gmbh))?\.?"
_WE = rf"(?:we|i|{_CO})"
_US = rf"(?:us|our (?:company|organisation|organization|business)|{_CO})"
_OUR = rf"(?:our|{_CO}'s?)"
_HAVE = r"(?:have|has)"
_NOW = (
    r"(?:(?:now|also|already|since|today|just|finally|permanently|successfully|fully|completely|"
    r"entirely|thoroughly|securely|safely|irreversibly|irretrievably)(?: and|,)? )*"
)
_GONE = (
    r"(?:deleted|erased|removed|purged|destroyed|wiped|expunged|scrubbed|suppressed|"
    r"anonymi[sz]ed)"
)
_VERB = rf"{_GONE}(?:(?: and|,) {_NOW}{_GONE})*"  # never "or": one of the two isn't done
# "We have deleted your listing" (or record) settles: that is the person's entry, and its removal
# is what was asked for. The company stays in the 60/90-day re-check. Decided; don't reopen.
_D = r"(?:data|information|details|records?|listings?)"
# Deleted: "your data and records", never "your data or listing", which may be either. Not held:
# "no data or records" is neither.
_PD = rf"(?:personal |personally identifiable )?{_D}(?: and (?:personal )?{_D})?"
_NONE_OF = rf"(?:personal |personally identifiable )?{_D}(?: (?:or|and) (?:personal )?{_D})?"
_HOLD = r"(?:hold|have|store|keep|process|retain)"
_HELD = (
    rf"(?:(?:that |which )?(?:{_WE}|it) (?:had |have |has |ever |currently )*"
    r"(?:held|hold|holds|stored|store|stores|had|have|has|kept)|"
    rf"(?:(?:that|which) (?:was|were|is|are) )?(?:held|stored|kept) by {_US})"
)
_ABOUT = (
    r"(?:about|on|for|(?:relating|related|belonging|linked|connected|tied) to|concerning|"
    r"pertaining to|in relation to|connected with|associated with) you"
)
_ID = (
    r"(?:(?:full )?name|e-?mail(?: address)?|(?:tele)?phone number|(?:postal |home )?address|"
    r"date of birth)"
)
# What they looked for: the email address, or more than one thing. A name or a phone number alone
# isn't a search for the person. "Or" is right here: found by neither.
_YOUR_ID = (
    rf"(?:your (?:e-?mail(?: address(?:es)?)?|details|identifiers|"
    rf"{_ID}(?=(?:,| and| or) ))(?:(?:,| and|, and| or|, or) (?:your )?{_ID})*|@mine|"
    r"(?:the|any of the) (?:details|information|identifiers|"
    r"e-?mail address(?:es)?) (?:that )?you (?:have )?(?:provided|supplied|gave|sent)(?: us)?|"
    r"the (?:details|information) provided|"
    rf"the (?:e-?mail address|{_ID}(?=(?:,| and| or) ))(?:(?:,| and|, and| or) {_ID})*"
    r" (?:that )?you (?:have )?(?:provided|supplied|gave|sent)(?: us)?)"
)
_MATCHING = (
    rf"(?:{_ABOUT}|of you|in your name|"
    r"(?:for|under|matching|(?:linked|relating|related|connected) to|associated with) "
    rf"(?:you|{_YOUR_ID}))"
)
_STORES = r"(?:systems?|databases?|records|files|servers)"
# Only beside those: alone they are a part.
_COPIES = rf"(?:{_STORES}|(?:the |any )?(?:back-?ups?|archives?)|platforms?|applications?)"
_AND_COPIES = (
    rf"(?:(?:,| and|, and| as well as) (?:from |in )?(?:all |any )?(?:of )?(?:our )?{_COPIES})"
)
_ANY_OF = r"(?:any of |all of |all |each of |every one of )?"
_OTHERS = (
    r"(?:our|any|all|the)(?: of our)? (?:third[- ]party )?(?:processors?|suppliers?|"
    r"service providers?|sub-?processors?)"
)
# "Our live systems" and "our platform" are a part too, unless the rest is named beside them.
_OUR_STORES = (
    rf"(?:{_ANY_OF}{_OUR} (?:own )?{_STORES}{_AND_COPIES}*|"
    rf"{_ANY_OF}{_OUR} (?:live|active|production|operational) {_STORES}"
    r"(?:(?:,| and|, and| as well as) (?:from )?(?:all |any )?(?:of )?(?:our )?"
    r"(?:back-?ups?|archives?))+|"
    rf"{_ANY_OF}{_OUR} platforms?(?:(?: and|,|, and) (?:our )?{_STORES}){_AND_COPIES}*|"
    r"(?:every|any|each) (?:system|database)(?: and (?:system|database))?(?: that| which)? "
    r"(?:we (?:operate|run|use|have|own|maintain|control)|of ours))"
)
_IN_OURS = rf"(?:(?:in|on|within|from|across) {_OUR_STORES})"
# Where else it went, said beside the whole of it.
_EVERYWHERE = (
    r"(?:(?:from )?(?:everywhere|wherever) (?:that )?(?:it (?:was|had been)|we (?:had )?)(?: ?"
    r"(?:stored|held|kept))(?: it)?|"
    r"(?:including|together with|along with|as well as|and) (?:(?:all|any|the|our) )?"
    r"(?:back-?ups?|archives?|(?:back-?up |archived )?copies)(?: and (?:back-?ups?|archives?))?"
    rf"(?: (?:(?:that (?:were|are|was) )?(?:held|kept|stored) )?(?:(?:by|with) {_OTHERS}|"
    r"in (?:our )?(?:back-?ups?|archives?)))?|"
    rf"and (?:from )?(?:those (?:of|held by) )?{_OTHERS}|"
    r"beyond recovery)"
)
# All of the data. An account or a profile alone may be only part of it, so it counts only beside
# the data; a listing or a record is what a directory holds.
_WITH_IT = (
    r"(?:associated|related|linked|connected)(?: (?:with|to) "
    r"(?:it|them|you|your account|your e-?mail address))?"
)
_ALL = r"(?:all |any |all of |any of )?"
_YOURS = (
    rf"(?:{_ABOUT}|(?:associated with|linked to|relating to|connected to|matching|held under) "
    r"your (?:(?:full )?name(?:(?: and|,|, and|/) (?:your )?(?:e-?mail(?: address)?|"
    r"phone number|(?:postal )?address))+|e-?mail address|details))"
)
_THE_DATA = (
    rf"(?:(?:{_ALL}|every (?:single )?(?:piece|item|bit) of |all (?:copies|traces) of )"
    rf"(?:your {_PD}(?: {_HELD})?|(?:the )?{_PD}(?: {_HELD})? {_YOURS}(?: {_HELD})?)|"
    rf"(?:absolutely )?everything (?:that )?(?:{_WE}|it) (?:had |have |has |ever |currently )*"
    rf"(?:held|hold|holds|stored|store|stores|had|have|has) {_YOURS}|"
    rf"your account and {_ALL}(?:your |the |its )?(?:associated |related )?{_PD}(?: {_WITH_IT})?)"
    rf"(?: and {_ALL}(?:your |the )?(?:account|profile|associated {_D}|{_D} {_WITH_IT}))?"
    r"(?:,? including your (?:name|e-?mail(?: address)?|phone number|account)"
    r"(?:(?:,| and) (?:your )?(?:name|e-?mail(?: address)?|phone number|account))*)?"
)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DATE = (
    rf"(?:\d{{1,2}}(?:st|nd|rd|th)?(?: of)? {_MONTH}(?:,? \d{{4}})?|"
    rf"{_MONTH} \d{{1,2}}(?:st|nd|rd|th)?(?:,? \d{{4}})?|\d{{1,2}}[/.-]\d{{1,2}}[/.-]\d{{2,4}}|"
    r"\d{4}-\d\d-\d\d)"
)
# The right to erasure, and the law it is in. Any other article says something else: 17(3) and 23
# are the reasons not to erase, 12(5) turns a request down, 11 is "we can't tell who you are", 18
# keeps the data unused, 15 is a copy of it, 16 a correction, 21 only the objection.
_LAW = (
    r"(?:(?:in line|in accordance|in compliance) with|under|pursuant to) (?:your rights under )?"
    r"(?:article 17(?:\(1\))?(?: of (?:the )?(?:uk )?(?:gdpr|general data protection regulation))?|"
    r"(?:the )?(?:uk )?(?:gdpr|general data protection regulation)|"
    r"data protection (?:law|legislation)|the data protection act 2018)"
)
_ASKED_FOR = r"(?:as (?:you )?(?:have )?(?:requested|asked)(?: us to(?: do)?)?|as per your request)"
_LIST = (
    r"(?:(?:our|a|the) (?:(?:global|internal) )?(?:suppression|do[- ]not[- ]contact) "
    r"(?:list|file)s?)"
)
_TAIL = (
    rf"(?:,? (?:{_IN_OURS}|{_EVERYWHERE}|{_LAW}|{_ASKED_FOR}|permanently|completely|entirely|"
    r"securely|irreversibly|fully|in full|in (?:its|their) entirety|today|"
    rf"(?:with effect from|as of|on) {_DATE}|as of today|by us(?: and (?:by )?{_OTHERS})?|"
    rf"keeping only your e-?mail address on {_LIST}))*"
)
_REQUEST = (
    r"(?:your (?:gdpr |data )?(?:erasure|deletion|removal|data deletion|data erasure|data removal|"
    r"right to erasure|right to be forgotten) request|your request to be forgotten|"
    r"your request for (?:erasure|deletion|removal)(?= has| is| was| under| dated| of \d|$)|"
    r"your request (?:for (?:the )?(?:erasure|deletion|removal) of|to (?:delete|erase|"
    rf"remove)) your {_PD}|your request to have your {_PD}(?: under {_OUR} control)? "
    rf"{_GONE}(?: {_IN_OURS})?)"
)
_COMPLETED = r"(?:completed|processed|actioned|fulfilled|carried out|complied with|honoured)"

# The finished thing, one way of saying it to a line.
_DATA_GONE = "|".join(
    (
        rf"{_WE} (?:{_HAVE} )?{_NOW}{_VERB} {_THE_DATA}{_TAIL}",
        rf"{_THE_DATA} (?:has|have)(?: all)? {_NOW}been {_NOW}{_VERB}{_TAIL}",
        rf"{_THE_DATA} (?:was|were|(?:is|are) now(?: all)?) {_NOW}{_VERB}{_TAIL}",
        rf"{_WE} (?:now )?no longer (?:hold|have|store|keep|retain)s? "
        rf"(?:(?:any (?:of )?)?your {_NONE_OF}|"
        rf"any {_NONE_OF} (?:{_ABOUT}|of you)){_TAIL}",
        rf"your {_PD} (?:(?:is|are) no longer (?:held|stored|kept)|no longer exists?) {_IN_OURS}",
        rf"{_WE} {_HAVE} (?:found|located|identified) {_THE_DATA},? and (?:(?:we )?have )?{_NOW}"
        rf"{_GONE} (?:it|them)(?: all)?{_TAIL}",
        # "The deletion of all your data is complete", "we confirm the deletion of...".
        rf"(?:{_WE} {_HAVE} {_NOW}(?:completed|finished|carried out)|(?:we|i) (?:can |hereby )?"
        rf"(?:now )?confirm) (?:the )?(?:(?:full|complete|permanent) )*"
        rf"(?:deletion|erasure|removal) of {_THE_DATA}{_TAIL}",
        rf"{_THE_DATA} (?:has|have|is|are) (?:now )?(?:all )?gone{_TAIL}",
        rf"there is no longer any {_NONE_OF} (?:{_ABOUT}|of you)(?: held)?{_TAIL}",
        rf"(?:(?:the )?(?:deletion|erasure|removal) of {_THE_DATA}|your data (?:deletion|erasure|"
        rf"removal)) (?:has {_NOW}been completed|"
        rf"is (?:now )?complete){_TAIL}",
        rf"{_WE} only held your e-?mail address,? and it has {_NOW}been {_NOW}{_VERB}",
    )
)
# The request dealt with, which is less than saying that the data is gone (`_UNDER_WAY`). Alone it
# settles, as it always has (decided); what may stand beside it is what is narrow.
_REQUEST_DONE = (
    rf"{_REQUEST} (?:has {_NOW}been|was) {_NOW}{_COMPLETED}{_TAIL}|"
    rf"{_WE} {_HAVE} {_NOW}{_COMPLETED} {_REQUEST}{_TAIL}"
)
_IS_DELETED = rf"{_DATA_GONE}|{_REQUEST_DONE}"
_FIND = r"(?:find|locate|trace)"  # not "identify": they can't tell who the person is
_NOT_FOUND = (
    rf"(?:(?:could|did) not(?: be able to)? {_FIND}|cannot {_FIND}|"
    rf"(?:was|were|am|are|have been) (?:unable|not able) to {_FIND}|"
    rf"{_HAVE} not (?:been able to {_FIND}|found|located))"
)
_MATCH = r"(?:records?|match(?:es)?|results?)"
# No account, or no customer record, isn't no data: those only ever count beside the rest.
_ACCOUNT = r"(?:accounts?|profiles?)"
_THING = (
    rf"(?:(?:{_NONE_OF}|{_MATCH})(?: or (?:{_MATCH}|{_ACCOUNT}|{_D}))?|"
    rf"{_ACCOUNT} or (?:{_NONE_OF}|records?))"
)
_ANY = r"(?:any|a|an|any matching)"
_AT_ALL = r"(?:,? (?:whatsoever|at all|of any kind|on file|now|any ?more))"
_HELD_THERE = (
    rf"(?:{_AT_ALL}?(?: {_MATCHING}{_AT_ALL}?(?: {_IN_OURS})?| {_IN_OURS}(?: {_MATCHING})?)"
    rf"{_AT_ALL}?)"
)
_FOR_YOU = (
    r"(?:about|on|(?:relating|related|belonging|linked|connected) to|concerning|"
    r"(?:connected|associated) with) you"
)
_SEARCHED = (
    rf"(?:{_WE} )?(?:{_HAVE} )?(?:now )?(?:thoroughly |carefully |fully )?(?:searched|checked|"
    rf"(?:carried out|conducted|completed|made|run|done) a (?:(?:thorough|full|complete|careful) )*"
    r"search(?: of| across| through)?|(?:looked|searched|gone|been) (?:through|across|in)|"
    rf"(?:looked|searched|checked) for {_YOUR_ID} (?:in|on|across)) "
    r"(?:(?:all (?:of )?)?our|every one of our) (?:systems|records|databases?|files)"
    r"(?: and (?:systems|records|databases?|files))?(?: thoroughly| carefully)?"
)
_USING = rf"(?:for (?:{_YOUR_ID}|you)|(?:using|against|with|under) {_YOUR_ID})"
_IS_NOTHING = "|".join(
    (
        rf"{_WE} (?:(?:do|does) not (?:currently |now )?{_HOLD}(?: (?:or|and) {_HOLD})?"
        r"(?:,? (?:and|nor) (?:(?:we )?(?:have|has) (?:never|not) )?"
        r"(?:held|had|stored|processed),?)?|"
        r"(?:have|has) never (?:held|had|stored|processed|collected)|"
        rf"(?:are|am|is) not (?:currently )?(?:holding|storing|processing)) {_ANY} {_THING}"
        rf"{_HELD_THERE}"
        rf"(?:,? and (?:{_WE} )?(?:have |has )?never (?:done so|have|has|did))?",
        rf"{_WE} (?:currently |now )?(?:holds?|have|has|stores?) no {_THING}(?: held)?"
        rf"{_HELD_THERE}",
        rf"{_WE} (?:{_HAVE} )?(?:found|can find) no {_THING}(?: {_MATCHING})(?: {_IN_OURS})?",
        # Nothing at all.
        rf"{_WE} (?:now |currently )?(?:holds?|have|has|stores?|keeps?) nothing(?: at all)? "
        rf"{_FOR_YOU}{_AT_ALL}?(?: {_IN_OURS})?{_AT_ALL}?",
        rf"{_WE} (?:do|does) not (?:hold|have|store|keep) anything(?: at all)? {_FOR_YOU}"
        rf"{_AT_ALL}?(?: {_IN_OURS})?{_AT_ALL}?",
        rf"{_WE} (?:(?:do|does) not (?:currently )?(?:hold|have|store) any|"
        rf"(?:holds?|have|has) none) of your {_NONE_OF}{_AT_ALL}?(?: {_IN_OURS})?",
        rf"{_WE} {_NOT_FOUND} (?:you|any trace of you) {_IN_OURS}",
        rf"{_WE} (?:{_HAVE} |can )?(?:find|found|have) no trace of (?:you|{_YOUR_ID})"
        rf"(?: {_IN_OURS})?",
        rf"(?:our|the|this|these) (?:search(?:es)?|checks?) (?:(?:has|have) )?(?:found|returned|"
        rf"produced|revealed|identified) no {_THING} {_MATCHING}(?: {_IN_OURS})?",
        rf"(?:there is )?nothing {_FOR_YOU} (?:is )?(?:held |stored |kept )?{_IN_OURS}",
        rf"{_SEARCHED} {_USING},? (?:and|but) (?:{_WE} )?(?:have )?found "
        rf"(?:nothing|no (?:{_MATCH}|{_PD}|trace of you))",
        rf"{_OUR} (?:systems|records|databases?) (?:(?:do|does) not (?:hold|contain|show|have) any|"
        rf"(?:holds?|contains?|shows?|have|has) no) {_THING} {_MATCHING}{_AT_ALL}?",
        rf"{_WE} {_NOT_FOUND} {_ANY} {_THING}(?: held| of)?(?: {_MATCHING}| you)(?: {_IN_OURS})?",
        rf"{_WE} {_NOT_FOUND} {_ANY} {_THING} (?:stored|held) by (?:us|{_CO})",
        rf"{_WE} {_NOT_FOUND} (?:the (?:listed )?identifiers (?:that )?you (?:have )?provided|"
        rf"{_YOUR_ID}) (?:{_IN_OURS}|in the {_CO} system)",
        rf"(?:there (?:is|are|was|were) )?no {_THING}(?: held)? {_MATCHING}"
        rf"(?: (?:was|were|is|are|has been|have been) (?:found|located|identified|held|stored)"
        rf"(?: by {_US})?)?"
        rf"(?: {_IN_OURS})?",
        rf"no {_THING} (?:was|were|has been|have been) (?:found|located|identified)"
        rf"(?: {_MATCHING})?(?: {_IN_OURS})?",
        rf"you (?:do not appear(?: to be)?|are not(?: listed| recorded)?) {_IN_OURS}",
        rf"your (?:{_PD}|(?:name (?:and|or) )?e-?mail address(?:es)?|addresses) (?:(?:is|are) not "
        rf"(?:stored |held |listed |present |found )?|(?:do|does) not (?:appear|exist) )"
        rf"(?:anywhere )?{_IN_OURS}",
    )
)
_ABOUT_YOUR_REQUEST = rf"(?:{_REQUEST}|(?:this|your|the) (?:request|matter|case|e-?mail))"
_LOOKED = (
    rf"(?:{_SEARCHED}(?:,? {_USING})?|(?:{_WE} )?(?:{_HAVE} )?(?:now )?(?:thoroughly |carefully )?"
    rf"(?:(?:carried out|conducted|completed|made) a "
    r"(?:(?:thorough|full|complete|careful|database) )*search|"
    rf"(?:searched|checked|reviewed|had a look)(?: these (?:systems|records|databases?|files))?|"
    rf"(?:looked into|reviewed|considered|investigated|checked) {_ABOUT_YOUR_REQUEST})"
    rf"(?:,? {_USING})?)"
)
_LEFT = (
    rf"(?:(?: now)?(?: {_IN_OURS}| with us| on file)"
    rf"(?: or (?:with|by) (?:{_OTHERS}|any third part(?:y|ies))(?: acting on our behalf)?)?)"
)
# What may stand in the same sentence as an answer, joined by "and", "as" or "so". None of these
# is an answer: a reply of nothing else goes to the person. Nothing here is about marketing, a
# mailing list or a subscription: a reply that only stops emails is no deletion, and nobody can
# tell "also" from "only" by the words. So one that speaks of it is the person's to read.
_BESIDE = "|".join(
    (
        r"(?:there is )?no (?:further|other|more) action is (?:needed|required)"
        r"(?: from you| by you| on your part| on your side)?",
        r"(?:there is )?nothing (?:more|further|else)(?: is)? (?:needed|required)"
        r"(?: from you| on your part)?",
        r"you do not need to (?:do anything|take any(?: further)? action)(?: else| further| more)?",
        r"there is nothing (?:more |further |else )?(?:(?:for you )?to do|(?:for us )?to delete)",
        rf"(?:{_WE} {_HAVE} )?(?:also |nevertheless )?(?:added|placed|put) (?:you|them|your "
        rf"(?:e-?mail )?(?:address(?:es)?|details|e-?mail)|the address(?:es)?) (?:to|on) {_LIST}"
        rf"(?: so (?:that )?{_WE} do(?:es)? not contact you again)?",
        r"you (?:do not appear|are not) (?:in|on) any of our (?:customer|supplier|partner)"
        r"(?:(?:,| and| or) (?:customer|supplier|partner))* (?:lists|databases|records)",
        r"you are not (?:in|on|among) (?:them|any of them|there)",
        rf"{_WE} {_HAVE} closed your account",
        r"your account has been closed",
        rf"(?:this|the|{_ABOUT_YOUR_REQUEST}|(?:your|the|this) (?:ticket|enquiry)) "
        r"(?:is|has been) (?:now )?(?:marked as )?(?:closed|complete|completed|resolved)",
        rf"{_WE} (?:will|{_HAVE}) (?:now )?closed? (?:this|your|the) (?:case|ticket|request)",
        r"your request has (?:now )?been (?:completed|processed|actioned|fulfilled)(?: in full)?",
        rf"{_WE} {_HAVE} (?:now )?(?:completed|processed|actioned|fulfilled) your request"
        r"(?: in full)?",
        r"our (?:suppliers|processors|service providers) have been (?:told|asked|instructed) to do "
        r"the same",
        r"our (?:suppliers|processors|service providers) have (?:also )?done the same",
        rf"(?:(?:{_WE} )?will|to) keep you informed",
        r"(?:it |this |your data |the data )?will not be (?:(?:retained|kept|stored)|"
        r"used(?: again| for any purpose)?)",
        r"no copies (?:are|have been|will be|were) (?:kept|retained)(?: in (?:our )?back-?ups)?",
        # Nothing is left.
        rf"(?:none(?: of it| of your data)?|nothing(?: about you)?|no (?:{_THING}|trace)"
        rf"(?: {_FOR_YOU}| of you| of it)?) (?:now )?(?:remains|is left|is held|is stored|is kept)"
        rf"{_LEFT}?",
        rf"no (?:copies|{_PD})(?: of it| {_FOR_YOU})? remain{_LEFT}?",
        rf"{_WE} (?:{_HAVE} )?(?:kept|retained) no copies(?: of (?:it|them|your data))?",
        rf"(?:{_WE} )?(?:{_HAVE} )?(?:also )?(?:asked|told|instructed) {_OTHERS} to (?:do the same|"
        r"(?:delete|erase|remove) (?:any|their|all) copies(?: (?:that )?they (?:held|hold|have))?)",
        rf"{_WE} (?:(?:hold|have) no|do not (?:hold|have) any) (?:other|further) {_PD} {_ABOUT}",
        rf"{_WE} (?:therefore |now )*consider (?:this|the|your) (?:matter|request|case)"
        r"(?: to be)?(?: now)? (?:closed|complete|completed)",
        r"there (?:were|was|are) no (?:matches|matching records|results|records)(?: found)?",
        rf"{_WE} {_HAVE} complied with your request(?: in full)?",
        r"(?:it|this|the data|your data) cannot be (?:recovered|restored|retrieved)",
        rf"{_WE} will confirm this by (?:post|letter)",
        _LOOKED,
    )
)
_CLAUSE = rf"(?:{_IS_DELETED}|{_IS_NOTHING}|{_BESIDE})"
# Somebody has to be the one confirming: "Confirm that your data has been deleted" asks for it.
_TELL = r"(?:confirm|let you know|inform you|tell you|advise you|assure you)(?: to you)?(?: that)? "
_CONFIRM = (
    r"(?:(?:(?:we|i) )?(?:(?:also|now) )?(?:can(?: (?:also|now))?|(?:(?:are|am) )?(?:now )?"
    r"(?:also )?(?:writing|pleased|happy|glad|able) to|write to|would like to|wish to|hereby) "
    rf"{_TELL}|(?:we|i) (?:(?:also|now) )?{_TELL}|"
    r"(?:we |i )?(?:(?:are|am) confirming|(?:have |has )?(?:found|established)|have checked) that )"
)
_AND_CONFIRM = rf"(?:{_CONFIRM}|{_TELL})"
_OPENING = (
    r"(?:(?:please note|note|please (?:be|rest) (?:advised|assured)|rest assured|"
    r"(?:this is )?just to (?:let you know|confirm)|confirming) that |"
    r"(?:we|i) (?:confirm|acknowledge) receipt of your (?:e-?mail|request|letter) and (?:that )?|"
    r"our (?:records|systems) show (?:that )?|"
    rf"{_CONFIRM}|{_CO} (?:can (?:now )?confirm|confirms) (?:that )?|"
    r"this (?:e-?mail |message |letter )?(?:is to (?:confirm|let you know|inform you|advise you)|"
    r"confirms|is (?:our |a )?confirmation) that |confirmed[:,] |good news[:,]? (?:- )?|"
    rf"{_ASKED_FOR},? |(?:following|further to|in response to|with regards? to|with reference to|"
    r"in relation to|regarding) (?:your (?:recent )?(?:(?:erasure|deletion|removal|gdpr) )?"
    rf"(?:request|e-?mail|letter)|{_REQUEST})(?: {_LAW})?(?: (?:of|dated) {_DATE})?,? |"
    r"(?:after|following) (?:a|our) (?:(?:thorough|full|careful|complete) )*search(?: of (?:all "
    rf"(?:of )?)?our (?:systems|records|databases?))?(?: {_USING})?,? |"
    rf"(?:having|after having) {_SEARCHED}(?:,? {_USING})?,? |"
    r"(?:using your details|with your identifiers|based on the (?:specific )?identifiers provided)"
    r",? )"
)
_ANSWER = re.compile(
    rf"(?:{_OPENING}){{0,3}}{_CLAUSE}"
    rf"(?:(?:,|;|:| -| \u2013)? (?:(?:and|as|so)(?: (?:that|also|now))? )?(?:{_AND_CONFIRM})?"
    rf"(?:{_CLAUSE}|"
    # The subject said once: "we have searched our records and hold no data about you".
    rf"(?:(?:have|has) )?(?:{_NOW}{_VERB} {_THE_DATA}{_TAIL}|"
    rf"(?:{_NOT_FOUND}|holds? no|have no|has no|found no|do not hold any) {_THING} {_MATCHING}"
    rf"{_AT_ALL}?(?: {_IN_OURS})?|(?:hold|have) nothing {_FOR_YOU}{_AT_ALL}?)|"
    rf"{_NOT_FOUND} (?:{_ANY} {_THING}(?: {_MATCHING})?|{_YOUR_ID} {_IN_OURS}))){{0,4}}"
)
# "The data it held" is all of it only where "it" is the company: "Acme has deleted ...".
_IT_HELD = re.compile(
    rf"\b(?:{_D}|everything|you) (?:that |which )?it (?:had |have |has |ever |currently )*"
    r"(?:held|holds?|stored?|stores|had|have|has|kept)\b"
)
_SAYS_GONE = re.compile(rf"\b(?:{_DATA_GONE}|{_NOW}{_VERB} {_THE_DATA})(?![\w'])")
# Beside a request that has only been "processed", more is still to come.
_UNDER_WAY = re.compile(
    r"\bkeep you informed\b|\bwill confirm this\b|\bmay take up to\b|\bwill (?:now )?close\b|"
    r"\bwill (?:not )?be\b"
)
_CO_DELETED = re.compile(rf"(?:{_CO}) (?:{_HAVE} )?{_NOW}{_VERB} [^,;]*")
_SAYS_DELETED = re.compile(rf"\b(?:{_IS_DELETED}|{_NOW}{_VERB} {_THE_DATA})(?![\w'])")
_SAYS_NOTHING = re.compile(
    rf"\b(?:{_IS_NOTHING}|(?:holds?|have|has|found) no {_THING} {_MATCHING}|"
    rf"(?:hold|have) nothing {_FOR_YOU}|"
    rf"{_NOT_FOUND} (?:{_ANY} {_THING}|{_YOUR_ID} {_IN_OURS})|"
    rf"do not hold any {_THING} {_MATCHING})(?![\w'])"
)

# Beside the claim, in its own sentence, what is still to be done.
_LATER = re.compile(r"\b(?:will|shall|going to)\b")
# Any way of saying it but "suppressed".
_GONE_FOR_GOOD = re.compile(rf"\b(?:{_GONE.replace('suppressed|', '')}|no longer hold)\b")
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]

# Harmless, whole sentences --------------------------------------------------------------------
_REACH_US = (
    r"(?:(?:at|on|via|by|through) (?:@mail|@mine|@url|\+?[\d ()-]{7,20}|this (?:e-?mail )?address|"
    r"(?:reply|e-?mail|phone)))"
)
_QUESTIONS = (
    r"(?:(?:any|further|other|more|additional) )*(?:questions?|queries|query|concerns?|comments?)"
    r"(?:(?:,| or| and) (?:(?:any|further|other) )*(?:questions?|queries|concerns?|comments?))*"
    r"(?: (?:about|regarding|concerning) (?:this|your request|this matter|this e-?mail)|"
    r" before the end of the month)?"
)
_GET_IN_TOUCH = (
    r"(?:(?:please )?(?:do not hesitate to |feel free to )?(?:please )?"
    r"(?:contact us|contact me|get in touch(?: with us)?|let us know|let me know|"
    r"reply(?: to this e-?mail)?|e-?mail us|write to us|call us|contact our "
    rf"(?:privacy|data protection|support|customer service) team)(?: again)?(?: {_REACH_US})?)"
)
_FOR_WHAT = (
    r"(?:(?:providing|sharing) your phone number with (?:the|its) country code|"
    r"getting in touch|contacting us|reaching out|writing(?: to us)?|letting us know|"
    rf"contacting {_CO}|(?:your|the) (?:recent )?(?:(?:erasure|deletion|removal|data|privacy) )?"
    r"(?:e-?mail|message|request|enquiry|inquiry|letter|patience|understanding|time|"
    r"correspondence)(?: and (?:patience|understanding))?|bearing with us|your time and patience|"
    rf"{_REQUEST})"
    r"(?: with us| again)?"
    r"(?: (?:about|regarding|concerning) (?:your (?:personal )?data|(?:the|any) personal "
    rf"(?:data|information) (?:that )?we (?:store|hold)|this))?(?: (?:made )?{_LAW})?"
    rf"(?: (?:on|of|dated) {_DATE})?"
    r"(?:,? while we (?:looked into|dealt with|worked on|processed) (?:this|it|your request))?"
)
_THANKS = r"(?:(?:many |kind )?thanks|thank you)(?: again| very much| so much| once again)*"
_SIGN_OFF = (
    r"(?:(?:with )?(?:(?:kind|kindest|best|warm|warmest|many) )?(?:regards|wishes)|"
    r"yours (?:sincerely|faithfully|truly)|sincerely|cheers|(?:all the )?best|with thanks|"
    r"respectfully|"
    rf"(?:{_THANKS}(?: and|,) )?(?:kind|best) regards|many thanks|{_THANKS})"
)
_CODE = r"#?(?=[\w/-]*\d)[\w/-]{2,40}"
_ICO = r"(?:the )?(?:ico|information commissioner(?:'s office)?(?: \(ico\))?)"
_HARMLESS = re.compile(
    "|".join(
        (
            rf"{_THANKS}(?: for {_FOR_WHAT})?",
            rf"(?:we|i) (?:have |has )?received your (?:(?:erasure|deletion|removal|data) )?"
            rf"(?:request|e-?mail|letter)(?: (?:on|of|dated) {_DATE})?",
            # A word that says nothing of what: an answer needs a sentence of its own.
            r"(?:(?:all|now|that is(?: all)?|this is(?: all| now)?|it is(?: all)?) )*"
            r"(?:done|sorted|complete|completed|confirmed|deleted|erased|removed)",
            rf"(?:we|i) (?:refer to|(?:write|(?:are|am) (?:writing|responding|replying|"
            r"getting in touch)) "
            rf"(?:in (?:response|reply|relation) to|about|regarding|further to|"
            r"with regards? to|to)) "
            rf"(?:your (?:recent )?(?:e-?mail|letter|request|message)|{_REQUEST})(?: {_LAW})?"
            rf"(?: (?:of|dated) {_DATE})?",
            r"(?:please )?(?:keep|retain) this (?:e-?mail|letter|message) for your (?:own )?"
            r"records",
            r"(?:i|we) (?:hope|trust) (?:this|that) (?:is (?:helpful|satisfactory)|"
            r"(?:answers|resolves) your (?:query|request|enquiry))",
            r"(?:i|we) hope (?:this (?:helps|finds you well|e-?mail finds you well)|"
            r"you are (?:well|keeping well))",
            r"(?:have|enjoy) (?:a|the rest of your) (?:nice |good |great |lovely )?"
            r"(?:day|week|weekend|evening|christmas|new year)",
            r"(?:this|the data) (?:includes|included) your (?:(?:full )?name|e-?mail(?: address)?)"
            r"(?:(?:,| and|, and) (?:your )?(?:e-?mail(?: address)?|phone number|"
            r"(?:postal )?address|account))*",
            # How to get in touch, only as a courtesy: never what they still need.
            rf"(?:if|should) you (?:do )?have {_QUESTIONS},? (?:then )?{_GET_IN_TOUCH}",
            rf"{_GET_IN_TOUCH} (?:if|should) you (?:do )?have {_QUESTIONS}",
            r"(?:is there anything else|any questions|any other questions)\?",
            r"(?:please )?do not reply to this (?:e-?mail|message)",
            r"this is an? (?:automated|automatic|auto-generated) (?:e-?mail|message|response)",
            r"(?:this|the) (?:e-?mail |mailbox |inbox |address )+is not monitored",
            r"(?:it|this) may take up to \d+ (?:hours|days) for changes to appear",
            # Their right to complain, as the law has companies say.
            r"you (?:also )?(?:can|may|have (?:the|a) right to|are entitled to) (?:also )?"
            rf"(?:complain|make a complaint|lodge a complaint) (?:to|with) {_ICO}"
            r"(?: if you are (?:unhappy|not satisfied|dissatisfied|not happy)(?: with (?:this|our|"
            rf"the) (?:response|reply|answer|outcome))?)?(?: {_REACH_US})?",
            r"if you are (?:unhappy|not satisfied|dissatisfied|not happy)"
            r"(?: with (?:this|our|the) (?:response|reply|answer|outcome))?,? "
            r"you (?:can|may|have (?:the|a) right to) "
            rf"(?:also )?(?:complain|make a complaint|lodge a complaint) (?:to|with) {_ICO}"
            rf"(?: {_REACH_US})?",
            r"(?:please )?let (?:us|me) know if (?:there is|you need) anything else",
            rf"if (?:you need|there is) anything (?:else|further|more),? {_GET_IN_TOUCH}",
            # What the answer isn't about, and doesn't change.
            r"you asked us to (?:delete|erase|remove) your (?:personal )?data",
            r"any old data would have been deleted under our retention policy",
            r"(?:we|i) cannot delete information held by other companies",
            r"to make sure (?:that|this) stays true,? we have (?:also )?added you to "
            rf"{_LIST}",
            r"(?:separately, )?as a service provider(?: ?/ ?processor)?,? we handle data for app "
            r"developers: please contact the app developer directly",
            # References.
            rf"\[?(?:(?:our|your) )?(?:ref(?:erence)?|ticket|case|request)(?: (?:number|no|id))?"
            rf"\.?(?: is|:)? ?(?P<code>{_CODE})\]?",
            r"sent from my (?:iphone|ipad|phone|mobile)",
            r"please consider the environment before printing this (?:e-?mail|message)",
            r"(?:we take|we value) your privacy(?: (?:very )?seriously)?",
            r"(?:(?:we|i) )?(?:(?:(?:are|am) )?sorry|apologi[sz]e) for "
            r"(?:any inconvenience|(?:the|any) delay)(?: (?:this may have )?caused|"
            r" in (?:replying|responding|getting back to you|our (?:reply|response)))?",
        )
    )
)
# A receipt ------------------------------------------------------------------------------------
# What a reply that only says "we've got it" is made of, whole sentences as above. It is filed
# without a word to the person, so a demand nobody has a pattern for must fail to match: no
# sentence here tells the person to do anything about the request, and none has free words.
_ASKED = (
    r"(?:(?:your|this|the) (?:recent )?(?:(?:data )?(?:erasure|deletion|removal|privacy|gdpr|"
    r"subject|data) )?(?:request|e-?mail|message|enquiry|inquiry|letter|correspondence)s?)"
)
# No longer than the month they have: a longer wait is news, and the person's to see.
_LONG = (
    r"(?:(?:a|one|1)(?: \(1\))? (?:full )?(?:calendar )?month|"
    r"(?:[1-9]|[12]\d|30|one|two|three|five|seven|ten|fourteen|thirty)(?: \(\d{1,2}\))? "
    r"(?:calendar )?days?|"
    r"(?:[1-9]|1\d|20|one|two|three|five|ten)(?: \(\d{1,2}\))? (?:working|business) days?|"
    r"(?:a|one|two|three|[1-4]) weeks?|(?:[1-9]|[1-6]\d|7[0-2]) hours?)"
)
_SOON = (
    rf"(?:(?:within|in) (?:the next )?{_LONG}(?: of (?:receipt|receiving {_ASKED}))?"
    r"(?:,? as required by (?:the )?law)?|as soon as (?:possible|we can|we are able)|shortly|"
    r"soon|in due course|at the earliest(?: opportunity)?)"
)
_TEAM = (
    r"(?:(?:our|the) (?:(?:data protection|privacy|support|legal|compliance|customer service) )?"
    r"(?:team|staff|officer|department)|our (?:data protection officer|dpo)|"
    r"(?:a|one) member of (?:our|the) (?:(?:privacy|support|data protection) )?team|someone)"
)
_ANSWERS_YOU = (
    r"(?:will|aims? to|(?:will )?endeavou?r to|(?:will )?try to|hopes? to) "
    r"(?:(?:respond|reply|write|write back|get back|come back)(?: to (?:you|it|"
    rf"{_ASKED}))?|(?:be|get) in touch(?: with you)?|answer(?: you| it)?)(?: {_SOON})?"
)
_HANDLED = (
    r"(?:processed|resolved|completed|actioned|reviewed|looked into|dealt with|handled|"
    r"investigated|considered)"
)
_NO_ACTION = (
    r"(?:(?:there is )?no (?:further |other |more )?action is (?:needed|required)"
    r"(?: from you| by you| on your part)?(?: at this (?:time|stage))?|"
    r"(?:you|there is) (?:do not need|nothing) (?:further |more |else )?(?:(?:for you )?to do|"
    r"you need to do)(?: anything)?(?: further| more| else)?(?: at this (?:time|stage))?|"
    r"no (?:further|more|other) information is (?:needed|required)(?: from you)?|"
    r"you need take no (?:further |more )?action|"
    r"there is no need to (?:reply|respond)(?: to this (?:e-?mail|message))?|"
    r"we do not need anything (?:further |more |else )?from you(?: at this (?:time|stage))?)"
)
_A_REF = (
    rf"(?: (?:under|with) (?:the )?(?:reference|ref|ticket|case)(?: (?:number|no))?\.? {_CODE})"
)
_RECEIVED = "|".join(
    (
        rf"(?:we|i|{_CO}) (?:(?:have|has) )?(?:now |safely |successfully )?(?:received|logged|"
        rf"registered|recorded) {_ASKED}(?: (?:on|of|dated) {_DATE})?{_A_REF}?",
        r"(?:which )?we received (?:it )?today",
        rf"{_ASKED}(?: \({_CODE}\)| {_CODE})? (?:has been|was|is) (?:now |safely |successfully )?"
        rf"(?:received|logged|registered|recorded){_A_REF}?",
        rf"(?:we|i|{_CO}) (?:(?:write|(?:are|am) (?:writing|contacting you)) to )?(?:acknowledges?|"
        rf"confirms?) (?:receipt of )?{_ASKED}(?: (?:on|of|dated) {_DATE})?",
        rf"(?:we|i|{_TEAM}) (?:are|am|is) (?:now |currently )?(?:looking into|reviewing|processing|"
        rf"dealing with|working on|investigating) (?:it|{_ASKED})",
        rf"(?:it|{_ASKED}) (?:is (?:now |currently )?being|will be) {_HANDLED}"
        rf"(?: by {_TEAM})?(?: {_SOON})?",
        rf"(?:will be|is (?:now |currently )?being) {_HANDLED}(?: by {_TEAM})?(?: {_SOON})?",
        rf"(?:(?:we|i) )?(?:have )?passed (?:it|{_ASKED}) (?:on )?to {_TEAM}",
        rf"(?:(?:we|i|they|who|{_TEAM}) )?{_ANSWERS_YOU}",
        rf"(?:we )?will process (?:it|{_ASKED})(?: using the information you (?:have )?provided)?"
        rf"(?: {_SOON})?",
        r"we are (?:currently )?(?:experiencing|receiving|dealing with) a high (?:number|"
        r"volume) of (?:requests|enquiries|e-?mails|messages)",
        r"(?:we|i) will (?:notify you|let you know|inform you|update you|tell you) (?:once|when|"
        rf"as soon as) (?:it|{_ASKED}) (?:has been|is) (?:completed?|done|{_HANDLED})",
        r"we (?:have )?submitted an? (?:delete my personal information|deletion|erasure) request "
        r"on your behalf",
        r"this is an? (?:automated|automatic|auto-generated) (?:e-?mail|message|response|reply|"
        rf"acknowledge?ment)(?: to confirm (?:that )?we have received {_ASKED})?",
        rf"please allow (?:up to )?{_LONG} for (?:a|our) (?:full )?(?:response|reply)",
        rf"(?:please )?quote (?:your )?(?:reference|ref|ticket)(?: number)?(?: {_CODE})? in any "
        r"(?:future |further )?correspondence",
        rf"your (?:request|ticket|reference|case)(?: (?:number|id|reference))? is:? {_CODE}",
        rf"{_ASKED} (?:has been|was|is) (?:now )?(?:assigned|given) (?:the )?(?:reference|ticket|"
        rf"case)(?: number)? {_CODE}",
        _NO_ACTION,
    )
)
_DAY_BACK = (
    rf"(?:{_DATE}|(?:next )?(?:monday|tuesday|wednesday|thursday|friday|week)|tomorrow|"
    r"\d{1,2} (?:january|february|march|april|may|june|july|august|september|october|november|"
    r"december))"
)
_AWAY = "|".join(
    (
        r"i am (?:currently |now )?(?:out of (?:the )?office|away(?: from (?:the|my) (?:office|"
        rf"desk))?|on (?:annual )?leave)(?: (?:until|from {_DAY_BACK} (?:to|until)) {_DAY_BACK})?"
        r"(?:,? with limited access to (?:my )?e-?mails?)?",
        r"i will (?:reply|respond|get back to you)(?: to (?:you|your e-?mail))? "
        r"(?:on my return|when i am back|when i return|as soon as i (?:can|am back|return))",
        r"will (?:reply|respond) (?:on my return|when i am back|when i return)",
        r"for urgent (?:matters|enquiries|queries|requests),? (?:please )?contact "
        rf"(?:my colleague )?(?:{_REACH_US}|@mail)",
    )
)
_IN_RECEIPT = rf"(?:{_RECEIVED}|{_AWAY}|{_THANKS} for {_FOR_WHAT})"
_ONLY_RECEIVED = re.compile(
    rf"(?:(?:please note|note|this is (?:just )?to (?:confirm|let you know)) that |"
    rf"(?:{_THANKS})(?: for {_FOR_WHAT})?(?:,|;| -)? (?:and )?)?{_IN_RECEIPT}"
    rf"(?:(?:,|;)?(?: (?:and|which|as|so))? {_IN_RECEIPT}){{0,3}}"
)
_PAPERS = r"(?:privacy (?:policy|notice)|data protection policy)"
_THIS_EMAIL = (
    r"(?:(?:the (?:information|contents?) (?:in|of) )?this (?:e-?mail|message)"
    r"(?: (?:and|or) (?:any|its) attachments)?)"
)
_DO_WITH_IT = r"(?:copy|disclose|use|read|store|forward|distribute|share)"
# More that only a receipt is let say. Each is a whole sentence, like the rest.
_ALSO_HARMLESS = re.compile(
    r"(?:please )?do not reply to this (?:e-?mail|message),? as (?:this|the) (?:e-?mail |mailbox "
    r"|inbox |address )+is not monitored|"
    # If they need something they will say so: nothing is asked for yet.
    r"(?:if|should|where) (?:we (?:need|require) (?:any )?(?:more|further|additional) information|"
    r"(?:any )?(?:more|further|additional) information is (?:needed|required)),? "
    r"we will (?:be in touch|contact you|let you know)|"
    r"we will (?:be in touch|contact you|let you know) if (?:we need (?:any )?(?:more|further) "
    r"information|(?:any )?(?:more|further) information is (?:needed|required))|"
    r"to add (?:additional|further|more|any) comments,? (?:please )?reply to this e-?mail|"
    r"(?:please (?:note|be aware) that )?our offices are closed (?:on|over) (?:bank holidays|"
    r"weekends|christmas)|"
    r"please (?:be|rest) assured that we take (?:your privacy|data protection) (?:very )?seriously|"
    # Their own policy, to read: never "to exercise your rights".
    rf"(?:you can |please )(?:read|see|view|find)(?: more in)? our {_PAPERS}"
    r"(?: (?:at|on|here:?) @url)?(?: for (?:more|further) (?:details|information))?|"
    rf"please (?:click here|follow the link below) to (?:read|view|see) our {_PAPERS}|"
    rf"(?:if|should) you (?:do )?have any (?:questions?|queries) about our {_PAPERS},? "
    rf"{_GET_IN_TOUCH}|"
    rf"(?:if|should) you (?:do )?have {_QUESTIONS},? (?:please )?send us an e-?mail|"
    rf"(?:if|should) you (?:do )?have {_QUESTIONS} in the meantime,? {_GET_IN_TOUCH}|"
    # The message reached the wrong reader.
    r"if (?:you (?:have )?received? this (?:e-?mail|message) (?:in error|by mistake)|"
    r"this (?:e-?mail|message) has reached you (?:in error|by mistake)),? please (?:contact|"
    r"notify|tell) the sender(?: immediately)?(?: and delete (?:it|this (?:e-?mail|message)))?|"
    rf"(?:if you are not the intended recipient,? )?you must not {_DO_WITH_IT}"
    rf"(?:(?:,| or|, or) {_DO_WITH_IT}){{0,4}} {_THIS_EMAIL}"
)
# Harmless beside an answer, but not when nothing else has been said: these speak of an outcome,
# or send the person somewhere.
_NOT_IN_A_RECEIPT = re.compile(
    r"\A(?:\w+ |, )*(?:done|sorted|complete|completed|confirmed|deleted|erased|removed)|"
    r"(?:this|the data) (?:includes|included) .*|it may take up to .*|any old data .*|"
    r"(?:we|i) cannot delete .*|to make sure .*|(?:separately, )?as a service provider.*|"
    r"(?:i|we) (?:hope|trust) (?:this|that) (?:is|answers|resolves) .*"
)
# A receipt is let say only this much of one: each is a whole sentence, and its "if" is there.
_RECEIPT_FOOTER = re.compile(
    rf"{_THIS_EMAIL} (?:is|are|may be) (?:strictly )?(?:private|confidential)(?: and (?:may be )?"
    r"(?:private|confidential|legally privileged|privileged))?(?: and (?:is |are )?intended "
    r"(?:solely|only) for the (?:intended recipient|addressee|person addressed))?|"
    r"if you (?:are not the intended recipient|(?:have )?received? (?:this|it) (?:e-?mail |message "
    r")?(?:in error|by mistake)),? please (?:(?:notify|tell|contact) the sender(?: immediately)?"
    r"(?: and )?)?(?:delete (?:it|this (?:e-?mail|message)))?(?: immediately)?"
)
# "We can find people only by a device ID" --------------------------------------------------------
# A reply that says so puts an end to the case, so each sentence in it is one of these, whole. What
# they want is the ID and nothing beside it, and what they can't do is for want of that.
# An "online ID" or a "digital ID" by itself may be an account, or an identity document.
_ITS_KINDS = r"\((?:idfa|aaid|gaid|maid)(?:(?:,| or|/) ?(?:idfa|aaid|gaid|maid)){0,3}\)"
_A_DEVICE_ID = (
    r"(?:(?:(?:mobile|digital|online|pseudonymous) )?(?:advertising|device|cookie) "
    rf"(?:ids?|identifiers?)(?: {_ITS_KINDS})?|"
    rf"(?:mobile|digital|online|pseudonymous) (?:ids?|identifiers?) {_ITS_KINDS})"
)
_TO_ACT = r"(?:act on|process|fulfil|fulfill|action) (?:your|this|the) request"
_CANNOT = rf"we (?:are (?:unable|not able) to|cannot|can not) (?:act|{_TO_ACT})"
_KNOW_BY = (
    r"(?:your )?(?:(?:full |first and last |first |last )?names?|e-?mail(?: address(?:es)?)?)"
)
_WE_KEEP = r"(?:hold|maintain|collect|store|keep)"
_KEEPS_NO_NAMES = re.compile(
    rf"(?:we|our systems) do not (?:generally |currently )?{_WE_KEEP} (?:any )?(?:traditional |"
    rf"directly identifying |personal )?(?:information|data|identifiers|details),? "
    rf"(?:such as|like) {_KNOW_BY}(?:(?:,| or| and|, or) {_KNOW_BY}){{0,3}}"
)
_NOTHING_WITHOUT_IT = re.compile(
    rf"(?:in the absence of|without) (?:such (?:an )?identifiers?|(?:this|that) identifier),? "
    rf"{_CANNOT}"
)
_WANTS_A_DEVICE_ID = re.compile(
    rf"(?:to {_TO_ACT},? )?we (?:need|require|would need) (?:your|the|a) {_A_DEVICE_ID}"
    rf"(?: to (?:act|{_TO_ACT}))?"
)
_PLEASE_SEND_ONE = re.compile(rf"please (?:provide|send)(?: us(?: with)?)? your {_A_DEVICE_ID}")
_NOTHING_WITHOUT_ONE = re.compile(
    rf"(?:in the absence of|without) (?:your|an?|this|that|such an?) {_A_DEVICE_ID},? {_CANNOT}|"
    rf"{_CANNOT} without (?:your|an?|this|that|such an?) {_A_DEVICE_ID}"
)


# A confidentiality or company footer: it opens as one, and every word in it is a footer's word.
# None of them can speak of the person's data, account or request, or of what "we" did with it.
_FOOTER_OPENS = re.compile(
    r"(?:confidentiality(?: notice)?:? |disclaimer:? |important:? )?(?:(?:the )?(?:contents?|"
    r"information)(?: (?:of|in))? )?this (?:e-?mail|message|communication|transmission)\b|"
    r"if you (?:are not the (?:intended |named )?(?:recipient|addressee)|(?:have )?received? this "
    r"(?:e-?mail|message) (?:in error|by mistake))\b"
)
_FOOTER_WORDS = _words(
    "a addressed addressee addressees advise all and any are as attached attachment "
    "attachments be by communication confidential confidentiality contain contains contents copy "
    "copying delete disclaimer disclose disclosure disseminate dissemination distribute "
    "distribution do e-mail email emails entity error for from have if immediately "
    "in individual individuals information intended is it its legally mail may message mistake "
    "must named not notice notify of on only or originator person please prohibited privileged "
    "private receive received recipient recipients sender should so solely strictly "
    "system taken than that the them then therefore they this to together transmission transmitted "
    "unauthorised unauthorized use whom with within you"
)
_FOOTER_TOPICS = _words("confidential privileged recipient recipients addressee addressees")
# In a footer these speak only of the email having gone astray, or of what its reader mustn't do.
# Only as an "if": "you are not the intended recipient", said as a fact, is an answer to somebody
# else.
_ASTRAY = re.compile(
    r"\b(?:if|should) you (?:have )?receive[d]? (?:(?:this|the) "
    r"(?:e-?mail|message|communication|transmission) |it )?(?:in error|by mistake)\b|"
    r"\bif you are not (?:the|an) (?:intended |named )?(?:recipient|addressee)\b|"
    r"\b(?:do|must|may|should) not (?:copy|disclose|distribute|disseminate|use)\b|"
    r"\bby (?:return(?: of)?|reply)(?: e-?mail)?\b"
)
_ABOUT_ITSELF = _words("error mistake not")
# "Acme Ltd is registered in England and Wales, company number 01234567."
_COMPANY = re.compile(
    r"(?P<name>.{0,60}?)(?:,? is)?(?: a company)? ?registered in (?:england|scotland|wales|"
    r"northern ireland|ireland)(?: (?:and|&) wales)?"
    r"(?:[,.]? (?:with |under )?(?:(?:company|registered|registration) )?(?:number|no)[.:]? ?"
    r"[a-z]{0,2}\d{4,10})?|registered (?:office|address)(?: is)?:? (?P<address>.{5,100})",
    re.I,
)

# The company's name isn't one that a reply's own words are made of (`company_name`).
_TOO_PLAIN = _words(
    "account accounts all almost although anonymised any apart archive archived attached "
    "awaiting backup because been before billing blocked but cannot closed completed "
    "conditional continued continues customer customers data declined deferred delete deleted "
    "deletion denied details did do does elsewhere email emails erased erasure everyone "
    "everything except excluded excluding exempt exemption failed final finished following full "
    "gdpr group held hold holding holds however i if in incomplete information invoice invoices "
    "is it keep kept later legal limited live ltd mail main marketing maybe most my name names "
    "needed never new no nobody none nor not nothing now of old once one only open order orders "
    "other our outstanding overleaf part partial partially partly partner partners payment "
    "pending people person personal plc postponed preserved privacy processed processor profile "
    "profiles protection purchase queued record records refused regrettably rejected remain "
    "remaining remains removal removed request requests required restricted retained retention "
    "review sadly saved scheduled see service services site sites some someone something still "
    "stored subject support system systems tax team than the then these this though transaction "
    "transactions uk unable under unfortunately unless unsuccessful until us waiting was we "
    "website websites were when where will with withheld without yes yet you your yours "
)
_GREETING = re.compile(
    r"(?:Dear|Hi|Hello|Hey|Good (?:morning|afternoon|evening)|dear|hi|hello)"
    r"(?P<whom>(?: [\w.'@+-]+){0,5})"
)
_BARE_GREETING = re.compile(r"[A-Z][a-z'-]+(?<!ly)(?: [A-Z][a-z'-]+)?,")  # "Sam,", first of all
_GREETED = _words(
    "all there sir madam or customer user team data subject and to whom mr mrs ms miss mx dr test"
)

_MAIL = re.compile(r"<?(?:mailto:)?[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}>?")
_URL = re.compile(
    r"<?\b(?:https?://[^\s<>\"')\]]{1,500}|www\.[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}(?:/[^\s<>]*)?)>?",
    re.I,
)
_SPELLED = (
    (re.compile(r"\bwon't\b"), "will not"),
    (re.compile(r"\bcan't\b"), "cannot"),
    (re.compile(r"n't\b"), " not"),
    (re.compile(r"'ll\b"), " will"),
    (re.compile(r"'re\b"), " are"),
    (re.compile(r"'ve\b"), " have"),
    (re.compile(r"\bi'm\b"), "i am"),
    (re.compile(r"\b(there|that|it)'s\b"), r"\1 is"),
    (re.compile(r"\bcan not\b"), "cannot"),
    (re.compile(r"\bart(?:icle)?\. ?(?=\d)"), "article "),
)
_UNDERLINE = re.compile(r"^[\s*_=~-]*$")
_ENDS = re.compile(r"(?<=[.!?])\s+|\n[^\S\n]*\n\s*")


_FIRM = re.compile(r"[ ,]+(?:ltd|limited|plc|inc|llc|llp|gmbh|uk|group)\.?$", re.I)


def company_name(headers: Message | None, company: str = "") -> re.Pattern[str] | None:
    """The company's own name, however it is spaced. So "Orbit's systems" are theirs, and
    "Mailer's systems", where only a copy was, aren't.

    `company`: the name on the case, which the sender can't choose. The address the reply came
    from may only shorten that ("orbitads.example" for "Orbit Ads Media"), as a help desk's own
    address would otherwise make the help desk the company. With no name on the case, which the
    app always gives, the address is all there is to go by."""
    words = company.replace("\u2019", "'").split("(")[0].strip()[:80]
    while _FIRM.search(words):
        words = _FIRM.sub("", words)
    parts = re.findall(r"[\w']+", words.lower())
    whole = "".join(parts)
    label = _sent_by(headers)
    known = []
    # Not one that is made of a reply's own words: in "Your Data", or "Marketing", a sentence
    # could lose what it says.
    if len(whole) >= 3 and not all(p in names.COMMON or p in _TOO_PLAIN for p in parts):
        known.append(r"(?: ?[.,/&-] ?| (?:and|&) | )".join(map(re.escape, parts)))
    if 3 <= len(label) <= 40 and label not in names.COMMON and label not in _TOO_PLAIN:
        letters = re.sub(r"[^a-z0-9]", "", whole)
        if not company.strip() or letters.startswith(label):
            known.append(r"[ -]?".join(label))
    if not known:
        return None
    return re.compile(rf"(?<![\w-])(?:{'|'.join(known)})(?![\w-])", re.I)


def _sent_by(headers: Message | None) -> str:
    """The name in the address it came from: "orbitads" of "privacy@mail.orbit-ads.example"."""
    if headers is not None:
        for name, value in headers.raw_items():
            if name.lower() == "from":
                found = re.findall(r"@([\w.-]{3,200})", str(value)[:1000])
                label = registrable(found[-1].lower().strip(".")).split(".")[0] if found else ""
                return re.sub(r"[^a-z0-9]", "", label)
    return ""


def said(
    text: str, headers: Message | None = None, company: str = "", own: Iterable[str] = ()
) -> frozenset[str]:
    """What a company's own words plainly say of ALL the person's data: `DELETED`,
    `NOTHING_HELD`, `SUPPRESSED`. Empty unless every sentence is understood."""
    return frozenset(kind for kind, _sentence in answers(text, headers, company, own))


@dataclass(frozen=True)
class _Known:
    """What one reply is read against."""

    name: re.Pattern[str] | None  # the company's
    own: frozenset[str]  # the words of the person's own names
    today: date
    receipt: bool = False  # only what a receipt says is known, and no answer
    device: bool = False  # and what one says that can find people only by a device ID


def only_a_receipt(
    text: str, headers: Message | None = None, company: str = "", own: Iterable[str] = ()
) -> bool:
    """Whether the whole reply says that they have the request, or are away, and nothing else:
    every sentence in it is one known to ask for nothing and to settle nothing."""
    return bool(answers(text, headers, company, own, receipt=True))


def only_by_device(said: Iterable[str]) -> bool:
    """Whether what a reply is made of (`answers`, with `device`) says that they can't look anyone
    up without a device ID, and doesn't ask the person to send it. Wanting one isn't enough, nor
    is keeping no names."""
    said = set(said)
    if ASKS_FOR_DEVICE in said:
        return False
    return CANT_WITHOUT in said or {WANTS_DEVICE, CANT_WITHOUT_IT} <= said


def _about_a_device(flat: str) -> str | None:
    flat = flat.replace("n't ", " not ")
    if _NOTHING_WITHOUT_ONE.fullmatch(flat):
        return CANT_WITHOUT
    if _NOTHING_WITHOUT_IT.fullmatch(flat):
        return CANT_WITHOUT_IT
    if _PLEASE_SEND_ONE.fullmatch(flat):
        return ASKS_FOR_DEVICE
    if _WANTS_A_DEVICE_ID.fullmatch(flat):
        return WANTS_DEVICE
    return NO_NAMES if _KEEPS_NO_NAMES.fullmatch(flat) else None


def answers(
    text: str,
    headers: Message | None = None,
    company: str = "",
    own: Iterable[str] = (),
    *,
    receipt: bool = False,
    device: bool = False,
) -> tuple[tuple[str, str], ...]:
    (
        """The same, each with the sentence that says it. `own`: the person's names and email
    addresses. "Nothing held for" any other address says nothing about them. `receipt`: read as
    one (`only_a_receipt`), where an answer is as unknown as anything else. `device`: and as one
    that says they can find people only by a device ID."""
        ""
    )
    own = [o.strip().lower() for o in own]
    mine = {o for o in own if "@" in o}
    known = _Known(
        company_name(headers, company),
        frozenset(w for o in own if "@" not in o for w in o.replace(".", " ").split()),
        _written_on(headers),
        receipt or device,
        device,
    )

    def address(found: re.Match[str]) -> str:
        plain = found.group().strip("<>").lower().removeprefix("mailto:")
        return "@mine" if plain in mine else "@mail"

    if odd_shape(_unmarked(line)[0] for line in text.splitlines()):
        return ()
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u00a0", " ")
    text = re.sub(r"@(?=(?:co|mail|mine|url)\b)", "@ ", text)  # ours alone to write
    text = _URL.sub("@url", _MAIL.sub(address, text))
    found: list[tuple[str, str]] = []
    stop_at = time.thread_time() + MAX_SECONDS  # its own, however busy the computer is
    signed = under_way = False
    may_name = True  # one person signs, straight after the sign-off
    for i, paragraph in enumerate(_ENDS.split(text.strip())):
        lines = [" ".join(line.split()) for line in paragraph.splitlines()]
        lines = [line for line in lines if not _UNDERLINE.match(line)]
        if len(lines) > MAX_LINES:
            return ()
        if i == 0 and len(lines) == 1 and _is_bare_greeting(lines[0], known):
            continue
        # "Tom", and under it the company's own name: signed, with no "regards" before it.
        signed = signed or (
            known.name is not None
            and len(lines) == 2
            and bool(known.name.match(lines[1]))
            and all(names.is_signature(line, known.name) for line in lines)
        )
        at = 0
        while at < len(lines):
            # The longest run of lines that makes one known sentence. A sentence that has lost
            # its end leaves that end behind, and it is no sentence.
            for end in range(min(len(lines), at + MAX_WRAPPED), at, -1):
                sentence = " ".join(lines[at:end])
                kinds = _one(sentence, known, signed, end == at + 1, may_name)
                if kinds is not None:
                    break
            else:
                return ()
            found += [(kind, sentence) for kind in kinds]
            # Nobody signs before they have said anything: "Thank you." may open a reply.
            signed = signed or (bool(found) and _signs_off(lines[at]))
            if signed:
                # "J." is cut from "Smith" as a sentence would be: the two are one name.
                initials = may_name and _INITIALS.fullmatch(sentence) is not None
                may_name = initials or bool(_PARTING.fullmatch(lines[at]))
            under_way = under_way or bool(_UNDER_WAY.search(sentence.lower()))
            at = end
            if time.thread_time() > stop_at:
                return ()
    if (
        under_way
        and not known.receipt
        and not any(
            kind == NOTHING_HELD or _SAYS_GONE.search(_flat(sentence, known.name))
            for kind, sentence in found
        )
    ):
        return ()
    return tuple(found)


def _written_on(headers: Message | None) -> date:
    """The day the reply was written, as far as it can be: its own date, or today if it has
    none that can be read, or one that is still to come."""
    now = clock.now()
    if headers is not None:
        for name, value in headers.raw_items():
            if name.lower() == "date":
                try:
                    sent = parsedate_to_datetime(str(value)[:100])
                    # In the sender's own time zone, as the date in the reply is.
                    return min(sent.date(), now.date() + timedelta(days=1))
                except (ValueError, TypeError, OverflowError, IndexError):
                    break
    return now.date()


def _to_come(text: str, today: date) -> bool:
    """Whether a date in it is later than `today`, or can't be told not to be. One without a
    year may be next year's unless it was in the last few weeks; one in figures is read both
    ways round."""
    for found in re.finditer(_DATE, text):
        words = re.findall(r"\d+|[a-z]{3,}", found.group())
        named = [w for w in words if w[:3] in _MONTHS and w.isalpha()]
        figures = [int(w) for w in words if w.isdigit()]
        years: list[int] = []
        if named:
            month = _MONTHS.index(named[0][:3]) + 1
            pairs = [(figures[0], month)]
            years = figures[1:]
        elif figures[0] > 31:
            years, pairs = [figures[0]], [(figures[2], figures[1])]
        else:
            years, pairs = [figures[2]], [(figures[0], figures[1]), (figures[1], figures[0])]
        days = []
        for day, month in pairs:
            for year in years or (today.year - 1, today.year):
                try:
                    days.append(date(year + 2000 if year < 100 else year, month, day))
                except ValueError:
                    continue
        if not years:
            days = [d for d in days if timedelta(0) <= today - d <= JUST_GONE]
        if not days or max(days) > today:
            return True
    return False


_DAY = r"(?:(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?)"
# One word of "Mon, 2 Nov 2026 at 09:00 GMT", whatever its order. Each is tried by itself, so no
# line can be split in two ways.
_WHEN = re.compile(
    rf"{_DAY}|{_MONTH}|\d{{1,2}}(?:st|nd|rd|th)?|\d{{4}}|\d{{1,4}}[/.-]\d{{1,2}}[/.-]\d{{1,4}}|"
    r"\d{1,2}[:.]\d\d(?:[:.]\d\d)?(?:[ap]m)?|[ap]\.?m\.?|at|of|gmt|utc|bst|[+-]\d{4}",
    re.I,
)
_HEADER = re.compile(r"\W{0,3}(from|sent|von|date|to|cc|subject)\W{0,3}:(.{0,300})", re.I)
MAX_RUN = 6  # of one mark or figure: "....."
MAX_TOKEN = 60
MAX_LINE_TWICE = 3
OURS = 5  # words together that show a quoted line to be our own letter's
_RULES = frozenset("-=_*~#.\u2013\u2014\u2500")
# Nothing shows for these. The others turn the words after them round.
_UNSEEN = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad\u034f\u180e"))
_TURNING = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _unmarked(line: str) -> tuple[str, bool]:
    """A line without the ">" of a quote, and whether it had one."""
    line = " ".join(line.split())
    bare = line.lstrip("> ")
    return bare, len(bare) < len(line)


def seen(text: str) -> str:
    """What shows of a text: "" for one of blanks and invisible marks only."""
    return text.translate(_UNSEEN).strip()


def _is_rule(line: str) -> bool:
    marks = set(line) - {" "}
    return len(marks) == 1 and marks <= _RULES


def _starts_a_quote(line: str) -> bool:
    said = line.strip("- ").lower()
    return said in ("original message", "forwarded message") and line.startswith("--")


def odd_shape(lines: Iterable[str]) -> bool:
    """Whether a text is unlike anything people write to each other, so that nobody but the person
    should read it: one mark, word or line again and again, or a word without end. It takes one
    look at each letter. Every pattern here comes after it, since a pattern that can take the same
    words in two ways takes twice as long for each time they are repeated.

    `lines`: without their quote marks."""
    seen: Counter[str] = Counter()
    said: set[tuple[str, ...]] = set()
    sentence: list[str] = []
    used: Counter[str] = Counter()
    for line in lines:
        if not line or _is_rule(line) or _starts_a_quote(line):
            continue
        seen[line] += 1
        if seen[line] > MAX_LINE_TWICE or not _TURNING.isdisjoint(line):
            return True
        run, last = 0, ""
        for mark in line:
            run = run + 1 if mark == last else 1
            last = mark
            if run > MAX_RUN and not mark.isalpha():
                return True
        for token in line.lower().split():
            if len(token) > MAX_TOKEN and not token.lstrip("<(").startswith(
                ("http://", "https://")
            ):
                return True
            sentence.append(token)
            if token[-1] in ".!?" or len(sentence) >= MAX_SENTENCE:
                # The plain text and the HTML of one email say each sentence twice: once counts.
                if (whole := tuple(sentence)) not in said:
                    said.add(whole)
                    used.update(whole)
                sentence = []
    used.update(sentence)
    return any(n > MAX_SAME for n in used.values())


class _Letter:
    """Our own letters' words, to know them when they're quoted back."""

    def __init__(self, text: str) -> None:
        lines = [" ".join(line.split()) for line in text.splitlines()]
        self.subjects = {
            _bare(_untagged(line[8:])) for line in lines if line.lower().startswith("subject:")
        }
        self.lines = {bare for line in lines if (bare := _bare(line))}
        words = [word for line in lines for word in _bare(line).split()]
        self.runs = {tuple(words[i : i + OURS]) for i in range(len(words) - OURS + 1)}

    def among(self, lines: list[str]) -> list[bool]:
        """Which of these lines, one after another, are ours: a whole line of a letter, or words
        that stand together in one, `OURS` or more, wherever the quote breaks them."""
        words, where = [], []
        for i, line in enumerate(lines):
            for word in _bare(line).split():
                words.append(word)
                where.append(i)
        ours = [False] * len(words)
        for i in range(len(words) - OURS + 1):
            if tuple(words[i : i + OURS]) in self.runs:
                ours[i : i + OURS] = [True] * OURS
        found = [True] * len(lines)
        for i, mine in zip(where, ours, strict=True):
            found[i] = found[i] and mine
        known = set(where)
        return [
            _bare(line) in self.lines or (found[i] and i in known) for i, line in enumerate(lines)
        ]


def their_words(
    text: str,
    letters: str | None = None,
    *,
    receipt: bool = False,
    own: Iterable[str] = (),
    name: re.Pattern[str] | None = None,
) -> str | None:
    """Every line of an email that isn't our own letter's, quoted back, or what a mail program
    puts above that. A quoted line that isn't ours is read as theirs: people answer between the
    lines, and set their own words in like a quote. None if nobody should read it (`odd_shape`).

    `letters`: the words of our letters. Without them no quoted line can be told to be ours.
    `receipt`: what stands above a quote may name only the person (`own`) and the company
    (`name`), as "On Monday Remit Funds wrote:" is a demand."""
    ours = _Letter(letters or "")
    marked = [_unmarked(line) for line in text.translate(_UNSEEN).splitlines()]
    lines = [line for line, _quoted in marked]
    mine = ours.among(lines)
    if odd_shape("" if own else line for line, own in zip(lines, mine, strict=True)):
        return None
    if any(len(line) > MAX_SENTENCE * 4 for line in lines):
        return None
    kept: list[str] = []
    below = False  # nothing marks what Outlook quotes: it stands under a heading, to the end
    at = 0
    while at < len(lines):
        if heading := _heading(lines[at : at + 12], ours):
            if receipt and not _names_only_us(lines[at : at + heading], ours, own, name):
                return None
            below = True
            kept.append("")
            at += heading
            continue
        line, quoted = marked[at]
        below = below or (mine[at] and _bare(line) == "to the data protection officer")
        if _is_rule(line) or ((quoted or below) and mine[at]):
            line = ""
        elif quoted != (at > 0 and marked[at - 1][1]):
            kept.append("")  # not one sentence with what stands outside the quote
        kept.append(line)
        at += 1
    return "\n".join(kept)


def _heading(lines: list[str], ours: _Letter) -> int:
    """How many of these lines are what a mail program puts above an email it quotes."""
    if is_attribution(lines[0]):
        return 1
    if lines[0].lower().startswith("on ") and is_attribution(" ".join(lines[:2])):
        return 2
    bare = _starts_a_quote(lines[0])
    seen: set[str] = set()
    at = int(bare or _is_rule(lines[0]))
    while at < len(lines):
        found = _HEADER.fullmatch(lines[at])
        if found is None:
            if lines[at] or seen:
                break
        elif not _header_value(found[1].lower(), found[2].strip(" *"), ours):
            break
        else:
            seen.add(found[1].lower())
        at += 1
    if seen & {"from", "von"} and len(seen) >= 3:
        return at
    return 1 if bare else 0


def _names_only_us(
    lines: list[str], ours: _Letter, own: Iterable[str], name: re.Pattern[str] | None
) -> bool:
    """Whether what a mail program put above a quote names nobody but the person and the company,
    and our own letter's subject."""
    known = {word for o in own for word in re.findall(r"[^\W\d_]+", o.lower())}
    if not known:
        return True  # nobody has said who the person is, which the app always does
    for line in lines:
        header = _HEADER.fullmatch(line)
        words = header[2] if header else line
        if header and header[1].lower() == "subject":
            if _bare(_untagged(words)) not in ours.subjects:
                return False
            continue
        words = _MAIL.sub(" ", name.sub(" ", words) if name else words)
        for word in re.findall(r"[^\s,<>()\"':;*\[\]-]+", words):
            if not (word.lower() in known | {"on", "wrote", "you", "we"} or _WHEN.fullmatch(word)):
                return False
    return True


def _header_value(name: str, value: str, ours: _Letter) -> bool:
    """Whether that is all a line of the quoted email's own heading says."""
    if name == "subject":
        return _is_plain_subject(value, ours, None)
    if name in ("sent", "date"):
        return all(_WHEN.fullmatch(word) for word in value.replace(",", " ").split())
    people = re.split(r"[;,]", _MAIL.sub(" ", value))
    return all(names.is_mailbox(who.strip(" <>\"'()[]")) for who in people[:10])


def is_attribution(line: str) -> bool:
    """ "On Mon, 2 Nov 2026 at 09:00, Sam Carter <sam@example.org> wrote:", and nothing else."""
    words = line.replace(",", " ").split()
    if len(line) > 300 or len(words) < 4 or words[0].lower() != "on" or words[-1] != "wrote:":
        return False
    at = 1
    while at < len(words) - 1 and _WHEN.fullmatch(words[at]):
        at += 1
    who = _MAIL.sub(" ", " ".join(words[at:-1])).strip(" <>\"'()[]")
    if at == 1 or at == len(words) - 1:
        return False
    return who.lower() in ("you", "we") or names.is_signature(who)


# What mail programs put before a subject, and the tags of a help desk: figures, and one word that
# says what they number. Any other tag ("[on hold]") is read as words.
_REPLIED = re.compile(r"\s{0,3}(?:re|fwd?|aw|sv|wg|tr)(?:\s?:|$)", re.I)
_OUR_TAG = re.compile(r"\[ref stl(?:-[0-9a-f]{4,8}){1,2}\]|\bstl-[0-9a-f]{8}\b(?!-)", re.I)
_TAGGED = re.compile(
    r"[(\[](?:(?:ticket|case|request|ref|id)[ :]{0,2})?#?\d[\d-]{1,20}[)\]]|"
    r"(?<![\w-])(?:(?:ticket|case|request|ref|id)[ :]{0,2}#?|#)\d[\d-]{1,20}(?![\w/-])",
    re.I,
)
MAX_SUBJECT = 400
# The request, named and no more: "Your data deletion request".
_ABOUT_THE_REQUEST = re.compile(
    r"(?:(?:confirmation of|about|regarding) )?(?:(?:your|my|the|our|a|an) )?"
    r"(?:(?:gdpr|data|personal data|privacy|erasure|deletion|removal|dsar|dsr|formal|uk) ){0,4}"
    r"(?:request|message|enquiry|inquiry|e-?mail|letter|complaint|case|ticket|erasure|deletion|"
    r"removal|gdpr|dsar|dsr|reply|response|confirmation)(?: (?:request|confirmation))?"
    r"(?: (?:to|from|with) @co)?(?: ?-? ?(?:complete|completed))?"
)


def _untagged(subject: str) -> str:
    rest = subject.strip()
    while found := _REPLIED.match(rest):
        rest = rest[found.end() :]
    return " ".join(_TAGGED.sub(" ", _OUR_TAG.sub(" ", rest)).split())


def _is_plain_subject(subject: str, ours: _Letter, name: re.Pattern[str] | None) -> bool:
    """Whether a subject says nothing by itself: our own letter's, or one that only names the
    request, with the tags above."""
    if len(subject) > MAX_SUBJECT or odd_shape([" ".join(subject.split())]):
        return False
    rest = _untagged(subject)
    bare = _bare(rest)
    if not rest or bare in ours.subjects:
        return True
    return bool(_ABOUT_THE_REQUEST.fullmatch(_flat(rest, name).strip(" .!:-")))


def subject_says_nothing(
    subject: str,
    headers: Message | None,
    company: str,
    own: Iterable[str],
    letters: str,
) -> bool:
    """Whether the subject leaves the reply as it is. Anything in it but our own letter's subject,
    or a name for the request, is read like any other line of the reply."""
    if _is_plain_subject(subject, _Letter(letters), company_name(headers, company)):
        return True
    return len(subject) <= MAX_SUBJECT and bool(said(_untagged(subject), headers, company, own))


_SENT_BY_ITSELF = re.compile(
    r"\s{0,3}(?:automatic (?:reply|response)|auto(?:mated)?[ -]?(?:reply|response)|"
    r"out of (?:the )?office)(?:\s?:|\s?$)",
    re.I,
)
_IN_BRACKETS = re.compile(
    rf"[\[(](?:(?:ticket|case|ref(?:erence)?|request)[ :#]{{0,3}})?({_CODE})[\])]", re.I
)
_OF_AN_OUTCOME = re.compile(
    # With nothing before it: "CaseCompleted" says it too.
    r"(?:complet|confirm|closed|closure|done|resolved|deleted|erased|removed)"
)
_RECEIPT_SUBJECT = re.compile(
    rf"(?:{_ASKED}|(?:data |privacy |erasure |deletion |subject )*(?:request|ticket|e-?mail|"
    rf"message|enquiry)) (?:has been |was )?received|"
    rf"(?:request )?acknowledge?ment(?: of {_ASKED})?|"
    rf"we have received {_ASKED}|thank you for (?:contacting us|{_ASKED})"
)


def receipt_subject(
    subject: str, headers: Message | None, company: str, own: Iterable[str], letters: str
) -> bool:
    """`subject_says_nothing`, for a receipt: it may say that it is one too."""
    if len(subject) > MAX_SUBJECT:
        return False
    if _bare(_untagged(subject)) in _Letter(letters).subjects:
        return True
    if _OF_AN_OUTCOME.search(subject.lower()):
        return False
    rest = _SENT_BY_ITSELF.sub(" ", subject, count=1)
    if _is_plain_subject(rest, _Letter(letters), company_name(headers, company)):
        return True
    rest = _IN_BRACKETS.sub(lambda tag: " " if _plain_code(tag[1]) else tag[0], _untagged(rest))
    rest = " ".join(rest.split())
    return (
        not rest
        or _RECEIPT_SUBJECT.fullmatch(_flat(rest, None).strip(" .!:-")) is not None
        or _is_plain_subject(rest, _Letter(letters), company_name(headers, company))
    )


def _bare(text: str) -> str:
    """Words only, with none of what a mail program adds to them."""
    text = re.sub(r"<(?:mailto|https?):[^<>\s]{1,500}>", " ", text)
    return " ".join(re.findall(r"[\w@]+", text.lower()))


_PARTING = re.compile(rf"{_SIGN_OFF}[,.! ]{{0,3}}", re.I)
_INITIALS = re.compile(r"(?:[A-Z]\. ?){1,3}")


def _signs_off(line: str) -> bool:
    return bool(re.match(rf"{_SIGN_OFF}(?:[,.!]|$)", line, re.I))


def _one(
    sentence: str, known: _Known, signed: bool, one_line: bool = True, may_name: bool = True
) -> frozenset[str] | None:
    """What one sentence says, or None if it isn't known. `signed`: it stands after a sign-off.
    Each line of a signature stands by itself (`one_line`), and only the first may give a
    person's name (`may_name`): a second is as likely to be a caveat in words nobody knows."""
    if len(sentence) > MAX_SENTENCE or _goes_round(sentence):
        return None
    greeting = _GREETING.match(sentence)
    if greeting and _is_greeted(greeting["whom"], known):
        rest = sentence[greeting.end() :]
        if not rest.strip(" ,.!:-"):
            return frozenset()
        if rest[0] in ",!":
            sentence = rest[1:].strip()
    if signed and one_line and known.receipt and _is_team(sentence, known):
        return frozenset()
    if signed and one_line and not known.receipt:
        people = names.people_in(sentence, known.name)
        if people is not None and people <= int(may_name):
            return frozenset()
    parting = re.match(rf"{_SIGN_OFF}(?:[,.!] ?|$)", sentence, re.I)
    if parting and one_line and known.receipt:
        rest = sentence[parting.end() :]
        if not rest.strip(" ,.!") or _is_team(rest, known):
            return frozenset()
    elif parting and one_line:
        people = names.people_in(sentence[parting.end() :], known.name)
        if people is not None and people <= 1:
            return frozenset()
    flat = _flat(sentence, known.name)
    asks = flat.endswith("?")
    flat = flat if asks else flat.rstrip(".! ")
    if known.receipt:
        if _NOT_IN_A_RECEIPT.fullmatch(flat) or not _same_twice(flat):
            return None
        if _ONLY_RECEIVED.fullmatch(flat):
            codes = re.findall(rf"(?<![\w/-]){_CODE}", flat)
            return frozenset({RECEIPT}) if all(map(_plain_code, codes)) else None
        if known.device and not asks and (about := _about_a_device(flat)):
            return frozenset({about})
        if _ALSO_HARMLESS.fullmatch(flat) or _RECEIPT_FOOTER.fullmatch(flat):
            return frozenset()
    harmless = _HARMLESS.fullmatch(flat)
    if harmless is not None and harmless["code"]:
        is_one = _plain_code if known.receipt else names.is_code
        return frozenset() if is_one(harmless["code"]) else None
    if harmless:
        return frozenset()
    if known.receipt:
        return None
    if _is_footer(flat) or _is_company_line(sentence, known):
        return frozenset()
    if asks or not _ANSWER.fullmatch(flat):
        return None
    if any(not _by_the_company(flat, held.start()) for held in _IT_HELD.finditer(flat)):
        return None
    kinds = {_how(found.group()) for found in _SAYS_DELETED.finditer(flat)}
    if SUPPRESSED in kinds and not _SAYS_GONE.search(flat.replace("suppressed", "kept")):
        kinds = {SUPPRESSED}  # "we have completed your request and suppressed your data"
    if _SAYS_NOTHING.search(flat):
        kinds.add(NOTHING_HELD)
    if kinds and (_to_come(flat, known.today) or _LATER.search(flat)):
        return None  # "deleted on" a day still to come
    return frozenset(kinds)


def _is_team(line: str, known: _Known) -> bool:
    """A signature that can be told from a demand: a team, a job or the company. "Remit Funds" has
    the shape of a person's name, and nothing says that it isn't one."""
    if names.is_contact(line.strip(" ,")):
        return True
    line = known.name.sub("@co", line) if known.name else line
    pieces = [piece.split() for piece in re.split(r"[,|]| - ", line.strip(" ,.")) if piece.strip()]
    return bool(pieces) and all(words == ["@co"] or names.is_job(words) for words in pieces)


_NUMBERS = dict(
    zip(
        ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"],
        range(1, 11),
        strict=True,
    ),
    a=1,
    fourteen=14,
    twenty=20,
    thirty=30,
)


def _same_twice(flat: str) -> bool:
    """Whether "thirty (30)" has the same number in both places, wherever there are two."""
    return all(
        _NUMBERS.get(first, int(first) if first.isdecimal() else None) == int(second)
        for first, second in re.findall(r"(\w+) \((\d{1,3})\)", flat)
    )


def _plain_code(code: str) -> bool:
    """A reference of a kind everybody uses, or a plain number or date: "ID-PLS-2" isn't one."""
    return bool(_A_REFERENCE.fullmatch(code))


_A_REFERENCE = re.compile(
    r"#?\d[\d/-]*(?:st|nd|rd|th)?|stl(?:-[0-9a-f]{4,8}){1,2}|"
    r"#?(?:ref|req|case|dsar|sar|dsr|gdpr|ticket|inc|cs|er|sr)[-/]?\d[\d/-]*",
    re.I,
)


def _how(claim: str) -> str:
    """Whether one clause says "suppressed" and no more. Another verb elsewhere in the sentence
    ("we have completed a search and...") doesn't make it a deletion."""
    return SUPPRESSED if "suppressed" in claim and not _GONE_FOR_GOOD.search(claim) else DELETED


def _flat(sentence: str, name: re.Pattern[str] | None) -> str:
    flat = sentence.lower()
    for pattern, words in _SPELLED:
        flat = pattern.sub(words, flat)
    if name is not None:
        flat = name.sub("@co", flat)
    return " ".join(flat.split())


def _goes_round(sentence: str) -> bool:
    """No sentence anybody means says one word this often. A pattern that can take the same words
    in two ways takes twice as long for each time they are repeated, and nothing can stop it once
    it has begun: so such a text never reaches one."""
    words = re.findall(r"[^\W_]+|[^\w\s]", sentence.lower())
    return any(n > MAX_SAME for n in Counter(words).values()) or any(len(w) > 60 for w in words)


def _by_the_company(flat: str, held: int) -> bool:
    """Whether the "it" of "the data it held" (at `held`) is the company, named before it."""
    return any(_CO_DELETED.fullmatch(flat, m.start(), held) for m in re.finditer("@co", flat))


def _is_greeted(whom: str, known: _Known) -> bool:
    """The person, or nobody in particular. An answer to "Dear Mrs Jones" is hers. Where nobody
    has said who the person is, which the app always does, any name of three words will do."""
    names_ = [w for w in whom.split() if w.lower().strip(".") not in _GREETED]
    if len(names_) > names.MAX_NAMES + 1:
        return False
    for word in names_:
        low = word.lower().strip(".")
        mine = low in known.own or (len(low) == 1 and any(w.startswith(low) for w in known.own))
        if not mine and (known.own or not names.is_name(word)) and word != "@mine":
            return False
    return True


def _is_bare_greeting(line: str, known: _Known) -> bool:
    return bool(_BARE_GREETING.fullmatch(line)) and _is_greeted(line.rstrip(","), known)


def _is_footer(flat: str) -> bool:
    opens = _FOOTER_OPENS.match(flat)
    # "This message is in error", "do not rely on it": only a few set phrases may say either.
    words = set(re.findall(r"[\w'-]+", _ASTRAY.sub(" ", flat))) if opens else set()
    if opens is None or not words <= _FOOTER_WORDS - _ABOUT_ITSELF:
        return False
    words |= set(re.findall(r"[\w'-]+", flat))
    return flat.startswith("if you") or bool(words & _FOOTER_TOPICS)


def _is_company_line(sentence: str, known: _Known) -> bool:
    found = _COMPANY.fullmatch(sentence.rstrip(". ")) if len(sentence) < 250 else None
    if found is None:
        return False
    if found["address"]:
        return names.is_address(found["address"])
    return names.is_company(found["name"] or "", known.name)
