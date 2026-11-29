"""Keep configured model credentials and endpoints out of local output."""

import os


def contains_sensitive_value(text, values):
    return any(value in text for value in values)


def configured_sensitive_values():
    return tuple(filter(None, (
        os.environ.get("OPENAI_API_KEY", "").strip(),
        os.environ.get("OPENAI_BASE_URL", "").strip().rstrip("/"),
    )))
