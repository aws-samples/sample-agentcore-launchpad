"""A stored failure as it is shown: one sentence with nothing private left in it, or all of it
without its credentials."""

import json
import time

import pytest

from app.core import failure_reason
from app.core.failure_reason import MAX_CHARS, short_reason, whole_reason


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


# the independent review's inputs (2027-01-02), each of which used to come out whole
REVIEWED = {
    r'rejected {\"Authorization\":\"abc123secret\"} by the gateway': "abc123secret",
    "Incorrect API key provided: sk-proj-AbCd1234EfGh5678": "AbCd1234EfGh5678",
    "Incorrect API key provided: sk-ant-api03-Zx9_Qw-8rTy" + "Aa1-" * 20 + "TAIL99": "TAIL99",
    "cannot reach mcp.acme.ai/v1?sig=AbC123 now": "acme",
    "invalid password hunter2": "hunter2",
    "refused with cookie: session=abcd1234": "abcd1234",
    "refused with x-auth: abcd1234": "abcd1234",
    "cannot reach tools.acme.co.jp now": "acme",
    'cannot reach "db-prod" now': "db-prod",
    "cannot reach redis-primary:6379 now": "redis-primary",
}


@pytest.mark.parametrize("text", REVIEWED)
def test_what_the_review_found_is_hidden(text):
    reason = short_reason(f"RuntimeError: {text}")
    assert REVIEWED[text] not in reason and "…" in reason
    for part in ("sk-", "sig=", "6379", "session=", "abc123"):
        assert part not in reason, (part, reason)


@pytest.mark.parametrize(("text", "secret"), [
    (r'sent {\\"x-api-key\\": \\"abc123secret\\"}', "abc123secret"),
    ("bad token ghp_16C7e42F292c6912E7710c838347Ae178B4a", "16C7e42F"),
    ("bad token github_pat_11ABCDEFG0123456789", "11ABCDEFG"),
    ("slack said no to xoxb-123456789012-abcdefGHIJ", "abcdefGHIJ"),
    ("bad key AIzaSyA-1234567890abcdefghijklmnopq", "SyA-12"),
    ("Cookie: a=b1; session=abcd1234; path=x1 refused", "abcd1234"),
    ("Authorization: Basic dXNlcjpwYXNz was refused", "dXNlcjpwYXNz"),
    ("connection to db-prod refused", "db-prod"),
    ("could not connect to host db01", "db01"),
    ("Name or service not known: db-prod", "db-prod"),
    ("the JWT eyJhbGciOiJIUzI1NiJ9 was rejected", "eyJ"),
    ("password: hunter2", "hunter2"),
    ("secret key is 'correct horse'", "correct"),
    ("the api key supplied letmein-please", "letmein"),
    ("request 3f2a9c1e-77aa-4c1b-9d55-0c2a7be01f33 failed", "77aa"),
    ("-----BEGIN RSA PRIVATE KEY----- MIIEow cut", "MIIEow"),
])
def test_other_ways_a_secret_or_a_host_is_written(text, secret):
    reason = short_reason(f"RuntimeError: {text}")
    assert secret not in reason and "…" in reason


def test_a_value_aws_echoes_is_hidden_whole():
    echoed = (r"{\"env\":{\"A\":\"it's plain\",\"Authorization\":\"abc123secret\"}}")
    assert short_reason(
        "ValidationException: An error occurred (ValidationException) when calling the "
        f"CreateAgentRuntime operation: 1 validation error detected: Value '{echoed}' at "
        "'environmentVariables' failed to satisfy constraint: Member must have length less "
        "than or equal to 5000"
    ) == ("1 validation error detected: Value '…' at 'environmentVariables' failed to satisfy "
          "constraint: Member must have length less than or equal to 5000"[:MAX_CHARS - 1] + "…")
    # cut before its end, and a second one behind the first
    assert "plain" not in short_reason(f"ValidationException: bad: Value '{echoed[:20]}")
    two = short_reason("ValidationException: Value 'plain-a' at 'a' failed; "
                       "Value 'plain-b' at 'b' failed")
    assert two == "Value '…' at 'a' failed; Value '…' at 'b' failed"
    assert short_reason("RuntimeError: runtime returned error: {'code': -32600, 'data': "
                        "[{'input': {'prompt': 'my own words'}}]}") == "runtime returned error: {…}"


