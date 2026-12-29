"""Text cleanup used for collected pages and for AI output."""

import re

_SPACE = re.compile(r"[ \t\u00a0\u200b]+")
_NEWLINES = re.compile(r"\s*\n\s*")
_LONG_DASH = re.compile("\\s*(?:[\u2013\u2014\u2015]|-{2,})\\s*")
_NUMERIC_RANGE = re.compile("(?<=\\d)\\s*[\u2013\u2014]\\s*(?=\\d)")
_PICTOGRAPHS = re.compile(
    "[\U0001f000-\U0001faff\U0001fb00-\U0001fbff\u2600-\u27bf\u2b00-\u2bff\ufe0f\u200d\u20e3]"
)


def collapse(text: str) -> str:
    """Collapse repeated spaces and blank lines."""
    return _NEWLINES.sub("\n", _SPACE.sub(" ", text)).strip()


def one_line(text: str) -> str:
    return " ".join(text.split())


def plain_style(text: str) -> str:
    """House style for generated text: no pictographs, no long dashes."""
    text = _NUMERIC_RANGE.sub(" to ", text)
    text = _LONG_DASH.sub(", ", _PICTOGRAPHS.sub("", text))
    return _SPACE.sub(" ", text).strip()


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rsplit(" ", 1)[0] + "..."
