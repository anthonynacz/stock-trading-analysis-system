"""What a headline is about, for the label and colour on the page. Display only: nothing here is scored.

The stored `category` cannot be shown as it is. Its keywords match inside other words ("eps" in "steps", "sec" in
"second") and MACRO is also what a headline gets when nothing matched. This reads whole words from the headline."""
from __future__ import annotations

import re

UPGRADE, DOWNGRADE, TARGET_UP, TARGET_DOWN = "UPGRADE", "DOWNGRADE", "TARGET_UP", "TARGET_DOWN"
ANALYST, EARNINGS, GEOPOLITICAL, ECONOMY = "ANALYST", "EARNINGS", "GEOPOLITICAL", "ECONOMY"
DEAL, INSIDER, LEGAL, PRODUCT, OTHER = "DEAL", "INSIDER", "LEGAL", "PRODUCT", "OTHER"


def _re(words: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{words})\b", re.I)


_GRADE = (r"(?:strong[\s-])?(?:buy|sell)|hold|neutral|over-?weight|under-?weight|equal[\s-]?weight|out-?perform|"
          r"under-?perform|(?:market|sector|peer)[\s-]?perform|sector[\s-]?weight|in-?line")
# "upgrade" is also what a network or a phone gets: a rating word has to be in the headline too
_RATING_CONTEXT = _re(rf"{_GRADE}|analysts?|rating|rated|price\s+targets?|stocks?|shares|wall\s+street|"
                      r"goldman(?:\s+sachs)?|morgan\s+stanley|jpmorgan|jp\s?morgan|j\.p\.\s?morgan|bank\s+of\s+america|bofa|citi(?:group)?|"
                      r"barclays|ubs|wells\s+fargo|deutsche\s+bank|jefferies|bernstein|evercore|mizuho|raymond\s+james|"
                      r"baird|wolfe|argus|truist|stephens|btig|rbc|bmo|scotiabank|broker(?:age)?s?|"
                      r"piper\s+sandler|needham|oppenheimer|stifel|keybanc|wedbush|rosenblatt|hsbc|td\s+cowen|zacks")
_UP = re.compile(rf"\bupgrade[sd]?\b|\b(?:raise[sd]?|lift(?:s|ed)?|boost(?:s|ed)?)\s+(?:\S+\s+){{1,5}}to\s+(?:{_GRADE})\b", re.I)
_DOWN = re.compile(rf"\bdowngrade[sd]?\b|\b(?:cuts?|lower(?:s|ed)?)\s+(?:\S+\s+){{1,5}}to\s+(?:{_GRADE})\b", re.I)
_NOT_A_RATING = _re(r"credit|debt|bond|bbb|earnings\s+(?:up|down)grades?|moody's|fitch|s&p\s+global\s+ratings|gdp|sovereign")
_TARGET = r"(?:price\s+(?:target|objective|forecast)s?|(?:stock\s+)?targets?|\bPT\b)"
_MORE = r"(?:raise[sd]?|raising|lift(?:s|ed)?|boost(?:s|ed)?|hike[sd]?|increase[sd]?|higher)"
_LESS = r"(?:cuts?|cutting|lower(?:s|ed)?|trim(?:s|med)?|slash(?:es|ed)?|reduce[sd]?|decrease[sd]?)"
_GAP = r"(?:[^,;:]{0,45}?)"
_TARGET_UP = re.compile(rf"\b{_MORE}\b{_GAP}\b{_TARGET}|\b{_TARGET}\s+(?:is\s+|was\s+)?{_MORE}\b", re.I)
_TARGET_DOWN = re.compile(rf"\b{_LESS}\b{_GAP}\b{_TARGET}|\b{_TARGET}\s+(?:is\s+|was\s+)?{_LESS}\b", re.I)
_MONEY = r"(?:[A-Z]{0,3}[$€£]|GBP|EUR)\s?([\d,]+(?:\.\d+)?)"
_TO_FROM = re.compile(rf"\btarget\b.*?\bto\s+{_MONEY}\s+from\s+{_MONEY}", re.I)      # "Adjusts Price Target to $390 From $440"
_ANALYST = _re(rf"analysts?|price\s+(?:target|objective)s?|(?:initiates?|initiated|resumes?|reiterates?|maintains?|starts?)\s+(?:\S+\s+){{0,4}}"
               rf"(?:coverage|{_GRADE})|(?:{_GRADE})\s+rating|stock\s+rating")
