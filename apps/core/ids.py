def row_id(raw):
    """A database id typed into an address or form, or None. Text and huge numbers crash a lookup."""
    raw = str(raw or "")
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else None
