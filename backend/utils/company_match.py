"""Does a text name this company? One rule for every article-to-ticker link (utils.scoring.compute_ticker_relevance).

The old rule (until 2026-12) lower-cased the text and looked for the ticker as any word or the company name's first
word as any substring, so "buy now" was ServiceNow (NOW), "price target" was Target, "a" was Agilent (A) and every
"bank" was Bank of America. Here a company is named when the text holds one of:

1. an explicit ticker: "$NOW", "(NOW)", "NYSE: NOW";
2. a phrase that is only the company: its name of two or more words ("Bank of America"), a distinctive single
   name ("Nvidia"), or a common alternative ("Google", "TSMC"), as whole words and capitalised;
3. the bare ticker in capitals, unless it is also a word or a market acronym (NOW, ALL, CEO ...) or the whole text
   is in capitals;
4. a name that is an ordinary word (Target, Visa, Block) in a place where only a company fits: "Target's",
   "Visa Inc", "Block stock", "Gap raises", "vs. Target", or capitalised inside a sentence-case text.

Text rules only: no provider tag is trusted, because the providers' tag is often just the ticker searched for.
"""
from __future__ import annotations

import re
from functools import lru_cache

from utils.ordinary_words import ORDINARY_NAME_WORDS, ORDINARY_TICKERS

# Share-class and security descriptions some sources append to the company name.
_SECURITY = re.compile(
    r"\s+(?:(?:class|series)\s+[a-z]\b.*|(?:new\s+)?common\s+(?:stock|shares?|units?).*|capital\s+stock.*|"
    r"(?:sponsored\s+)?(?:american\s+)?depositary.*|(?:registered\s+)?ordinary\s+shares?.*|"
    r"subordinate\s+vot.*|(?:sponsored\s+)?adrs?\b.*|ads\b.*|new\s+york\s+registry.*)$", re.I)
_LEGAL = {"inc", "incorporated", "corp", "corporation", "co", "company", "companies", "ltd", "limited", "plc", "nv",
          "sa", "ag", "se", "lp", "llc", "pbc", "ab", "asa", "spa", "as", "reit", "trust", "holdings", "holding",
          "group", "and", "&", "the", "(the)", "sab", "cv", "de"}
# Trailing words the press usually drops: "Meta Platforms" -> "Meta", "Micron Technology" -> "Micron".
_DESCRIPTOR = {"technologies", "technology", "platforms", "systems", "networks", "sciences", "pharmaceuticals",
               "pharmaceutical", "pharma", "therapeutics", "semiconductor", "semiconductors", "energy", "financial",
               "services", "solutions", "software", "laboratories", "communications", "international",
               "industries", "brands", "wholesale", "entertainment", "materials", "devices", "instruments",
               "health", "healthcare", "surgical", "motors", "motor", "airlines", "labs", "interactive", "biosciences",
               "scientific", "stores", "bancorp", "resources", "petroleum", "us", "global", "digital", "medical",
               "robotics", "aerospace", "research", "bank", "wireless", "electric", "manufacturing"}
# Never a company by themselves ("U.S. Bancorp", "S&P Global").
_NO_SHORT = {"u.s", "u.s.", "us", "s&p"}
# Names the press uses that cannot be read off the legal name.
ALIASES: dict[str, tuple[str, ...]] = {
    "GOOGL": ("Google",), "GOOG": ("Google",), "DIS": ("Disney",), "LLY": ("Lilly",), "TSM": ("TSMC",),
    "JPM": ("JPMorgan", "JP Morgan", "J.P. Morgan"), "BAC": ("BofA",), "GS": ("Goldman",), "SCHW": ("Schwab",),
    "SPCX": ("SpaceX",), "MMM": ("3M",), "PG": ("P&G",), "JNJ": ("J&J",), "GM": ("GM",), "BNY": ("BNY",),
    "KO": ("Coke",), "HPQ": ("HP",), "HPE": ("HPE",), "BP": ("BP",), "BMY": ("Bristol Myers", "Bristol-Myers"),
    "BRK-B": ("Berkshire",), "BRK.B": ("Berkshire",), "PM": ("Philip Morris",), "STX": ("Seagate",),
    "DAL": ("Delta Air Lines", "Delta Airlines"), "WDC": ("Western Digital",), "AXP": ("Amex",), "XOM": ("Exxon",), "BABA": ("Alibaba",), "CRM": ("Salesforce",),
}
# The words after a short name that make it another company.
_NOT_FOLLOWED = {"GE": r"(?!\s+(?:Vernova|Health))", "HP": r"(?!\s+Enterprise)",
                 "Coca-Cola": r"(?!\s+(?:Femsa|Europacific|Consolidated|HBC))"}
