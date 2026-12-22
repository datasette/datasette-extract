"""
Match quotes against page text.

Models copy text faithfully but rarely preserve line breaks, ligatures or
quote marks, so matching looks only at letters and digits. Anything looser
would let a paraphrase pass as a quotation.
"""

import re
import unicodedata

MIN_CHARS = 4


def squash(text):
    """Return (letters and digits only, index of each in the original)."""
    out, where = [], []
    for i, char in enumerate(text):
        for c in unicodedata.normalize("NFKD", char).casefold():
            if c.isalnum():
                out.append(c)
                where.append(i)
    return "".join(out), where


def split_quote(quote):
    """Split on ellipses, so 'the crew … landed' checks both halves."""
    parts = re.split(r"\s*(?:\[?\.{3,}\]?|\[?…\]?)\s*", quote)
    if len(parts) == 1:
        return parts
    return [p for p in parts if len(squash(p)[0]) >= MIN_CHARS]


def find_all(text, quote, limit=1):
    haystack, where = squash(text)
    needle, _ = squash(quote)
    if len(needle) < 2:
        return []
    found, start = [], 0
    while len(found) < limit:
        at = haystack.find(needle, start)
        if at < 0:
            break
        found.append((where[at], where[at + len(needle) - 1] + 1))
        start = at + len(needle)
    return found


def quote_in(text, quote):
    """True if every part of the quote appears in the text, in order."""
    parts = [squash(p)[0] for p in split_quote(quote)]
    if sum(map(len, parts)) < MIN_CHARS:
        return False
    haystack, position = squash(text)[0], 0
    for part in parts:
        at = haystack.find(part, position)
        if at < 0:
            return False
        position = at + len(part)
    return True