EVERYDAY = [
    ("ConflictException: An error occurred (ConflictException) when calling the CreateHarness "
     "operation: An agent with the specified name already exists. Use a different name.",
     "An agent with the specified name already exists"),
    ('ParamValidationError: Parameter validation failed:\nUnknown parameter in memory: '
     '"agentCoreMemoryConfiguration", must be one of: optionalValue',
     'Parameter validation failed: Unknown parameter in memory: "agentCoreMemoryConfiguration", '
     "must be one of: optionalValue"),
    ("RuntimeError: pip install failed for ['strands-agents[otel]>=1.0,<2', 'fastapi']: ERROR: "
     "Could not find a version that satisfies the requirement greenlet==3.5.4 (from versions: "
     "3.1.0, 3.1.1)",
     "pip install failed for […]: ERROR: Could not find a version that satisfies the "
     "requirement greenlet==3.5.4 (from versions: 3.1.0, 3.1.1)"),
    ("TypeError: register_agent_record() missing 1 required positional argument: 'workspace'",
     "register_agent_record() missing 1 required positional argument: 'workspace'"),
    ("AppError: the Dockerfile uses an image of a private ECR repository, which a build cannot "
     "pull. Use a public base image.",
     "the Dockerfile uses an image of a private ECR repository, which a build cannot pull"),
    ("RuntimeClientError: An error occurred (RuntimeClientError) when calling the InvokeHarness "
     "operation: Runtime initialization time exceeded. Please make sure that it completes.",
     "Runtime initialization time exceeded"),
    ("ExpiredTokenException: The security token included in the request is expired",
     "The security token included in the request is expired"),
    ("ThrottlingException: Too many tokens per day, please wait before trying again",
     "Too many tokens per day, please wait before trying again"),
    ("RuntimeError: invalid password for this user", "invalid password for this user"),
    ("ModuleNotFoundError: No module named 'strands_tools.browser'",
     "No module named 'strands_tools.browser'"),
    ("FileNotFoundError: requirements.txt and main.py are missing at line 12",
     "requirements.txt and main.py are missing at line 12"),
    ("ResourceNotFoundException: Builtin evaluator Builtin.ContextRelevance does not exist",
     "Builtin evaluator Builtin.ContextRelevance does not exist"),
    ("AccessDeniedException: The role is not authorized to perform: bedrock:InvokeModel",
     "The role is not authorized to perform: bedrock:InvokeModel"),
]


@pytest.mark.parametrize(("error", "reason"), EVERYDAY)
def test_everyday_failures_stay_readable(error, reason):
    assert short_reason(error) == reason


@pytest.mark.parametrize("unit", ["a.", "a-", "a_", "a@", "'a", "{'", "key ", "x=", "a:", "1.",
                                  "/a", "Value '", "token", "sk-"])
def test_a_long_odd_error_is_read_in_no_time(unit):
    started = time.perf_counter()
    short_reason(f"RuntimeError: {unit * (40_000 // len(unit))}")
    assert time.perf_counter() - started < 0.5


def test_it_is_short_and_empty_stays_none():
    assert short_reason(None) is None
    assert short_reason("  ") is None
    long = short_reason("RuntimeError: " + "word " * 100)
    assert len(long) <= MAX_CHARS and long.endswith("…")
    # nothing but the class name is still worth saying
    assert short_reason("TimeoutError: ") == "TimeoutError"


# ── the whole error, for who may act on it ───────────────────────────────────


@pytest.mark.parametrize("error", [error for error, _ in EVERYDAY])
def test_an_everyday_failure_is_shown_whole(error):
    assert whole_reason(error) == error


