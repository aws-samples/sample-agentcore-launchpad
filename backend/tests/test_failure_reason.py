"""One sentence out of a stored failure, with nothing private left in it."""

import pytest

from app.core.failure_reason import MAX_CHARS, short_reason


def test_aws_boilerplate_is_dropped_and_one_sentence_kept():
    assert short_reason(
        "ValidationException: An error occurred (ValidationException) when calling the "
        "UpdateAgentRuntime operation: Execution role is missing required permissions. "
        "Ensure the role can pull the image."
    ) == "Execution role is missing required permissions"


def test_lines_are_joined_and_long_lists_collapsed():
    assert short_reason(
        "ParamValidationError: Parameter validation failed:\nUnknown parameter in memory"
    ) == "Parameter validation failed: Unknown parameter in memory"
    assert short_reason(
        "RuntimeError: could not resolve ['strands-agents[otel]>=1.0,<2', 'bedrock-agentcore"
        "==1.17.*', 'aws-opentelemetry-distro>=0.10,<1']: no matching version"
    ) == "could not resolve […]: no matching version"


@pytest.mark.parametrize("secret", [
    "https://mcpuser:hunter2-pass@tools.example.com/mcp",
    "https://tools.internal.example.com:8443/mcp?token=abc",
    "AKIAIOSFODNN7EXAMPLE",
    "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcDEF123",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcDEF123",
    "api_key=sk-live-123",
    "password: 'two words'",
    '"client_secret": "s3cr3t"',
    "aws_secret_access_key=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "10.0.12.7:5432",
    "fe80::1ff:fe23:4567:890a",
    "ip-10-0-1-5.us-west-2.compute.internal",
    "db.corp.example.com",
    "localhost:8000",
    "arn:aws:iam::111122223333:role/launchpad-exec",
    "111122223333",
    "/home/ubuntu/workspace/app/main.py",
    "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678",
    "river@example.com",
])
def test_credentials_and_internal_addresses_never_survive(secret):
    reason = short_reason(f"RuntimeError: cannot reach {secret} now")
    assert reason.startswith("cannot reach") and "…" in reason
    for part in ("hunter2", "mcpuser", "example", "EXAMPLE", "eyJ", "sk-live", "two words",
                 "words", "s3cr3t", "wJalr", "10.0", "10-0", "fe80", "localhost", "8000",
                 "111122223333", "ubuntu", "a1b2c3", "river@"):
        assert part not in reason, (part, reason)


def test_a_password_that_ends_a_url_in_text_is_hidden_when_its_address_is_known():
    url = "https://mcpuser:pa ss'word@tools.example.com/mcp"
    reason = short_reason(f"RuntimeError: {'x' * 60} {url} failed", known=[url])
    assert "word" not in reason and "mcpuser" not in reason


def test_it_is_short_and_empty_stays_none():
    assert short_reason(None) is None
    assert short_reason("  ") is None
    long = short_reason("RuntimeError: " + "word " * 100)
    assert len(long) <= MAX_CHARS and long.endswith("…")
    # nothing but the class name is still worth saying
    assert short_reason("TimeoutError: ") == "TimeoutError"
