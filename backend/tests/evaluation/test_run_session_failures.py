"""A partially failed batch records which sessions it skipped, and why.

Live 2026-10-09 (prod, runs 7b02644fbdcb / db19fbfeec45): COMPLETED_WITH_ERRORS with
"2 of 16" / "5 of 16 sessions failed during batch evaluation." — every failed session
carried ``LogEventMissingException`` (Harness runtime log events of whole event-loop
cycles never arrived) and one code evaluator ``NO_SPANS``. The row only kept the AWS
sentence, so the console could neither say why nor that a retry cannot help.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import OperationalError

import app.evaluation.agentcore_eval as ac
import app.evaluation.service as svc
from app.core.errors import AppError
from tests.evaluation.test_resume import get_run, make_run

MISSING = ("Session span data is incomplete. Span with ID: 141288c7b97bdc64 and name: "
           "execute_tool web-search-tool___WebSearch is missing a corresponding log event.")


def _record(sid, evaluator="Builtin.Correctness", error_type=None, message=None, score=None):
    attrs = {"session.id": sid, "gen_ai.evaluation.name": evaluator}
    if message:
        attrs["error.type"] = error_type
        attrs["error.message"] = message
    else:
        attrs["gen_ai.evaluation.score.value"] = score
    return attrs


def _result(failed, total=4, status="COMPLETED_WITH_ERRORS"):
    return {
        "status": status,
        "errorDetails": [f"{failed} of {total} sessions failed during batch evaluation."]
        if failed else [],
        "evaluationResults": {
            "numberOfSessionsFailed": failed, "totalNumberOfSessions": total,
            "evaluatorSummaries": [
                {"evaluatorId": "Builtin.Correctness", "statistics": {"averageScore": 0.5},
                 "totalEvaluated": total, "totalFailed": failed},
            ],
        },
        "outputConfig": {"cloudWatchConfig": {"logGroupName": "g", "logStreamName": "s"}},
    }


SIDS = ["s1", "s2", "s3", "s4"]


def test_telemetry_only_failures_are_classified_and_ordered():
    records = [
        _record("s1", score=1.0),
        _record("s3", error_type="LogEventMissingException", message=MISSING),
        _record("s3", "Custom.ToolSurface", error_type="NO_SPANS",
                message="evaluationInput.sessionSpans is empty or missing"),
        _record("s2", error_type="LogEventMissingException", message=MISSING),
    ]

    summary = ac.summarize_session_failures(_result(2), records, SIDS)

    assert summary["total"] == 4 and summary["failed"] == 2
    assert summary["kind"] == "telemetry_incomplete"
    assert [(s["session_id"], s["index"], s["kind"]) for s in summary["sessions"]] == [
        ("s2", 2, "telemetry_incomplete"), ("s3", 3, "telemetry_incomplete"),
    ]
    assert summary["sessions"][0]["error_type"] == "LogEventMissingException"


def test_an_evaluator_error_on_a_session_makes_it_an_evaluator_failure():
    records = [
        _record("s1", error_type="LogEventMissingException", message=MISSING),
        _record("s2", error_type="ValidationException", message="placeholder missing"),
        _record("s2", error_type="LogEventMissingException", message=MISSING),
    ]

    summary = ac.summarize_session_failures(_result(2), records, SIDS)

    assert summary["kind"] == "mixed"
    assert [s["kind"] for s in summary["sessions"]] == ["telemetry_incomplete", "evaluator_error"]


def test_evaluator_errors_only():
    records = [_record("s4", error_type="ThrottlingException", message="Rate exceeded")]

    summary = ac.summarize_session_failures(_result(1), records, SIDS)

    assert summary["kind"] == "evaluator_error"
    assert summary["sessions"][0]["index"] == 4


def test_failures_the_stream_does_not_show_are_unknown():
    summary = ac.summarize_session_failures(_result(3), [], SIDS)

    assert summary == {"total": 4, "failed": 3, "kind": "unknown", "sessions": []}


def test_nothing_failed_is_no_summary():
    assert ac.summarize_session_failures(
        _result(0, status="COMPLETED"), [_record("s1", score=1.0)], SIDS) is None


def _stream(monkeypatch, records):
    reads = []

    def read(_logs, group, stream, **_):
        reads.append((group, stream))
        return records

    monkeypatch.setattr(svc.ac, "read_result_records", read)
    return reads


def _evaluator_run(**fields):
    run_id = make_run(**fields)
    db = svc.SessionLocal()
    run = db.get(svc.EvalRun, run_id)
    run.mode = "evaluators"
    run.session_ids = list(SIDS)
    db.commit()
    db.close()
    return run_id


def test_a_partial_finish_stores_the_summary_with_one_stream_read(monkeypatch):
    run_id = _evaluator_run(status="evaluating", batch_eval_id="run_p-1")
    reads = _stream(monkeypatch, [
        _record("s1", score=1.0),
        _record("s2", error_type="LogEventMissingException", message=MISSING),
    ])
    result = _result(1)
    # a code evaluator without an average forces parse_eval_scores to read too
    result["evaluationResults"]["evaluatorSummaries"].append(
        {"evaluatorId": "Custom.Code", "statistics": {}, "totalEvaluated": 3})

    svc._finish_from_result(run_id, "evaluators", result, workspace=MagicMock())

    run = get_run(run_id)
    assert run.status == "completed"
    assert run.error == "1 of 4 sessions failed during batch evaluation."
    assert run.session_failures["kind"] == "telemetry_incomplete"
    assert run.session_failures["sessions"][0]["session_id"] == "s2"
    assert len(reads) == 1


def test_a_clean_finish_stores_no_summary(monkeypatch):
    run_id = _evaluator_run(status="evaluating", batch_eval_id="run_c-1")
    reads = _stream(monkeypatch, [_record("s1", score=1.0)])

    svc._finish_from_result(run_id, "evaluators", _result(0, status="COMPLETED"),
                            workspace=MagicMock())

    assert get_run(run_id).session_failures is None
    assert reads == []


def test_an_unreadable_stream_still_records_the_counts(monkeypatch):
    run_id = _evaluator_run(status="evaluating", batch_eval_id="run_u-1")

    def boom(*_a, **_k):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(svc.ac, "read_result_records", boom)

    svc._finish_from_result(run_id, "evaluators", _result(2), workspace=MagicMock())

    assert get_run(run_id).session_failures == {
        "total": 4, "failed": 2, "kind": "unknown", "sessions": []}


def _data(result):
    client = MagicMock()
    client.get_batch_evaluation.return_value = result
    return client


def test_reading_a_legacy_partial_runs_results_backfills_once(monkeypatch):
    run_id = _evaluator_run(status="completed", batch_eval_id="run_l-1",
                            error="1 of 4 sessions failed during batch evaluation.")
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: _data(_result(1)))
    _stream(monkeypatch, [_record("s3", error_type="LogEventMissingException", message=MISSING)])

    out = svc.run_results(get_run(run_id), workspace=MagicMock())

    assert out["available"] is True
    first = get_run(run_id).session_failures
    assert first["sessions"][0]["index"] == 3

    _stream(monkeypatch, [_record("s4", error_type="ThrottlingException", message="x")])
    svc.run_results(get_run(run_id), workspace=MagicMock())
    assert get_run(run_id).session_failures == first


def test_recheck_backfills_a_legacy_partial_run(monkeypatch):
    run_id = _evaluator_run(status="completed", batch_eval_id="run_r-1",
                            error="1 of 4 sessions failed during batch evaluation.")
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: _data(_result(1)))
    _stream(monkeypatch, [_record("s2", error_type="LogEventMissingException", message=MISSING)])

    run = svc.recheck_run(run_id, workspace=MagicMock())

    assert run.status == "completed"
    assert run.session_failures["kind"] == "telemetry_incomplete"
    assert run.scores == [{"evaluatorId": "Builtin.Correctness", "score": 0.5, "count": 4}]


@pytest.mark.parametrize("fields", [
    {"status": "completed", "error": None},
    {"status": "completed", "error": "1 of 4 sessions failed",
     "session_failures": {"total": 4, "failed": 1, "kind": "unknown", "sessions": []}},
])
def test_recheck_still_refuses_clean_or_summarized_completed_runs(monkeypatch, fields):
    run_id = _evaluator_run(batch_eval_id="run_n-1", **fields)
    client = _data(_result(1))
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: client)

    with pytest.raises(AppError) as err:
        svc.recheck_run(run_id, workspace=MagicMock())

    assert err.value.code == "run.not_recheckable"
    client.get_batch_evaluation.assert_not_called()


def test_recheck_never_puts_a_finished_run_back_to_polling(monkeypatch):
    run_id = _evaluator_run(status="completed", batch_eval_id="run_b-1",
                            error="1 of 4 sessions failed during batch evaluation.")
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: _data({"status": "IN_PROGRESS"}))

    with pytest.raises(AppError) as err:
        svc.recheck_run(run_id, workspace=MagicMock())

    assert err.value.code == "run.not_recheckable"
    run = get_run(run_id)
    assert run.status == "completed" and run.error.startswith("1 of 4")


# ── trace data AWS received but could not parse (telemetry_unparsed) ─────────
# Error types and message formats as published in the AgentCore devguide, "Diagnostic
# skill source": diagnose-evaluation-skill-source.html.
PARSE_ERRORS = {
    "ToolSpanMappingException":
        "Failed to parse tool_output from tool-span with spanId: a1 and scope: x",
    "AgentSpanMappingException":
        "Failed to parse user_query from agent-span with spanId: a1 and scope: x",
    "SpanEventParsingException": "Failed to parse event body for span with id: a1",
}


def _unparsed(sid, evaluator="Builtin.Correctness", error_type="ToolSpanMappingException"):
    return _record(sid, evaluator, error_type=error_type, message=PARSE_ERRORS[error_type])


@pytest.mark.parametrize("error_type", sorted(PARSE_ERRORS))
def test_a_span_aws_could_not_parse_is_its_own_kind(error_type):
    summary = ac.summarize_session_failures(
        _result(1), [_record("s1", score=1.0), _unparsed("s2", error_type=error_type)], SIDS)

    assert summary["kind"] == "telemetry_unparsed"
    assert summary["sessions"] == [{
        "session_id": "s2", "index": 2, "kind": "telemetry_unparsed",
        "error_type": error_type, "message": PARSE_ERRORS[error_type]}]


def test_a_parse_error_outranks_a_delivery_gap_on_the_same_session():
    records = [
        _record("s2", "Custom.ToolSurface", error_type="NO_SPANS", message="no spans"),
        _unparsed("s2"),
    ]

    session = ac.summarize_session_failures(_result(1), records, SIDS)["sessions"][0]

    assert session["kind"] == "telemetry_unparsed"
    assert session["error_type"] == "ToolSpanMappingException"


def test_an_evaluators_own_error_is_never_filed_as_a_parse_error():
    records = [
        _unparsed("s2"),
        _record("s2", "Custom.Judge", error_type="ValidationException", message="placeholder"),
    ]

    session = ac.summarize_session_failures(_result(1), records, SIDS)["sessions"][0]

    assert (session["kind"], session["error_type"]) == ("evaluator_error", "ValidationException")


@pytest.mark.parametrize("other", ["LogEventMissingException", "ThrottlingException"])
def test_parse_errors_next_to_another_reason_are_mixed(other):
    records = [_unparsed("s1"), _record("s2", error_type=other, message=MISSING if
               other == "LogEventMissingException" else "Rate exceeded")]

    summary = ac.summarize_session_failures(_result(2), records, SIDS)

    assert summary["kind"] == "mixed"
    assert summary["sessions"][0]["kind"] == "telemetry_unparsed"


def _failed_result():
    result = _result(4, status="FAILED")
    result["errorDetails"] = ["All 4 sessions failed during batch evaluation."]
    return result


def test_a_failed_batch_stores_why_every_session_failed(monkeypatch):
    run_id = _evaluator_run(status="evaluating", batch_eval_id="run_f-1")
    _stream(monkeypatch, [_unparsed(sid) for sid in SIDS])

    with pytest.raises(RuntimeError, match="batch evaluation ended FAILED — All 4 sessions"):
        svc._finish_from_result(run_id, "evaluators", _failed_result(), workspace=MagicMock())

    failures = get_run(run_id).session_failures
    assert (failures["kind"], failures["failed"], failures["total"]) == ("telemetry_unparsed", 4, 4)


def test_a_failed_insights_batch_stores_no_summary(monkeypatch):
    run_id = make_run(status="evaluating", batch_eval_id="run_f-2")
    reads = _stream(monkeypatch, [_unparsed("s1")])

    with pytest.raises(RuntimeError):
        svc._finish_from_result(run_id, "insights", _failed_result(), workspace=MagicMock())

    assert get_run(run_id).session_failures is None and reads == []


def _read_results(monkeypatch, run_id, result, records):
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: _data(result))
    _stream(monkeypatch, records)
    svc.run_results(get_run(run_id), workspace=MagicMock())
    return get_run(run_id).session_failures


def test_reading_a_stored_failed_runs_results_fills_in_the_reason(monkeypatch):
    run_id = _evaluator_run(status="failed", batch_eval_id="run_f-3", error="batch ended FAILED")

    failures = _read_results(
        monkeypatch, run_id, _failed_result(), [_unparsed(sid) for sid in SIDS])

    assert failures["kind"] == "telemetry_unparsed"
    assert get_run(run_id).status == "failed"


def test_a_failed_run_whose_batch_did_not_fail_is_left_alone(monkeypatch):
    # the poller gave up and AWS finished later: re-check settles that, not a read
    run_id = _evaluator_run(status="failed", batch_eval_id="run_f-4", error="still IN_PROGRESS")

    assert _read_results(monkeypatch, run_id, _result(1), [_unparsed("s2")]) is None


def _stored_before(kind="evaluator_error", error_type="ToolSpanMappingException"):
    return {"total": 4, "failed": 1, "kind": kind, "sessions": [{
        "session_id": "s2", "index": 2, "kind": "evaluator_error",
        "error_type": error_type, "message": "m"}]}


def _partial_run(batch_id, stored):
    return _evaluator_run(status="completed", batch_eval_id=batch_id, session_failures=stored,
                          error="1 of 4 sessions failed during batch evaluation.")


def test_a_summary_stored_before_the_kind_existed_is_refiled_from_the_records(monkeypatch):
    run_id = _partial_run("run_o-1", _stored_before())

    assert _read_results(
        monkeypatch, run_id, _result(1), [_unparsed("s2")])["kind"] == "telemetry_unparsed"


def test_a_stored_summary_keeps_an_evaluator_error_the_records_confirm(monkeypatch):
    run_id = _partial_run("run_o-2", _stored_before())

    failures = _read_results(monkeypatch, run_id, _result(1), [
        _unparsed("s2"),
        _record("s2", "Custom.Judge", error_type="ValidationException", message="placeholder"),
    ])

    assert failures["kind"] == "evaluator_error"


def test_an_expired_stream_does_not_wipe_a_stored_summary(monkeypatch):
    stored = _stored_before()
    run_id = _partial_run("run_o-3", stored)

    assert _read_results(monkeypatch, run_id, _result(1), []) == stored


def test_a_stored_evaluator_error_of_another_type_is_not_recomputed(monkeypatch):
    stored = _stored_before(error_type="ThrottlingException")
    run_id = _partial_run("run_o-4", stored)

    assert _read_results(monkeypatch, run_id, _result(1), [_unparsed("s2")]) == stored


def test_an_older_row_that_kept_another_first_error_is_refiled(monkeypatch):
    # NO_SPANS came first, the parse error second: the old code kept the first error and
    # filed the session under evaluator errors
    run_id = _partial_run("run_o-5", _stored_before(error_type="NO_SPANS"))

    failures = _read_results(monkeypatch, run_id, _result(1), [
        _record("s2", "Custom.ToolSurface", error_type="NO_SPANS", message="no spans"),
        _unparsed("s2"),
    ])

    assert failures["kind"] == "telemetry_unparsed"


UNKNOWN = {"total": 4, "failed": 4, "kind": "unknown", "sessions": []}


def _failed_run(batch_id, stored=None):
    return _evaluator_run(status="failed", batch_eval_id=batch_id, session_failures=stored,
                          error="RuntimeError: batch evaluation ended FAILED")


def test_reading_the_results_fills_in_a_summary_without_sessions(monkeypatch):
    # the stream could not be read when the batch ended
    failed = _failed_run("run_k-1", UNKNOWN)
    partial = _partial_run("run_k-2", {**UNKNOWN, "failed": 1})

    assert _read_results(monkeypatch, failed, _failed_result(), [
        _unparsed(sid) for sid in SIDS])["kind"] == "telemetry_unparsed"
    assert _read_results(
        monkeypatch, partial, _result(1), [_unparsed("s2")])["kind"] == "telemetry_unparsed"
    assert _read_results(
        monkeypatch, _failed_run("run_k-3", UNKNOWN), _failed_result(), []) == UNKNOWN


def _recheck(monkeypatch, run_id, result, read):
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: _data(result))
    monkeypatch.setattr(svc.ac, "read_result_records", read)
    return svc.recheck_run(run_id, workspace=MagicMock())


def _throttled(*_a, **_k):
    raise RuntimeError("ThrottlingException")


@pytest.mark.parametrize("read", [
    _throttled, lambda *_a, **_k: [], lambda *_a, **_k: [_unparsed("s1")],
], ids=["unreadable", "expired", "partly expired"])
def test_a_recheck_never_loses_the_reasons_a_run_has(monkeypatch, read):
    stored = ac.summarize_session_failures(
        _failed_result(), [_unparsed(sid) for sid in SIDS], SIDS)
    run_id = _failed_run("run_k-4", stored)

    run = _recheck(monkeypatch, run_id, _failed_result(), read)

    assert run.status == "failed" and run.session_failures == stored


def test_a_recheck_still_replaces_reasons_with_better_ones(monkeypatch):
    run_id = _failed_run("run_k-5", UNKNOWN)

    run = _recheck(monkeypatch, run_id, _failed_result(),
                   lambda *_a, **_k: [_unparsed(sid) for sid in SIDS])

    assert run.session_failures["kind"] == "telemetry_unparsed"


ENDED = datetime(2026, 1, 2, tzinfo=UTC)


def _ended_long_ago(run_id):
    db = svc.SessionLocal()
    db.get(svc.EvalRun, run_id).updated_at = ENDED
    db.commit()
    db.close()
    return run_id


def _finish_time(run_id):
    return get_run(run_id).updated_at.replace(tzinfo=UTC)


@pytest.mark.parametrize(("make", "result"), [
    (lambda: _failed_run("run_t-1"), _failed_result),
    (lambda: _partial_run("run_t-2", None), lambda: _result(1)),
    (lambda: _partial_run("run_t-3", _stored_before()), lambda: _result(1)),
], ids=["failed", "no summary", "refiled"])
def test_filling_in_reasons_does_not_move_the_finish_time(monkeypatch, make, result):
    run_id = _ended_long_ago(make())

    assert _read_results(
        monkeypatch, run_id, result(), [_unparsed("s2")])["kind"] == "telemetry_unparsed"
    assert _finish_time(run_id) == ENDED


def test_a_recheck_that_only_fills_in_reasons_keeps_the_finish_time(monkeypatch):
    run_id = _ended_long_ago(_partial_run("run_t-4", None))

    run = _recheck(monkeypatch, run_id, _result(1), lambda *_a, **_k: [_unparsed("s2")])

    assert run.session_failures["kind"] == "telemetry_unparsed"
    assert _finish_time(run_id) == ENDED


def test_a_recheck_that_changes_the_status_moves_the_finish_time(monkeypatch):
    run_id = _ended_long_ago(_failed_run("run_t-5"))

    run = _recheck(monkeypatch, run_id, _result(1), lambda *_a, **_k: [_unparsed("s2")])

    assert run.status == "completed" and _finish_time(run_id) > ENDED


def _reasons_cannot_be_written(monkeypatch):
    real = svc.SessionLocal

    def session():
        db = real()
        commit = db.commit

        def guarded():
            if any("session_failures" in inspect(row).committed_state for row in db.dirty):
                raise OperationalError("UPDATE eval_runs", {}, Exception("database is locked"))
            commit()

        db.commit = guarded
        return db

    monkeypatch.setattr(svc, "SessionLocal", session)


def test_a_failed_write_of_the_reasons_keeps_the_runs_own_error(monkeypatch):
    run_id = _evaluator_run(status="evaluating", batch_eval_id="run_w-1")
    _stream(monkeypatch, [_unparsed(sid) for sid in SIDS])
    _reasons_cannot_be_written(monkeypatch)

    with pytest.raises(RuntimeError, match="batch evaluation ended FAILED — All 4 sessions"):
        svc._finish_from_result(run_id, "evaluators", _failed_result(), workspace=MagicMock())


def test_a_failed_write_of_the_reasons_still_returns_the_results(monkeypatch, caplog):
    run_id = _failed_run("run_w-2")
    monkeypatch.setattr(svc, "data_client", lambda _ws=None: _data(_failed_result()))
    _stream(monkeypatch, [_unparsed(sid) for sid in SIDS])
    _reasons_cannot_be_written(monkeypatch)

    out = svc.run_results(get_run(run_id), workspace=MagicMock())

    assert out["available"] is True and out["count"] == 4
    assert get_run(run_id).session_failures is None
    assert f"failure reasons of run {run_id} not recorded" in caplog.text
