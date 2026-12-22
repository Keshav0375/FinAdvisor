from __future__ import annotations

from src.config import Settings
from src.pii.fallback import RegexRedactor


def create_redactor(settings: Settings) -> RegexRedactor:
    # The GCP DLP redactor (src.pii.redactor) is v2; E1/E4 own the v3 PII design (11-tech-stack).
    return RegexRedactor()
