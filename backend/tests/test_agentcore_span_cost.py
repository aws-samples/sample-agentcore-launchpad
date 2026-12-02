"""AgentCore Observability's native span cost (`aws.cost.total`, agent cost visibility).

What is worth pinning: AgentCore's own figure wins wherever it priced a span; the price
map prices only the LLM tokens AgentCore left unpriced (never both for one call); a span
AgentCore marked `unavailable` never blanks an aggregate and makes the figure `partial`;
non-model spend (Runtime compute, Gateway, Memory, tools) is charged to the agent that
caused it; and every figure says where it came from.
"""

import json
from types import SimpleNamespace

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.dlc import cost as dlc_cost
from app.models.ledger import Agent
from app.services import costs as cost_service
from app.services import observability as obs
from app.services.workspace import WorkspaceContext

PRICES = {"claude-sonnet": {"input": 3.0, "output": 15.0}}
CALLER_ARN = ("arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/"
              "hr_assistant-GIRksPB4NZ/runtime-endpoint/DEFAULT:DEFAULT")


@pytest.fixture
def ctx():
    return WorkspaceContext(account_id="111122223333", region="us-west-2", resources={})


# ── the Logs Insights snippet ───────────────────────────────────────────────────


def test_the_queries_parse_the_figure_and_never_sum_the_raw_field():
    """Summing a JSON field that holds the string `unavailable` in one row blanks the
    whole stats result (verified live), so the number is `parse`d out of @message."""
    for query in (obs.q_trace_aggregates(), obs.q_session_aggregates(),
                  obs.q_traces_for_sessions(["session-0001"]), obs.q_tokens_by_model(),
                  obs.q_cost_by_resource(), cost_service.q_cost_by_service(),
                  cost_service.q_cost_by_model(), cost_service.q_cost_by_session()):
        assert 'parse @message /"aws\\.cost\\.total":' in query
        assert "sum(attributes.aws.cost.total)" not in query
        assert "attributes.aws.cost.total *" not in query


# ── blending one aggregate row ──────────────────────────────────────────────────


def test_a_row_without_the_aws_columns_is_priced_as_before():
    row = {"tokens_in": "1000000", "tokens_out": "0"}
    cost = obs.blended_cost(row, "claude-sonnet", PRICES)
    assert cost == {"usd": pytest.approx(3.0), "source": "estimate", "partial": False}


def test_aws_figure_wins_and_only_unpriced_tokens_hit_the_price_map():
    # AgentCore priced its calls at $0.5; 1M input tokens it did not price → $3
    row = {"aws_cost": "0.5", "aws_priced": "4", "aws_unavailable": "0",
           "fb_in": "1000000", "fb_out": "0", "tokens_in": "9000000", "tokens_out": "0"}
    cost = obs.blended_cost(row, "claude-sonnet", PRICES)
    assert cost["usd"] == pytest.approx(3.5)
    assert cost["source"] == "mixed" and cost["partial"] is False
    only_aws = {**row, "fb_in": "0"}
    assert obs.blended_cost(only_aws, "claude-sonnet", PRICES) == {
        "usd": pytest.approx(0.5), "source": "aws", "partial": False}


def test_unavailable_spans_and_unpriced_fallback_make_the_figure_partial():
    row = {"aws_cost": "0.2", "aws_priced": "1", "aws_unavailable": "2",
           "fb_in": "0", "fb_out": "0"}
    assert obs.blended_cost(row, None, PRICES)["partial"] is True
    # fallback tokens on a model the price map does not know: AWS part only, partial
    row = {"aws_cost": "0.2", "aws_priced": "1", "aws_unavailable": "0",
           "fb_in": "500", "fb_out": "0"}
    cost = obs.blended_cost(row, "amazon.nova-pro", PRICES)
    assert cost == {"usd": pytest.approx(0.2), "source": "aws", "partial": True}


def test_runtime_compute_can_be_left_out():
    row = {"aws_cost": "0.3", "aws_runtime_cost": "0.1", "aws_priced": "3",
           "aws_unavailable": "0", "fb_in": "0", "fb_out": "0"}
    assert obs.blended_cost(row, None, PRICES, exclude_runtime=True)["usd"] == pytest.approx(0.2)
    # only compute was priced: nothing AWS is left, so the row is the price-map figure
    compute_only = {**row, "aws_cost": "0.1"}
    cost = obs.blended_cost(compute_only, "claude-sonnet", PRICES, exclude_runtime=True)
    assert cost == {"usd": 0.0, "source": "estimate", "partial": False}