@pytest.mark.parametrize("error", [
    "ClientError: An error occurred (AccessDeniedException) when calling the CreateAgentRuntime "
    "operation: User: arn:aws:sts::111122223333:assumed-role/x/y is not authorized to perform: "
    "secretsmanager:GetSecretValue on resource: arn:aws:secretsmanager:us-west-2:111122223333:"
    "secret:launchpad/idp-AbC123",
    "cannot get bedrock-agentcore:GetResourceApiKey on arn:aws:bedrock-agentcore:us-west-2:"
    "111122223333:token-vault/default",
    "InvalidClientTokenId: The security token included in the request is invalid.",
    "InvalidTokenException: token expired\n  File \"/srv/app/token_vault.py\", line 5, in get\n"
    "    token = get_token(name)",
    "max_tokens: 4096 is above the limit; input tokens: 5",
    "ERROR: No matching distribution found for tokenizers==0.9.9",
    "docker run -u 1000:1000 image: PASS: 3, failed: 0",
    "build failed: s3://bucket/agents/a/context.zip at ip-10-0-1-5.ec2.internal:8443",
    "api key Connection 'openai' not found; credential provider launchpad-idp was not found",
])
def test_what_is_needed_to_find_the_cause_stays(error):
    assert whole_reason(error) == error


@pytest.mark.parametrize(("text", "secret"), [
    (r'sent {\\"x-api-key\\": \\"abc123secret\\"}', "abc123secret"),
    ("refused with x-auth: abcd1234", "abcd1234"),
    ("Cookie: a=b1; session=abcd1234; path=x1 refused", "abcd1234"),
    ("Authorization: Basic dXNlcjpwYXNz was refused", "dXNlcjpwYXNz"),
    ("Incorrect API key provided: sk-proj-AbCd1234EfGh5678", "AbCd1234EfGh5678"),
    ("bad token ghp_16C7e42F292c6912E7710c838347Ae178B4a", "16C7e42F"),
    ("secret key is 'correct horse'", "correct"),
    ("aws_secret_access_key=wJalrXUtnFEMI/K7MDENG", "wJalr"),
    ("key AKIAIOSFODNN7EXAMPLE was used", "AKIAIOSFODNN7EXAMPLE"),
    ("pip --extra-index-url https://ci:hunter2@pypi.example.com/simple", "hunter2"),
    ("npx server --api-key hunter2 --port 1", "hunter2"),
    ("DB_PASS=hunter2 is wrong", "hunter2"),
    ("GITLAB_PAT=hunter2 is wrong", "hunter2"),
    ("curl -u admin:hunter2 https://h.example.com failed", "hunter2"),
    ("ENCRYPTION_KEY=hunter2 is too short", "hunter2"),
    ("Set-Cookie: session=hunter2; Path=/", "hunter2"),
    ("POST https://hooks.slack.com/services/T0/B0/hunter2 failed", "hunter2"),
    ('headers [{"name": "X-Api-Key", "value": "hunter2"}]', "hunter2"),
    ("{'OPENAI_API_KEY': 'hunter2', 'REGION': 'x'}", "hunter2"),
    ("-----BEGIN RSA PRIVATE KEY----- MIIEow cut\nMIIEox", "MIIEo"),
    ("the JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abc was rejected", "eyJ"),
])
def test_a_credential_in_the_whole_error_is_hidden(text, secret):
    shown = whole_reason(f"RuntimeError: {text}")
    assert secret not in shown and shown.startswith("RuntimeError: ")
    assert whole_reason(shown) == shown  # a row that was masked when it was written
    assert secret not in short_reason(f"RuntimeError: {text}")


def test_the_text_around_a_credential_stays():
    assert whole_reason(
        "AccessDenied for arn:aws:iam::111122223333:role/x: API_TOKEN=abc123 was refused.\n"
        "Retry with another key"
    ) == ("AccessDenied for arn:aws:iam::111122223333:role/x: API_TOKEN=[redacted] was refused.\n"
          "Retry with another key")


def test_a_named_value_is_hidden_however_it_is_written():
    value = "it's \"odd\" \\ é"
    for text in (value, repr(value), json.dumps(value)):
        for shown in (whole_reason(f"E: {text} x", values=[value]),
                      short_reason(f"E: {text} x", values=[value])):
            assert "odd" not in shown and shown.endswith("x")
    assert whole_reason("prod-db and prod", values=["prod"]) == "[redacted]-db and [redacted]"
    assert whole_reason("production", values=["prod"]) == "production"


