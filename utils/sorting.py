"""Shared server-side sort for list endpoints.

Lets a column-header click sort the ENTIRE filtered dataset (then paginate),
instead of the browser only reordering the current page's rows.
"""
import re

_BLANK = {"", "-", "\u2014"}  # '', '-', em-dash


def _natural(s: str):
    """Natural/alphanumeric key so 'VIG-99' sorts before 'VIG-129'. Every chunk
    is a uniform 3-tuple so int and str chunks never get compared directly."""
    out = []
    for t in re.split(r"(\d+)", s):
        if t.isdigit():
            out.append((0, int(t), ""))
        elif t:
            out.append((1, 0, t.lower()))
    return out


def sort_records(records, key: str, direction: str = "asc"):
    """Return a new list of dict records sorted by dict `key`.

    - Numeric-looking values (after stripping Rs/commas/spaces) sort numerically.
    - Otherwise a natural case-insensitive string sort is used.
    - Blank values ('', '-', em-dash) always sink to the bottom, both directions.
    - Unknown/empty key -> records returned unchanged (keeps the default order).
    """
    if not key:
        return records
    rev = str(direction).lower() == "desc"

    def _blank(r):
        return str(r.get(key, "")).strip() in _BLANK

    nonblank = [r for r in records if not _blank(r)]
    blanks = [r for r in records if _blank(r)]

    def _skey(r):
        s = str(r.get(key, "")).strip()
        num = s.replace("\u20b9", "").replace(",", "").replace(" ", "")
        try:
            return (0, float(num), [])
        except ValueError:
            return (1, 0.0, _natural(s))

    nonblank.sort(key=_skey, reverse=rev)
    return nonblank + blanks
