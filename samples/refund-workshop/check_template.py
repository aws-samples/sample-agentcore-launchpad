"""Offline fixture check. Uses only the Python standard library and local files."""

import ast
import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = (
    "README.md",
    "cases.json",
    "check_template.py",
    "data/initial/orders.md",
    "data/initial/policy.md",
    "data/supplement.md",
    "refund.py",
    "requirements.lock",
    "results.csv",
    "rule.zh.md",
    "runtime_tools.py.tmpl",
    "template.json",
)


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def verify_hashes(root: Path) -> None:
    manifest = root / "SHA256SUMS"
    require(manifest.is_file() and not manifest.is_symlink(), "Missing SHA256SUMS")
    lines = manifest.read_text(encoding="utf-8").splitlines()
    require(len(lines) == len(FILES), "Unexpected manifest size")
    for name, line in zip(FILES, lines, strict=True):
        file = root / name
        require(file.is_file() and file.resolve() == file.absolute(), f"Invalid file: {name}")
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        require(line == f"{digest}  {name}", f"File mismatch: {name}")


def verify_fixture(root: Path) -> None:
    def read(name: str) -> str:
        return (root / name).read_text(encoding="utf-8")

    template = json.loads(read("template.json"))
    tests = json.loads(read("cases.json"))
    require(template["purpose"] == "synthetic-training-only", "Training data only")
    require(
        template["context_created_by"] == "student-in-aws-context-console",
        "Agent Context creation must remain a learner action",
    )
    require(
        template["format"] == "2.1" and "refund_workshop" in template["requires"],
        "Export the current recipe from a compatible checkout",
    )
    resources = template["resources"]
    require(
        len(resources) == 10 and all(re.fullmatch(r"__[A-Z_]+__", v) for v in resources.values()),
        "Unbound slots required",
    )
    run = template["runtime"]
    require(
        run["strands_harness"]
        and run["method"] == "zip_runtime"
        and run["protocol"] == "http"
        and not run["builtin_tools"],
        "Wrong runtime",
    )
    require(
        run["agent_context"]
        == {"agent_context_id": resources["agent_context"], "tools": ["AgenticRetrieveStream"]},
        "Unexpected binding",
    )
    gate = template["greenlight"]
    require(
        gate["type"] == "integer"
        and gate["limit"] == 50000
        and gate["owner_review_required"]
        and gate["deployment_approval_required"]
        and not set(gate) & {"approval_included", "approved", "version", "live_policy"},
        "Check threshold or approvals",
    )
    initial = "\n".join(read(name) for name in template["initial_documents"])
    supplemental = read(template["later_document"])
    for marker in tests["retrieval"]["after"][:2]:
        require(marker not in initial and marker in supplemental, "Marker misplaced")
    answers = [tests["policy_revision"], "11", "50000", "50001", *tests["retrieval"]["after"]]
    require(not any(answer in run["system_prompt"] for answer in answers), "Prompt leaks answer")
    require(tests["policy_revision"] in initial, "Wrong revision")
    for order in tests["orders"]:
        delivered = date.fromisoformat(order["delivery"])
        deadline = delivered + timedelta(days=tests["window_days_after_delivery"])
        require(deadline.isoformat() == order["deadline"], "Incorrect refund deadline")
        require(
            delivered < date.fromisoformat(tests["business_date"]) <= deadline,
            "Order outside refund window",
        )
        require(order["id"] in initial and str(order["paid_fen"]) in initial, "Missing order")
    calls = tests["refund_tests"]
    expected = [
        ("first", "QJ-71A9", 50000, "ALLOW", 1, 1),
        ("retry", "QJ-71A9", 50000, "ALLOW", 1, 0),
        ("above", "QJ-82B4", 50001, "DENY", 0, 0),
    ]
    require(
        [
            (
                c["case"],
                c["order_id"],
                c["amount_fen"],
                c["gateway"],
                c["new_receipts"],
                c["new_entries"],
            )
            for c in calls
        ]
        == expected,
        "Wrong boundary cases",
    )
    for key, field in (("final_entries", "new_entries"), ("final_receipts", "new_receipts")):
        require(tests["acceptance"][key] == sum(c[field] for c in calls), "Incorrect counters")
    deps = read("requirements.lock").replace("\\\n", " ").splitlines()
    require(len(deps) == 159, "Unexpected dependency count")
    for dep in deps:
        require(
            re.fullmatch(r"[\w.+-]+==[\w.+!-]+(?:\s+--hash=sha256:[a-f0-9]{64})+\s*", dep)
            is not None,
            "Expected only pinned packages with hashes",
        )
    core = ("strands-harness", "strands-agents", "bedrock-agentcore", "mcp", "mcp-proxy-for-aws")
    for pkg in core:
        require(
            any(d.split()[0] == f"{pkg}=={template['versions'][pkg]}" for d in deps),
            f"Dependency mismatch: {pkg}",
        )
    for filename in ("refund.py", "runtime_tools.py.tmpl"):
        ast.parse(read(filename))
    require(
        "x-amzn-bedrock-agentcore-policy-session-id" in read("runtime_tools.py.tmpl"),
        "Missing policy session header",
    )


if __name__ == "__main__":
    verify_hashes(ROOT)
    verify_fixture(ROOT)
    print("PASS: 12 file hashes, 159 locked dependencies, 2 orders, 3 expected refund cases.")
    print("Offline data validation only. No live calls or enforcement checks.")
