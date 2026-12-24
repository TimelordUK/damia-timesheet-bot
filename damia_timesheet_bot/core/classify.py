"""Reply classification — is a manager's reply a straightforward approval?

Deliberately conservative, per the user's own heuristic: an approval reply is almost always
one or two words ("Approved", "Approved thanks"). So a reply only counts as APPROVED when,
after stripping quoted history, it is SHORT (<= max_words) AND contains an approval keyword.
Thanks and seasonal greetings ("Approved. Merry Christmas") are ignored when counting words.
Anything longer — e.g. "did you not take Monday off?" — is a QUERY and the week goes to
manual handling. The thresholds live in config (`approval:`), never hard-coded policy.

Pure module: feed it text, get a verdict. No Outlook, no I/O.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

_DEFAULT_KEYWORDS = ("approved", "approve", "approval", "ok", "okay",
                     "yes", "agreed", "confirmed", "fine")
_DEFAULT_MAX_WORDS = 2

# Lines at/after which the quoted original begins, in typical Outlook/Gmail replies.
_QUOTE_MARKERS = (
    re.compile(r"^\s*-{2,}\s*original message\s*-{2,}", re.I),
    re.compile(r"^\s*from:\s", re.I),
    re.compile(r"^\s*on .+ wrote:\s*$", re.I),
    re.compile(r"^\s*sent from my ", re.I),
    re.compile(r"^\s*_{5,}\s*$"),               # the long underscore divider Outlook inserts
    re.compile(r"^\s*>", ),                       # quoted line
)


# Courtesies that say nothing about the timesheet, removed before counting words. Only whole known
# phrases go, so any real remark alongside one still counts.
_OCCASION_WORD = (r"(?:christmas|xmas|new year|bank holiday|holidays?|holiday season|festive season|"
                  r"easter|break|weekend|evening|day|one|time)")
_OCCASION = rf"{_OCCASION_WORD}(?:\s+{_OCCASION_WORD})*"      # "bank holiday weekend"
_PLEASANTRIES = re.compile(
    r"\b(?:"
    r"(?:and\s+|&\s*)?(?:(?:wishing you|have)\s+)?(?:an?\s+)?"
    r"(?:very\s+)?(?:merry|happy|good|great|nice|lovely)\s+" + _OCCASION +
    r"(?:\s+to\s+you(?:\s+(?:too|all|both|and your family|and yours))?)?"
    r"|enjoy\s+(?:the|your)\s+" + _OCCASION +
    r"|season'?s greetings"
    r"|(?:many\s+)?thanks|thank you|cheers|(?:kind|best)\s+regards|regards"
    r")\b", re.I)

# "Not approved" is short and contains a keyword, but is the opposite of an approval.
_NEGATIONS = frozenset({"no", "not", "never", "cannot", "can't", "cant", "don't", "dont", "won't",
                        "wont", "isn't", "isnt", "until", "unless", "but"})


@dataclass(frozen=True)
class ApprovalConfig:
    keywords: tuple[str, ...] = _DEFAULT_KEYWORDS
    max_words: int = _DEFAULT_MAX_WORDS
    ignore_phrases: tuple[str, ...] = ()    # the contractor's additions to _PLEASANTRIES

    @classmethod
    def from_dict(cls, data: dict | None) -> "ApprovalConfig":
        data = data or {}
        kws = data.get("keywords")
        keywords = tuple(str(k).strip().lower() for k in kws) if kws else _DEFAULT_KEYWORDS
        mw = data.get("max_words", _DEFAULT_MAX_WORDS)
        try:
            max_words = max(1, int(mw))
        except (TypeError, ValueError):
            max_words = _DEFAULT_MAX_WORDS
        phrases = data.get("ignore_phrases") or []
        if isinstance(phrases, str):            # a lone phrase written without the list brackets
            phrases = [phrases]
        ignore = tuple(p for p in (_straighten(str(x)).strip() for x in phrases) if p)
        return cls(keywords=keywords, max_words=max_words, ignore_phrases=ignore)


class ReplyKind(str, Enum):
    APPROVED = "approved"      # short + contains an approval keyword
    QUERY = "query"            # anything non-trivial — treat as manual
    EMPTY = "empty"            # nothing meaningful above the quote — manual


@dataclass(frozen=True)
class ReplyVerdict:
    kind: ReplyKind
    cleaned: str
    word_count: int
    reason: str

    @property
    def is_approval(self) -> bool:
        return self.kind is ReplyKind.APPROVED


def extract_new_text(body: str) -> str:
    """Return only the NEW reply text — everything above the quoted original message."""
    lines: list[str] = []
    for line in (body or "").splitlines():
        if any(m.search(line) for m in _QUOTE_MARKERS):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _straighten(text: str) -> str:
    return text.replace("\u2019", "'")     # Outlook's curly apostrophe


def _without_courtesies(text: str, cfg: ApprovalConfig) -> str:
    """Drop the configured phrases (longest first, any case or spacing), then the built-in ones."""
    for phrase in sorted(cfg.ignore_phrases, key=len, reverse=True):
        pattern = r"\s+".join(re.escape(w) for w in phrase.split())
        text = re.sub(rf"(?<!\w){pattern}(?!\w)", " ", text, flags=re.I)
    return _PLEASANTRIES.sub(" ", text)


def _words(text: str) -> list[str]:
    # Keep letters only; drop punctuation/emoji/signatures-ish noise.
    return [w for w in re.findall(r"[a-zA-Z']+", text.lower()) if w]


def classify_reply(new_text: str, cfg: ApprovalConfig | None = None) -> ReplyVerdict:
    """Classify the already-extracted NEW reply text. Use extract_new_text() first on a raw
    body. Conservative: only short, keyword-bearing replies are approvals."""
    cfg = cfg or ApprovalConfig()
    cleaned = _straighten(new_text or "").strip()
    if not _words(cleaned):
        return ReplyVerdict(ReplyKind.EMPTY, cleaned, 0,
                            "no text above the quoted message — can't confirm approval.")
    words = _words(_without_courtesies(cleaned, cfg))
    if "?" in cleaned or _NEGATIONS.intersection(words):
        return ReplyVerdict(ReplyKind.QUERY, cleaned, len(words),
                            "reply asks a question or says no — treat as a query.")
    if len(words) > cfg.max_words:
        return ReplyVerdict(ReplyKind.QUERY, cleaned, len(words),
                            f"reply has {len(words)} words (> max_words={cfg.max_words}) — "
                            f"not a straightforward approval; treat as a query.")
    if any(w in cfg.keywords for w in words):
        return ReplyVerdict(ReplyKind.APPROVED, cleaned, len(words),
                            f"short reply ({len(words)} word(s)) containing an approval keyword.")
    return ReplyVerdict(ReplyKind.QUERY, cleaned, len(words),
                        f"short reply but no approval keyword ({cleaned!r}) — treat as a query.")
