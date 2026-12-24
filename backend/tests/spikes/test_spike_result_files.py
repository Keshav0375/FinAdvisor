from __future__ import annotations

import re

import pytest

from tests.spikes import IN_CHECKOUT, REPO_ROOT

pytestmark = pytest.mark.skipif(not IN_CHECKOUT, reason="needs the repo checkout")

SPIKES_DIR = REPO_ROOT / "docs" / "spikes"

# A measurement is a number with its unit, or an UNVERIFIED mark that says why.
S_V1_RESULT = re.compile(r"UNVERIFIED \(.+\)|.*\b\d[\d,.]* (ms|dimensions|tokens)\b")
S_V1_P95_LIMIT_MS = 350  # arch 12.2 stage 5, query embed p95


def test_s_v1_has_numbers_and_verdict() -> None:
    text = (SPIKES_DIR / "S-V1.md").read_text(encoding="utf-8")

    sections = re.split(r"^## Measurement \d", text, flags=re.MULTILINE)[1:]
    assert len(sections) == 4
    results = []
    for number, section in enumerate(sections, 1):
        found = re.search(r"^Result: (.+)$", section, flags=re.MULTILINE)
        assert found and S_V1_RESULT.match(found[1]), f"measurement {number}: no number or reason"
        results.append(found[1])

    assert re.search(r"^Threshold: .*dim 1024.*p95 <= 350 ms.*free tier", text, flags=re.MULTILINE)
    verdict = re.search(r"^Verdict: (PASS|FAIL)\b", text, flags=re.MULTILINE)
    assert verdict, "no verdict"
    fallback = re.search(r"^Fallback: (.+)$", text, flags=re.MULTILINE)
    assert fallback, "no fallback"
    assert fallback[1].startswith("none needed") == (verdict[1] == "PASS")
    if verdict[1] == "PASS":
        p95 = re.search(r"\bp95 (\d+(?:\.\d+)?) ms", results[1])
        assert p95 and float(p95[1]) <= S_V1_P95_LIMIT_MS, "PASS without a measured p95 in budget"
        assert re.search(r"\b1024 dimensions\b", results[0]), "PASS without dim 1024"
        free = re.search(r"\b([\d,]+) free tokens\b", results[2])
        need = re.search(r"\b([\d,]+) tokens needed\b", results[2])
        assert free and need, "PASS without the free-tier numbers"
        assert int(need[1].replace(",", "")) <= int(free[1].replace(",", "")), "free tier too small"


def test_s_c2_has_claim_names_and_verdict() -> None:
    text = (SPIKES_DIR / "S-C2.md").read_text(encoding="utf-8")

    def line(pattern: str) -> None:
        assert re.search(pattern, text, flags=re.MULTILINE), f"missing: {pattern}"

    # Claims table: claim | ID token | access token.
    line(r"^\| `custom:tenant_id` \| yes \| no\b")
    line(r"^\| `custom:role` \| yes \| no\b")
    line(r"^\| `token_use` \| `id` \| `access` \|")
    line(r"^\| `aud` \| app client ID \|")
    line(r"^\| `client_id` \| .+ \| app client ID \|")
    line(r"`https://cognito-idp\.<Region>\.amazonaws\.com/<userPoolId>`")
    line(
        r"^Token for E1-T4: ID token\. .*signature.*`iss`.*`aud`.*`token_use=id`.*`exp`"
        r".*`custom:tenant_id`"
    )
    # Same email in two tenants: one row per sign-in setup, with its outcome.
    line(r"^\| Email as username .*`UsernameExistsException`")
    line(r"^\| Email alias .*`AliasExistsException`")
    line(r"^\| Distinct usernames.*\bsucceeds\b.*[Ii]nference")
    line(r"^Verdict: (PASS|FAIL) \(docs only, not run\)")
    line(r"^Fallback: (none needed\b|.*\bverifies the (ID|access) token\b)")
    line(r"UNVERIFIED \(docs only\).*no AWS account")