_EARNINGS = _re(
    r"eps|guidance|earnings\s+(?:beats?|miss(?:es)?|calls?|reports?|preview|dates?|season|results?|surprise|estimates?|tops?|lag|transcript|release|snapshot|today|week)|"
    r"(?:after|before|ahead\s+of|following|post|into|strong|weak|disappointing|record|upcoming|next)[\s-](?:\S+\s+)?earnings|"
    r"(?:q[1-4]|(?:first|second|third|fourth)[\s-]quarter|quarterly|full[\s-]year|fiscal(?:\s+(?:year\s+)?\d{4})?)\s+(?:\S+\s+){0,3}"
    r"(?:results?|earnings|revenues?|sales|profits?|loss(?:es)?)|(?:quarterly|financial)\s+results|"
    r"(?:reports?|posts?)\s+(?:\S+\s+){0,4}(?:results|earnings|revenues?|profits?|loss)|"
    r"(?:beats?|miss(?:es|ed)?|tops?|topped)\s+(?:\S+\s+){0,3}(?:estimates|expectations|forecasts?|views)|"
    r"(?:raise[sd]?|cuts?|lower(?:s|ed)?|lift(?:s|ed)?|reaffirms?|withdraws?)\s+(?:\S+\s+){0,4}(?:outlook|forecasts?)|(?:profit|sales|revenue)\s+(?:outlook|warning)")
_GEO = _re(r"tariffs?|sanctions?|export\s+(?:controls?|curbs?|bans?|restrictions?|licen[cs]es?)|trade\s+(?:war|deal|talks|truce)|"
           r"wars?|missiles?|military|invasion|ceasefire|geopolitical|iran|israel|ukraine|russia|taiwan\s+strait|strait\s+of\s+hormuz|opec\+?")
_ECON = _re(r"fed|federal\s+reserve|fomc|powell|warsh|interest\s+rates?|rate\s+(?:cuts?|hikes?)|inflation|cpi|ppi|pce|gdp|jobs\s+report|(?:non-?farm|private)\s+payrolls?|"
            r"unemployment|jobless|(?:treasury|bond)\s+yields?|treasuries|recession|consumer\s+(?:confidence|sentiment|spending)|"
            r"(?:u\.?s\.?|global|world|chinese|china's|european)\s+economy|stock\s+market(?:s)?|dow\s+jones|stock\s+futures|wall\s+street\s+(?:opens|closes|ends)|"
            r"stocks\s+(?:rise|fall|slip|slide|rally|drop|gain|climb|sink|tumble)")
_DEAL = _re(r"acqui(?:re[sd]?|ring|sition|sitions)|merger|merges?|takeover|buyout|(?:deal|agrees?|agreed|offers?|bid|talks)\s+(?:to\s+)?(?:buy|sell)|"
            r"(?:buys?|sells?|sold|bought|takes?)\s+(?:\S+\s+){0,3}stake|spin-?offs?|ipo|divest(?:s|iture|itures)?")
_INSIDER = _re(r"insiders?|(?:ceo|cfo|coo|president|director|executive|chairman|chair|officer)s?\s+(?:\S+\s+){0,4}(?:sells?|sold|buys?|bought|"
               r"purchase[sd]?|steps?\s+down|resigns?|departs?|to\s+retire|retires?)|(?:names?|appoints?|appointed)\s+(?:\S+\s+){0,5}(?:ceo|cfo|coo|president|chair\w*)|form\s+4")
_LEGAL = _re(r"lawsuits?|sue[sd]?|suing|antitrust|probe|investigations?|class\s+action|settle(?:s|d|ment)|court|judge|ftc|doj|"
             r"recalls?|fine[sd]|regulators?|subpoena")
_PRODUCT = _re(r"launch(?:es|ed)?|unveil(?:s|ed)?|introduc(?:es|ed)|debuts?|partner(?:s|ed|ship|ships)?|contracts?|supply\s+agreement|"
               r"approv(?:al|es|ed)|patents?|rolls?\s+out|collaborat(?:es?|ion)|(?:signs?|wins?|lands?|secures?|inks?)\s+(?:\S+\s+){0,5}(?:deal|orders?|agreement)")


def news_kind(headline: str | None) -> str:
    """One label per headline; the most specific reading wins (a rating change, then results, then the rest)."""
    h = (headline or "").replace("’", "'")
    rating = bool(_RATING_CONTEXT.search(h)) and not _NOT_A_RATING.search(h)
    up, down = bool(_UP.search(h)), bool(_DOWN.search(h))
    if rating and up != down:
        return UPGRADE if up else DOWNGRADE
    if rating and up and down:
        return ANALYST
    more, less = bool(_TARGET_UP.search(h)), bool(_TARGET_DOWN.search(h))
    if m := _TO_FROM.search(h):
        now, was = (float(x.replace(",", "").rstrip(".")) for x in m.groups())
        more, less = now > was, now < was
    if more != less:
        return TARGET_UP if more else TARGET_DOWN
    for kind, pattern in ((LEGAL, _LEGAL), (EARNINGS, _EARNINGS), (ANALYST, _ANALYST), (GEOPOLITICAL, _GEO), (DEAL, _DEAL),
                          (INSIDER, _INSIDER), (ECONOMY, _ECON), (PRODUCT, _PRODUCT)):
        if pattern.search(h):
            return kind
    return OTHER
