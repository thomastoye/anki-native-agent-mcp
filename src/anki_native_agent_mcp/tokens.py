"""Short content hashes: confirm tokens and note/field hashes.

Tokens are staleness checks, not consent: the same agent reads them from the
dry run. Each one pins exactly what the real call would act on, so the call is
refused if any of it changed since the preview.
"""

import hashlib
import json


def digest(*parts) -> str:
    """12 hex chars over a canonical JSON of `parts` (dict keys sorted,
    non-JSON values as str)."""
    raw = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]
