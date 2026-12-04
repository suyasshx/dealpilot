import random


def backoff_seconds(
    attempt: int, *, base: float, cap: float, rng: random.Random | None = None
) -> float:
    """Exponential backoff with "full jitter": uniform(0, min(cap, base * 2**(attempt-1))).

    The jitter spreads retries out, so many jobs that failed together (e.g. HubSpot was
    down for a minute) don't all retry in the same second and knock it over again.
    """
    if attempt < 1:
        raise ValueError("attempt starts at 1")
    ceiling = min(cap, base * 2 ** (attempt - 1))
    return (rng or random).uniform(0, ceiling)  # jitter, not cryptography