# Words before a short name that make it another company.
_NOT_PRECEDED = {"southern": "norfolk"}

_AFTER = (r"(?:['’]s\b|\s+(?:inc|corp|corporation|company|co|plc|ltd|holdings|platforms|technologies)\b"
          r"|\s+(?:stock|stocks|shares?|earnings|revenues?|profits?|sales|results|investors|shareholders|ceo|cfo|"
          r"management|board|guidance|outlook|dividend|valuation|q[1-4])\b"
          r"|\s+(?:reports?|posts?|beats?|misses|tops|says|sees|expects|raises|lifts|cuts|lowers|launches|unveils|"
          r"announces|introduces|acquires|buys|sells|signs|names|appoints|hires|plans|agrees|wins|expands|opens|"
          r"partners|teams|joins|faces|sued|sues|settles|recalls|declares|completes|prices|files|warns|slumps?|"
          r"surges?|jumps?|falls|drops|slides|soars|rallies|rises|gains|tumbles|sinks|climbs|plunges|dips|"
          r"is|was|has|will|to|vs\.?|versus|among|upgraded|downgraded|rated|trades|trading|remains|stays)\b"
          r"|\s*\((?:nyse|nasdaq|[A-Z]{1,5}\)))")
_BEFORE = r"(?:\b(?:vs\.?|versus|shares\s+of|stake\s+in|upgrades?|downgrades?|initiates|buys?|acquires?)\s+)"
# "price target raised", "new visa rules", "meme coin rallies": the word itself.
_COMMON_USE = re.compile(
    r"(?:\b(?:price|earnings|stock|share|analysts?|analyst's|its|the|a|an|new|and|or|of|for|with|on|in|at|from|by|"
    r"this|that|these|key|meme|higher|lower|raised?|raises|cuts?|lowers|[a-z]+['’]s|\$?\d[\d.,%]*)\s+)$", re.I)
_ALPHANUM = "A-Za-z0-9"


def _core(name: str) -> list[str]:
    """The words of the legal name without security, legal-form and leading "The" words."""
    s = _SECURITY.sub("", " ".join(name.split()))
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"\.com\b", "", s, flags=re.I)
    words = [w.strip(",;") for w in s.split()]
    words = [w if re.fullmatch(r"(?:[A-Za-z]\.)+", w) else w.strip(".") for w in words]   # keep "U.S.", "J."
    words = [w for w in words if w]
    if words and words[0].lower() == "the":
        words = words[1:]
    while len(words) > 1 and words[-1].lower().replace(".", "") in _LEGAL:
        words.pop()
    return words


def _is_word(w: str) -> bool:
    return w.lower().removesuffix("'s") in ORDINARY_NAME_WORDS or len(w) < 3 and not w.isupper() or w.isdigit()


def _alt(phrases: set[str]) -> str:
    return "|".join(re.escape(p).replace(r"\ ", r"[\s\-]+") + next(
        (g for k, g in _NOT_FOLLOWED.items() if k == p), "") for p in sorted(phrases, key=len, reverse=True))


