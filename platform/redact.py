"""Remove secrets before a log, prompt, or error is stored."""

import re
from urllib.parse import parse_qsl, urlsplit

SECRET_NAMES = re.compile(r"key|token|password|passwd|secret|credential|connection.?string|authorization|cookie", re.I)


def sensitive_value(value: object) -> bool:
    if isinstance(value, dict):
        return any(SECRET_NAMES.search(str(key)) or sensitive_value(item) for key, item in value.items())
    if isinstance(value, list):
        return any(sensitive_value(item) for item in value)
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme and (parsed.query or parsed.fragment or parsed.username or parsed.password):
            return True
    except ValueError:
        pass
    return bool(re.search(r"(?i)(?:password|passwd|secret|token|accountkey|api[_-]?key)\s*=|^\s*(?:Bearer|Basic)\s+\S", value))


def redact(text: str, secrets: list[str]) -> str:
    redacted = text
    values = set(secrets)
    for secret in secrets:
        try:
            parsed = urlsplit(secret)
            if parsed.scheme:
                values.update(value for _, value in parse_qsl(parsed.query, keep_blank_values=False))
                values.update(value for _, value in parse_qsl(parsed.fragment, keep_blank_values=False))
                if parsed.password:
                    values.add(parsed.password)
        except ValueError:
            pass
    for secret in sorted(values, key=len, reverse=True):
        if len(secret) >= 8:
            redacted = redacted.replace(secret, "[redacted]")
        elif secret:
            redacted = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[redacted]", redacted)
    return redacted


def redact_data(value: object, secrets: list[str]) -> object:
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {key: redact_data(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_data(item, secrets) for item in value]
    return value