def test_sources_merge_into_one_label():
    assert obs.merge_cost_sources(["aws", "aws", None]) == "aws"
    assert obs.merge_cost_sources(["aws", "estimate"]) == "mixed"
    assert obs.merge_cost_sources([None]) is None


# ── one trace ───────────────────────────────────────────────────────────────────


def _span(span_id, name, attrs, parent=None, start=1, end=2):
    return {"spanId": span_id, "parentSpanId": parent, "name": name, "kind": "CLIENT",
            "startTimeUnixNano": start * 1_000_000_000, "endTimeUnixNano": end * 1_000_000_000,
            "attributes": attrs, "status": {"code": "OK"},
            "resource": {"attributes": {"service.name": "hr_assistant.DEFAULT"}}}


def test_a_trace_counts_every_aws_priced_span_once_and_prices_the_rest(monkeypatch):
    usage = {"gen_ai.usage.input_tokens": 1000, "gen_ai.usage.output_tokens": 100,
             "gen_ai.request.model": "claude-sonnet", "gen_ai.operation.name": "chat"}
    spans = [
        _span("a", "invoke_agent Strands Agents",
              {**usage, "gen_ai.operation.name": "invoke_agent",
               "gen_ai.system": "strands-agents"}),
        # Strands wrapper + provider span of ONE call: only the provider is priced
        _span("w", "chat", {**usage, "gen_ai.system": "strands-agents"}, parent="a"),
        _span("p", "chat claude-sonnet", {**usage, "gen_ai.system": "aws.bedrock",
                                          "aws.cost.total": 0.0045,
                                          "aws.cost.currency": "USD"}, parent="w"),
        _span("g", "AgentCore.Gateway.InvokeTool",
              {"aws.cost.total": 0.000005, "aws.cost.currency": "USD",
               "aws.resource.type": "AWS::BedrockAgentCore::Gateway"}, parent="a"),
        # a call AgentCore could not price: the price map does, and the trace is partial
        _span("u", "chat claude-sonnet", {**usage, "gen_ai.system": "aws.bedrock",
                                          "aws.cost.total": "unavailable"}, parent="w"),
    ]

    def fake_run(queries, hours, logs=None, **kw):
        if "spans" in queries:
            return {"spans": [{"@message": json.dumps(s)} for s in spans]}
        return {"events": []}

    monkeypatch.setattr(obs, "run_insights_queries", fake_run)
    monkeypatch.setattr(obs, "cached", lambda key, force, build: build())
    monkeypatch.setattr(obs, "get_settings",
                        lambda: SimpleNamespace(model_prices=PRICES, model_prices_meta={}))
    db = SessionLocal()
    try:
        out = obs.get_trace("0" * 32, "24h", db, WorkspaceContext(
            account_id="111122223333", region="us-west-2", resources={}))
    finally:
        db.close()
    by_id = {s["span_id"]: s for s in out["spans"]}
    assert by_id["p"]["cost_source"] == "aws" and by_id["p"]["est_cost_usd"] == 0.0045
    assert by_id["g"]["cost_source"] == "aws" and by_id["g"]["resource_type"] == "Gateway"
    assert by_id["u"]["cost_unavailable"] is True and by_id["u"]["cost_source"] == "estimate"
    fallback = (1000 * 3.0 + 100 * 15.0) / 1e6
    assert out["meta"]["est_cost_usd"] == pytest.approx(0.0045 + 0.000005 + fallback)
    assert out["meta"]["cost_source"] == "mixed"
    assert out["meta"]["cost_partial"] is True


def test_span_aws_cost_reads_numbers_and_unavailable():
    assert obs.span_aws_cost({"aws.cost.total": 0.25}) == (0.25, False)
    assert obs.span_aws_cost({"aws.cost.total": "unavailable"}) == (None, True)
    assert obs.span_aws_cost({"aws.cost.total": 1, "aws.cost.currency": "EUR"}) == (None, False)
    assert obs.span_aws_cost({}) == (None, False)


