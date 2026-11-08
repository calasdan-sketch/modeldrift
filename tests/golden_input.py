"""Fixed, hand-written verdict used by the golden-file tests.

No clocks, no network: the same input must always render the same bytes.
Hostile text is included on purpose so the goldens also pin escaping.
"""

MODEL = 'gpt-x "quoted" \\ back'
ENDPOINT = "http://127.0.0.1:11434/v1"
HASH = "0123456789abcdef" * 4
THRESHOLD = 0.0

COMPARISONS = [
    {"probe_id": "math-1", "verdict": "CHANGED",
     "detail": "exact output differs; CONFIRMED",
     "diff": ["- 42", "+ forty-two <b>&</b>"]},
    {"probe_id": "fact-1", "verdict": "UNCHANGED", "detail": "ok"},
    {"probe_id": "fact-2", "verdict": "UNSTABLE", "detail": "no consensus"},
    {"probe_id": "json-1", "verdict": "UNCONFIRMED",
     "detail": "did not replicate"},
    {"probe_id": "evil‮-1", "verdict": "ERROR",
     "detail": "boom \x1b[31m red | pipe `tick` @user"},
]

INDEX_INFO = {
    "index": 50.0, "index_raw": 50.0, "changed": 1, "unchanged": 1,
    "errors": 1, "unstable": 1, "unconfirmed": 1, "total": 5,
    "comparable": 2, "ci_low": 9.45, "ci_high": 90.55,
}


def args():
    return (MODEL, ENDPOINT, INDEX_INFO, COMPARISONS, THRESHOLD, HASH)
