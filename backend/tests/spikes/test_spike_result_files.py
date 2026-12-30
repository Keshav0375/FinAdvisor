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


_D4 = "plain Kong service + request-transformer that adds the key (D4)"
_D4_PRICE = _D4 + "; if the field is still missing, price the call at its upper bound (D4)"

# S-K1: question -> fallback, in the order of the ticket's table.
S_K1_ROWS = {
    "`ai-proxy` chat SSE is not buffered": _D4,
    "`response_format` passes through": _D4,
    "`reasoning_effort` passes through": _D4,
    "`stream_options` passes through, and the `usage` chunk comes back": _D4_PRICE,
    "`store: false` passes through": _D4,
    "`route_type: preserve` with `upstream_path: /v1/embeddings` works": (
        "plain Kong service + `request-transformer` that adds the key"
    ),
    "`ai-proxy` body size default": "set 1 MB (arch ASSUMPTION); if 1 MB still fails, " + _D4,
    "The custom plugin loads (`KONG_PLUGINS=bundled,s-k1-hello`) and reads `usage` "
    "from a stream in `body_filter`": (
        "the api reads usage itself and llm_ledger stays the spend truth; re-plan E2-T15"
    ),
    "`x-ratelimit-*` response headers (requests and tokens) come back to the caller": (
        "the shed ladder runs on 429 and `retry-after` only (arch 12.15)"
    ),
    "`prompt_cache_options` and `prompt_cache_breakpoint` pass through": _D4_PRICE,
    "`cache_write_tokens` comes back in `usage`": _D4_PRICE,
    "`upstream_url` (the `OPENAI_UPSTREAM_URL` test stub) redirects the `openai` provider, "
    "chat and `preserve`": _D4,
    "The provider auth header can come from an env vault reference "
    "(`{vault://env/...}` holding `Bearer <key>`)": (
        _D4 + "; the key is rendered into the config inside the Kong container at start"
    ),
    "What `ai-proxy` does when the body's `model` is absent or differs, per route type": (
        "record only"
    ),
}
S_K1_RECORDED = [list(S_K1_ROWS)[6], list(S_K1_ROWS)[13]]  # may hold a value, not PASS/FAIL


def _check_s_k1(text: str) -> None:
    parts = re.split(r"^## (.+)$", text, flags=re.MULTILINE)
    sections = dict(zip(parts[1::2], parts[2::2], strict=True))
    assert "Model egress" in sections, "no Model egress section"
    assert parts[-2] == "ADR-054 addendum", "the note must end with the ADR-054 addendum"
    addendum = sections["ADR-054 addendum"]

    table = [
        [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip())[1:-1]]
        for line in sections["Model egress"].splitlines()
        if line.startswith("|")
    ]
    assert table[:1] == [["question", "command or check", "result", "fallback"]], "bad header"
    rows = table[2:]  # after the header and the --- line
    assert [row[0] for row in rows] == list(S_K1_ROWS), "not the 14 questions in order"

    assert re.search(r"^Addendum S-K1 \(\d{4}-\d{2}-\d{2}\):", addendum, flags=re.MULTILINE)
    for row in rows:
        assert len(row) == 4 and all(row), f"empty or missing cell: {row[0]}"
        question, _, result, fallback = row
        allowed = r"(PASS|FAIL)\b|recorded:" if question in S_K1_RECORDED else r"(PASS|FAIL)\b"
        assert re.match(allowed, result), f"no result: {question}"
        assert fallback == S_K1_ROWS[question], f"wrong fallback: {question}"
        if result.startswith("FAIL"):
            assert any(question in line and fallback in line for line in addendum.splitlines()), (
                f"addendum does not name the FAIL: {question}"
            )
            assert "model egress confirmed" not in addendum, "confirmed together with a FAIL"