# ── per-session metrics (Agent-DLC criteria, eval run cost) ───────────────────


def test_session_metrics_keep_runtime_compute_apart(monkeypatch, ctx):
    rows = [
        # an agent turn AgentCore priced
        {"traceId": "t1", "session_id": "session-0001", "start_ns": "1000000000",
         "end_ns": "3000000000", "tokens_in": "1000", "tokens_out": "100",
         "aws_cost": "0.004", "aws_priced": "2", "aws_unavailable": "0", "fb_in": "0",
         "fb_out": "0", "model": "claude-sonnet"},
        # AgentCore's compute span: a zero-length trace of its own
        {"traceId": "t2", "session_id": "session-0001", "start_ns": "5000000000",
         "end_ns": "5000000000", "tokens_in": "0", "tokens_out": "0",
         "aws_cost": "0.0002", "aws_runtime_cost": "0.0002", "aws_priced": "1",
         "aws_unavailable": "0", "fb_in": "0", "fb_out": "0"},
    ]
    monkeypatch.setattr(obs, "logs_client", lambda workspace: object())
    monkeypatch.setattr(obs, "run_insights_queries",
                        lambda queries, hours, logs=None, **kw: {"traces": rows})
    out = obs.session_metrics_bulk(["session-0001"], ctx)["session-0001"]
    assert out["cost_usd"] == pytest.approx(0.004)
    assert out["cost_source"] == "aws"
    assert out["runtime_cost_usd"] == pytest.approx(0.0002)
    assert out["latency_ms"] == pytest.approx(2000.0)


# ── attribution: who spent it ───────────────────────────────────────────────────


def test_client_service_names_the_calling_runtime():
    assert cost_service.client_service(CALLER_ARN) == "hr_assistant.DEFAULT"
    assert cost_service.client_service(
        "arn:aws:bedrock-agentcore:us-west-2:1:runtime/harness_x-AbCdEfGhIj") == "harness_x.DEFAULT"
    assert cost_service.client_service("") is None
    assert cost_service.client_service("arn:aws:bedrock-agentcore:us-west-2:1:gateway/gw") is None


def _seed_agent() -> str:
    db = SessionLocal()
    try:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="hr-assistant", method="zip_runtime",
                      status="active", resource_id="hr_assistant-GIRksPB4NZ",
                      spec={"name": "hr-assistant"})
        db.add(agent)
        db.commit()
        return agent.id
    finally:
        db.close()


def _stub_cost_insights(monkeypatch, results):
    monkeypatch.setattr(cost_service, "logs_client", lambda workspace: object())
    monkeypatch.setattr(cost_service, "run_insights_queries",
                        lambda queries, hours, logs=None, **kw: {
                            k: v for k, v in results.items() if k in queries})
    monkeypatch.setattr(cost_service, "get_settings",
                        lambda: SimpleNamespace(model_prices=PRICES))
    monkeypatch.setattr(cost_service, "cached", lambda key, force, build: build())


COST_RESULTS = {
    "by_service": [
        # the agent's own spans: model calls AgentCore priced + its Runtime compute
        {"service": "hr_assistant.DEFAULT", "client": "", "tokens_in": "1000000",
         "tokens_out": "0", "llm_calls": "3", "sessions": "2", "model": "claude-sonnet",
         "aws_cost": "2.6", "aws_llm_cost": "2.5", "aws_runtime_cost": "0.1",
         "aws_priced": "5", "aws_unavailable": "0", "fb_in": "0", "fb_out": "0"},
        # the gateway's spans, recorded for the calling runtime
        {"service": "launchpad-gw-abc", "client": CALLER_ARN, "tokens_in": "0",
         "tokens_out": "0", "llm_calls": "0", "sessions": "2", "aws_cost": "0.01",
         "aws_llm_cost": "0", "aws_runtime_cost": "0", "aws_priced": "2",
         "aws_unavailable": "0", "fb_in": "0", "fb_out": "0"},
    ],
    "by_model": [
        {"service": "hr_assistant.DEFAULT", "model": "claude-sonnet", "tokens_in": "1000000",
         "tokens_out": "0", "llm_calls": "3", "aws_cost": "2.5", "aws_llm_cost": "2.5",
         "aws_priced": "3", "aws_unavailable": "0", "fb_in": "0", "fb_out": "0"},
    ],
    "by_session": [],
}


