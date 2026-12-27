def can_be_stored(text: str) -> bool:
    """PostgreSQL has no NUL character, and half a surrogate pair (JSON can hold one) isn't text."""
    return "\x00" not in text and not any("\ud800" <= char <= "\udfff" for char in text)
