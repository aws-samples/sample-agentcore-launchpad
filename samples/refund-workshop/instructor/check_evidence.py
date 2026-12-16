"""Verify a *sanitized*, operator-correlated record. Does not fetch or attest live events."""

import json
import re
import sys
from pathlib import Path


def check(ok):
    if not ok:
        raise ValueError("Unverifiable policy, decision, invocation or ledger record")


def exact(actual, expected):
    check(type(actual) is type(expected) and actual == expected)


def verify(record):
    check(set(record) == {"origin", "version", "mode", "log_window_closed", "attempts", "ledger"})
    check(record["origin"] in ("synthetic", "operator-review"))
    check(type(record["version"]) is int and record["version"] > 0)
    exact(record["mode"], "ENFORCE")
    exact(record["log_window_closed"], True)
    cases = json.loads((Path(__file__).resolve().parents[1] / "cases.json").read_bytes())
    seen = set()
    receipt = None
    for case, row in zip(cases["refund_tests"], record["attempts"], strict=True):
        check(
            set(row)
            == {
                "order_id",
                "amount_fen",
                "action",
                "outcome",
                "rule",
                "version",
                "session_ref",
                "trace_ref",
                "request_ref",
                "delivery_matched",
                "invocations",
                "calls",
                "tool_result",
                "original_receipt",
                "new_entries",
            }
        )
        for key in ("order_id", "amount_fen", "new_entries"):
            exact(row[key], case[key])
        for key in ("session_ref", "trace_ref", "request_ref"):
            ref = row[key]
            check(re.fullmatch("[0-9a-f]{16}", ref) and ref not in seen)
            seen.add(ref)
        exact(row["action"], "shop___refund")
        exact(row["delivery_matched"], True)
        exact(row["version"], record["version"])
        exact(row["outcome"], case["gateway"])
        exact(row["invocations"], case["new_receipts"])
        exact(row["tool_result"], case["downstream"])
        check(type(row["calls"]) is list and len(row["calls"]) == row["invocations"])
        for ref in row["calls"]:
            check(re.fullmatch("[0-9a-f]{16}", ref) and ref not in seen)
            seen.add(ref)
        if case["gateway"] == "ALLOW":
            exact(row["rule"], "conditional-allow")
            if receipt is None:
                receipt = row["calls"][0]
            exact(row["original_receipt"], receipt)
        else:
            exact(row["rule"], "explicit-over-limit")
            check(row["original_receipt"] is None)
    exact(record["ledger"], [{"order_id": "QJ-71A9", "amount_fen": 50000, "receipt_ref": receipt}])
    exact(record["ledger"][0]["amount_fen"], 50000)


def unique(pairs):
    check(len(pairs) == len(dict(pairs)))
    return dict(pairs)


if __name__ == "__main__":
    try:
        path = Path(sys.argv[1])
        check(path.is_file() and not path.is_symlink() and path.stat().st_size < 32768)
        record = json.loads(path.read_bytes(), object_pairs_hook=unique)
        verify(record)
        print(record["origin"], "record consistent. No cloud evidence fetched or authenticated.")
    except Exception:
        raise SystemExit("NOT VERIFIED. Review the sanitized record locally.") from None