def test_s_k1_has_every_row() -> None:
    text = (SPIKES_DIR / "S-K1.md").read_text(encoding="utf-8")
    _check_s_k1(text)

    # The check must be able to fail.
    first, sixth = list(S_K1_ROWS)[0], list(S_K1_ROWS)[5]
    lines = text.splitlines(keepends=True)
    row_1 = next(line for line in lines if line.startswith(f"| {first} |"))
    row_6 = next(line for line in lines if line.startswith(f"| {sixth} |"))
    cells = re.split(r"(?<!\\)\|", row_1)
    cells[3] = " FAIL "
    # Row 1 turned into FAIL, with no addendum line that names it.
    unnamed = "".join(
        line for line in lines if not (line.startswith("Addendum") and first in line)
    ).replace(row_1, "|".join(cells))

    for bad in (
        text.replace(row_1, ""),
        text.replace("`x-ratelimit-*`", "ratelimit", 1),
        text.replace(row_6, row_6.replace(S_K1_ROWS[sixth], "TBD")),
        unnamed,
    ):
        assert bad != text
        with pytest.raises(AssertionError):
            _check_s_k1(bad)


UNMEASURED = "UNVERIFIED (stub, no OpenAI key)"
# note -> (decision, threshold rows in order)
NOTES = {
    "S-L1": (
        "ADR-057",
        [
            "terra first content delta",
            "first sentence after first delta",
            "terra output rate",
            "terra full answer",
            "rate tier",
            "strict-schema streaming",
        ],
    ),
    "S-E1": (
        "ADR-056",
        [
            "embedding query",
            "rerank 15 latency",
            "rerank 30 latency",
            "rerank 15 failures",
            "rerank 30 failures",
        ],
    ),
}
_ROW = re.compile(
    r"^Threshold: .+\n\nResult: (.+)\n\n"
    r"Verdict: (PASS|FAIL)(?: \(.+\))?\n\n"
    r"Fallback: (.+)$",
    flags=re.MULTILINE,
)


def _check_note(text: str, spike: str) -> None:
    adr, names = NOTES[spike]
    parts = re.split(r"^## (.+)$", text, flags=re.MULTILINE)
    sections = dict(zip(parts[1::2], parts[2::2], strict=True))
    assert [h.removeprefix("Row: ") for h in sections if h.startswith("Row: ")] == names
    assert "Fallback" in sections
    addendum = rf"^Addendum {spike} \(\d{{4}}-\d{{2}}-\d{{2}}\): for {adr}, .+$"
    assert re.search(addendum, text, flags=re.MULTILINE), "no addendum"
    stub = UNMEASURED in text
    if stub:
        assert "Verdict: PASS" not in text
        assert set(re.findall(r"^Result: (.+)$", text, flags=re.MULTILINE)) == {UNMEASURED}
    for name in names:
        found = _ROW.search(sections[f"Row: {name}"])
        assert found, f"incomplete row: {name}"
        result, verdict, fallback = found.groups()
        if not stub:
            assert re.search(r"\d", result) and "UNVERIFIED" not in result, name
            assert fallback.startswith("none needed") == (verdict == "PASS"), name
    if spike == "S-L1":
        for label in (
            "terra requests per minute",
            "luna requests per minute",
            "luna full-answer estimate",
        ):
            record = rf"^### {label}\n\nResult: .+$"
            assert re.search(record, text, flags=re.MULTILINE), f"missing record: {label}"
    else:
        for name in ("embedding query", "rerank 15 latency", "rerank 30 latency"):
            section = sections[f"Row: {name}"]
            assert "p50" in section and "p95" in section, f"no p50 and p95: {name}"


def test_s_l1_s_e1_notes() -> None:
    texts = {s: (SPIKES_DIR / f"{s}.md").read_text(encoding="utf-8") for s in NOTES}
    for spike, text in texts.items():
        _check_note(text, spike)
    limit = re.findall(
        r"^KONG_LLM_RATE_LIMIT_PER_MINUTE: (TBD|\d+)$", texts["S-L1"], flags=re.MULTILINE
    )
    assert len(limit) == 1 and (limit[0] == "TBD" or int(limit[0]) >= 600)

    # The check must be able to fail.
    if UNMEASURED in texts["S-L1"]:
        bad = texts["S-L1"].replace("Verdict: FAIL (not measured)", "Verdict: PASS", 1)
        assert bad != texts["S-L1"]
        with pytest.raises(AssertionError):
            _check_note(bad, "S-L1")
