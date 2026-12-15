"""Small deterministic keyword matching shared by schema and SQL-example search."""

import re

STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "i",
    "in", "is", "it", "of", "on", "or", "that", "the", "their", "these", "this",
    "those", "to", "use", "was", "were", "what", "which", "with", "show", "give",
}
ALIASES = {
    "sales": "revenue", "sale": "revenue", "turnover": "revenue",
    "shipping": "freight", "shipment": "freight", "postage": "freight",
    "buyer": "customer", "buyers": "customer", "people": "customer", "person": "customer",
    "shopper": "customer", "client": "customer", "clients": "customer",
    "rating": "review", "ratings": "review", "satisfaction": "review", "feedback": "review",
    "region": "location", "geography": "location", "geographic": "location",
    "monthly": "month", "daily": "day", "yearly": "year", "annual": "year",
    "share": "percentage", "percent": "percentage", "proportion": "percentage",
    "cumulative": "running", "moving": "rolling", "retention": "cohort",
    "completed": "delivered", "units": "unit", "sold": "unit",
}


def terms(text: str) -> set[str]:
    result = set()
    for word in re.findall(r"[a-z]+", text.casefold()):
        if word in STOP_WORDS:
            continue
        canonical = ALIASES.get(word, word)
        if canonical == word and len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            canonical = word[:-1]
        result.add(canonical)
    return result


def match_score(query: set[str], title: str, detail: str = "") -> int:
    return 3 * len(query & terms(title)) + len(query & terms(detail))