def test_gateway_spend_is_charged_to_the_calling_agent(monkeypatch, ctx):
    agent_id = _seed_agent()
    _stub_cost_insights(monkeypatch, COST_RESULTS)
    db = SessionLocal()
    try:
        report = cost_service.cost_report(db, ctx, range_key="24h")
    finally:
        db.close()
    [row] = [r for r in report["by_agent"] if r["agent_id"] == agent_id]
    # AgentCore's model figure ($2.5, not 1M × $3) + compute $0.1 + gateway $0.01
    assert row["est_cost_usd"] == pytest.approx(2.61)
    assert row["aws_runtime_usd"] == pytest.approx(0.1)
    assert row["sessions"] == 2  # the gateway's rows do not count the sessions again
    assert row["cost_source"] == "aws"
    assert report["cost_source"] == "aws"
    assert all(r["service"] != "launchpad-gw-abc" for r in report["by_agent"])
    [model] = report["by_model"]
    assert model["est_cost_usd"] == pytest.approx(2.5) and model["cost_source"] == "aws"


def test_month_to_date_adds_what_agentcore_priced_beyond_models(monkeypatch, ctx):
    _seed_agent()
    _stub_cost_insights(monkeypatch, COST_RESULTS)
    db = SessionLocal()
    try:
        usd = cost_service.month_to_date_usd(db, ctx)
    finally:
        db.close()
    assert usd == pytest.approx(2.5 + 0.1 + 0.01)


def test_history_per_session_leaves_runtime_compute_to_the_runtime_part(monkeypatch, ctx):
    agent_id = _seed_agent()
    _stub_cost_insights(monkeypatch, COST_RESULTS)
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        per_session, basis = dlc_cost._per_session_from_history(db, agent, ctx)
    finally:
        db.close()
    assert basis == "history_7d"
    assert per_session == pytest.approx((2.61 - 0.1) / 2)


# ── the dashboard ───────────────────────────────────────────────────────────────


def test_dashboard_adds_non_model_spend_once(monkeypatch, ctx):
    results = {
        "series": [], "totals": [{"traces": "2", "errors": "0"}], "distincts": [], "tools": [],
        "tokens_by_model": [
            {"model": "claude-sonnet", "tokens_in": "1000000", "tokens_out": "0",
             "aws_cost": "2.5", "aws_priced": "3", "aws_unavailable": "0",
             "fb_in": "0", "fb_out": "0"},
        ],
        "cost_by_resource": [
            {"resource_type": "inference", "usd": "2.5", "priced": "3", "unavailable": "0"},
            {"resource_type": "AWS::BedrockAgentCore::Runtime", "usd": "0.1", "priced": "1",
             "unavailable": "0"},
            {"resource_type": "AWS::BedrockAgentCore::Gateway", "usd": "0.01", "priced": "2",
             "unavailable": "1"},
        ],
    }
    monkeypatch.setattr(obs, "run_insights_queries", lambda queries, hours, **kw: results)
    monkeypatch.setattr(obs, "cached", lambda key, force, build: build())
    monkeypatch.setattr(obs, "get_settings",
                        lambda: SimpleNamespace(model_prices=PRICES, model_prices_meta={}))
    out = obs.get_dashboard("24h", ctx)
    tokens = out["tiles"]["tokens"]
    assert tokens["est_cost_usd"] == pytest.approx(2.61)  # the inference row is not re-added
    assert tokens["cost_source"] == "aws" and tokens["cost_partial"] is True
    assert [r["resource_type"] for r in out["cost_by_resource"]] == [
        "inference", "Runtime", "Gateway"]
    assert out["tokens_by_model"][0]["cost_source"] == "aws"


# ── evaluation prices (2026-12-01 change) ─────────────────────────────────────


def test_eval_prices_carry_the_orchestration_fee():
    prices = dlc_cost.eval_prices()
    assert prices["orchestration_per_1k_tasks_usd"] == 0.5
    assert prices["managed_input_per_1k_usd"] == 0.0002
    assert prices["managed_output_per_1k_usd"] == 0.001
    assert dlc_cost.orchestration_usd(2000, prices) == pytest.approx(1.0)
