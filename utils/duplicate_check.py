from services.sheets_service import get_all_records


def _norm(v):
    """Normalise a value for comparison. Numbers compare by VALUE so that
    2295, '2295', '2295.00' and '2,295' are all equal; everything else
    compares as a trimmed, case-insensitive string."""
    s = str(v if v is not None else "").strip()
    try:
        return ("n", round(float(s.replace(",", "")), 2))
    except (ValueError, TypeError):
        return ("s", s.lower())


def find_duplicate(sheet_name: str, check_fields: dict):
    """Return the first existing record whose check_fields all match, else None."""
    records = get_all_records(sheet_name)
    for record in records:
        if all(_norm(record.get(field, "")) == _norm(value) for field, value in check_fields.items()):
            return record
    return None


def is_duplicate(sheet_name: str, check_fields: dict) -> bool:
    return find_duplicate(sheet_name, check_fields) is not None
