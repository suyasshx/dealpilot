def euros(cents: int) -> str:
    """2650000 -> "€26,500.00". Amounts are whole cents everywhere; this is only for people."""
    sign = "-" if cents < 0 else ""
    return f"{sign}€{abs(cents) // 100:,}.{abs(cents) % 100:02d}"