@lru_cache(maxsize=4096)
def _patterns(ticker: str, company: str) -> tuple[re.Pattern | None, re.Pattern, re.Pattern | None, re.Pattern | None]:
    """(certain names, explicit ticker, bare ticker or None, ordinary-word name or None) for one company."""
    core = _core(company)
    sure: set[str] = set(ALIASES.get(ticker, ()))
    weak: set[str] = set()
    if core:
        short = list(core)
        while len(short) > 1 and short[-1].lower() in _DESCRIPTOR:
            short.pop()
        for words in (core, short):
            if len(words) > 1:
                sure.add(" ".join(words))
            elif not _is_word(words[0]):
                sure.add(words[0])
            elif len(core) == 1:                    # "Target Corp" -> weak; "Applied Materials" is never "Applied"
                weak.add(words[0])
        if len(short) > 1 and len(core[0]) > 3 and not _is_word(core[0]) and "." not in core[0]:
            sure.add(core[0])                       # "Costco Wholesale Foods" -> "Costco"
        sure = {p for p in sure if p.lower() not in _NO_SHORT}
    edge, end = rf"(?<![{_ALPHANUM}&\-])", rf"(?![{_ALPHANUM}&]|-[a-z])"
    t = re.escape(ticker)
    explicit = re.compile(rf"\${t}{end}|\(\s*(?:(?:NYSE|NASDAQ|AMEX|TSX|LSE)[^:()]*:\s*)?{t}\s*\)"
                          rf"|\b(?:NYSE|NASDAQ|Nasdaq|NasdaqGS|AMEX)\s*:\s*{t}{end}")
    bare = None
    if len(ticker) > 2 and ticker.lower() not in ORDINARY_TICKERS:
        bare = re.compile(rf"{edge}{t}{end}")
    return (re.compile(rf"{edge}(?:{_alt(sure)}){end}", re.I) if sure else None, explicit, bare,
            re.compile(rf"{edge}(?:{_alt(weak)}){end}", re.I) if weak else None)


def _is_title_case(text: str) -> bool:
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z'’]+", text) if len(w) > 3]
    return bool(words) and sum(w[0].isupper() for w in words) > 0.6 * len(words)


def find_company(ticker: str, company: str | None, text: str | None) -> int | None:
    """Character position of the first mention of the company in ``text``, or None when it is not named."""
    if not text:
        return None
    ticker = ticker.upper()
    sure, explicit, bare, weak = _patterns(ticker, company or "")
    hits: list[int] = []
    if m := explicit.search(text):
        hits.append(m.start())
    shouting = text.isupper()
    if sure:
        for m in sure.finditer(text):
            word = m.group(0)
            if word[:1].isupper() or word[:1].isdigit() or (company or "").startswith(word[:2]):
                hits.append(m.start())
                break
    if bare and not shouting and (m := bare.search(text)):
        hits.append(m.start())
    if weak and not shouting:
        title = _is_title_case(text)
        for m in weak.finditer(text):
            if not m.group(0)[0].isupper():
                continue
            before, after = text[:m.start()], text[m.end():]
            if _COMMON_USE.search(before) and not re.match(r"['’]s\b|\s*\(|\s+(?:inc|corp)\b", after, re.I):
                continue
            prev = before.split()[-1].lower() if before.split() else ""
            if re.match(r"\s+(?:to|of|at)\s+\$", after) or prev == _NOT_PRECEDED.get(m.group(0).lower(), "-"):
                continue                            # "Target to $275", "Norfolk Southern"
            inside = bool(before.strip()) and not before.rstrip().endswith((".", ":", "!", "?", "|", "-", "—"))
            if (re.match(_AFTER, after, re.I) or re.search(_BEFORE + "$", before, re.I)
                    or (inside and not title and not re.match(r"\s+[A-Z]", after))):
                hits.append(m.start())
                break
    return min(hits) if hits else None


def match_text(ticker: str, company: str | None, text: str, pos: int) -> str:
    """The matched name at ``pos`` (a position returned by ``find_company``), "" when it is none of the patterns."""
    for pat in _patterns(ticker.upper(), company or ""):
        if pat is not None and (m := pat.match(text, pos)):
            return m.group(0)
    return ""
