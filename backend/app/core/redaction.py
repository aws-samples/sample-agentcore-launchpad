"""AWS credentials inside other text, hidden wherever a tool's or an error's output is shown.

Only shapes that are always a credential: access key ids, secret keys and session tokens (as
INI or JSON members) and private key blocks. User names and passwords in URLs are
``core/url_credentials``; a whole error for a list is ``core/failure_reason``.
"""

import re

MASK = "[redacted]"

_KEY_ID = re.compile(r"\b(?:AKIA|ASIA|AROA|AIDA)[A-Z0-9]{16}\b")
_INI = re.compile(r"(?i)(aws_secret_access_key|aws_session_token|aws_security_token)"
                  r"(\s*[=:]\s*)[^\s\"',]+")
_JSON = re.compile(r"(?i)(\"?(?:SecretAccessKey|SessionToken|secret_key|session_token)\"?"
                   r"\s*:\s*\")[^\"]+(\")")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)


def redact(text: str, mask: str = MASK) -> str:
    text = _KEY_ID.sub(mask, text)
    text = _INI.sub(lambda m: m.group(1) + m.group(2) + mask, text)
    text = _JSON.sub(lambda m: m.group(1) + mask + m.group(2), text)
    return _PRIVATE_KEY.sub(mask, text)