@pytest.mark.parametrize("unit", ["a.", "a-", "'a", "{'", "x=", "token", "sk-", "--", "token=a:",
                                  '"token":"', "password ", "arn:token=", "\\", "\n", "://a:"])
def test_a_long_odd_error_is_shown_whole_in_no_time(unit):
    started = time.perf_counter()
    whole_reason(f"RuntimeError: {unit * (100_000 // len(unit))}")
    assert time.perf_counter() - started < 0.5


# ── masked, then cut ─────────────────────────────────────────────────────────

CUT = {
    "shape": ("sk-fakeshaped1234567890", "sk-fakesha"),
    "name": ("aws_secret_access_key=fakeawssecret6value", "fakeaws"),
    "quoted": ('"password": "correct horse battery staple"', "correct"),
    "escaped": (r'\"client_secret\": \"fake value of it\"', "fake value"),
    "url": ("https://user:fake-pw-12@db.example.test/x", "fake-pw"),
    "bearer": ("Authorization: Bearer fakebearer.token.value", "fakebearer"),
    "header": ('{"name": "X-Api-Key", "value": "fake header value"}', "fake header"),
    "key": ("-----BEGIN PRIVATE KEY-----\nZmFrZWtleQ==\nZmFrZQ==\n-----END PRIVATE KEY-----",
            "ZmFr"),
}


def _words(kind):
    """What must not be left of it, the later words of a value with spaces too."""
    return {"quoted": ["correct", "horse", "battery", "staple"],
            "escaped": ["fake", "value", "of it"],
            "header": ["fake", "header value"]}.get(kind) or [CUT[kind][1][:6]]


@pytest.mark.parametrize("kind", CUT)
@pytest.mark.parametrize("limit", [200, failure_reason._SCAN_CHARS])
def test_no_part_of_a_credential_is_left_where_an_error_is_cut(kind, limit):
    """Wherever the cut falls in it, also where only the first part of a long text is read."""
    secret = CUT[kind][0]
    for offset in range(len(secret) + 2):
        error = f"{'x ' * ((limit - offset) // 2)}{secret} and on {'y ' * limit}"
        kept = failure_reason.kept_reason(error, limit)
        assert len(kept) <= limit and kept.startswith("x x")
        assert not [w for w in _words(kind) if w in kept], (offset, kept[-60:])


@pytest.mark.parametrize("kind", CUT)
def test_what_is_masked_does_not_pull_half_a_credential_into_view(kind):
    """A long value gets shorter when it is masked, and the end of the scanned part moves up."""
    secret = CUT[kind][0]
    scan = failure_reason._SCAN_CHARS
    for offset in range(len(secret) + 2):
        head = f"token={'z' * (scan - offset - 7)} "
        for shown in (failure_reason.kept_reason(f"{head}{secret} {'y ' * 99}", 500),
                      short_reason(f"{head}{secret} {'y ' * 99}") or ""):
            assert not [w for w in _words(kind) if w in shown], (offset, shown)


def test_a_kept_error_is_cut_at_a_word():
    kept = failure_reason.kept_reason
    assert kept("RuntimeError: no such fake-plain-value", 30) == "RuntimeError: no such"
    assert kept("RuntimeError: no such file", 26) == "RuntimeError: no such file"
    assert kept("one two three", 7) == "one two"
    assert kept("部署失败" * 10, 6) == "部署失败部署"  # a language without spaces
    assert kept("x" * 50, 10) == failure_reason.HIDDEN
    assert kept(None, 10) == kept("", 10) == ""
    assert kept("cannot reach https://u:a/b@h.test/x", 200, ["https://u:a/b@h.test/x"]) == (
        "cannot reach https://***@h.test/x")


def test_keeping_a_huge_error_is_quick():
    started = time.perf_counter()
    for unit in ("password=abc ", "token ", "\"'", "\\", "a", '{"token": "abc"}, ', "auth:"):
        failure_reason.kept_reason(unit * 400_000, 500)
    assert time.perf_counter() - started < 2
