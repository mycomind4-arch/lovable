"""Approximate model pricing, used only to report spend.

Numbers are per 1,000 tokens and are deliberately conservative. Anything not
listed reports zero cost rather than guessing, so the dashboard never invents a
number it cannot justify.
"""

PRICES = {
    "gpt-4o": (0.0025, 0.01),
    "gpt-4o-mini": (0.00015, 0.0006),
    "gpt-4.1": (0.002, 0.008),
    "gpt-4.1-mini": (0.0004, 0.0016),
    "o3": (0.002, 0.008),
    "o4-mini": (0.0011, 0.0044),
    "claude-3-5-sonnet": (0.003, 0.015),
    "claude-3-5-haiku": (0.0008, 0.004),
    "claude-3-opus": (0.015, 0.075),
    "claude-sonnet-4": (0.003, 0.015),
    "claude-opus-4": (0.015, 0.075),
    "gemini-1.5-pro": (0.00125, 0.005),
    "gemini-1.5-flash": (0.000075, 0.0003),
    "gemini-2.0-flash": (0.0001, 0.0004),
    "gemini-2.5-pro": (0.00125, 0.01),
    "gemini-2.5-flash": (0.0003, 0.0025),
}


def rate(model: str) -> tuple[float, float] | None:
    name = (model or "").lower()
    for key in sorted(PRICES, key=len, reverse=True):
        if name.startswith(key):
            return PRICES[key]
    return None


def cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    rates = rate(model)
    if not rates:
        return 0.0
    return round((prompt_tokens / 1000) * rates[0] + (completion_tokens / 1000) * rates[1], 6)
