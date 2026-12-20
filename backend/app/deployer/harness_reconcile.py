"""Settle a Harness deploy that failed only because its wait ran out.

``wait_harness_ready`` gives up with ``HarnessPublishTimeout`` while AWS still
reports CREATING/UPDATING. That is not an AWS failure — a publish that re-provisions
the backing runtime outlasted the old 300 s wait by about a minute (2026-12-20, lab 2
chapter 07: v3 accepted 07:51, READY 07:57) and the agent stayed ``failed`` although
AWS succeeded. ``reconcile_publish_timeout`` re-reads the harness and brings the
ledger to what AWS says, when an agent detail is loaded or refreshed:

* ``READY`` → the deploy stage is marked succeeded and the SAME job is re-queued, so
  the rest of the pipeline (registry record, the version stamp on the snapshot, the
  release bookkeeping) runs once through its own code, from the first unfinished
  stage — the path ``resume_pending_jobs`` already takes after a restart;
* ``*_FAILED`` → the agent stays failed, now with AWS's own reason;
* still in progress (or unreadable) → nothing changes and the next refresh asks again.

The job's ``failed → queued`` flip is one conditional UPDATE: of any number of
concurrent or repeated reconciles exactly one wins, every other is a no-op.
"""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.deployer import pipeline
from app.models.ledger import Agent, Deployment, Job
from app.services.agentcore import harness as hc
from app.services.agentcore.client import control_client
from app.services.workspace import context_for_workspace

logger = logging.getLogger("launchpad.deploy")


def _latest_deployment(db: Session, agent_id: str) -> Deployment | None:
    return (
        db.query(Deployment)
        .filter(Deployment.agent_id == agent_id)
        .order_by(Deployment.started_at.desc())
        .first()
    )


def _timed_out_deploy(db: Session, agent: Agent) -> tuple[Deployment, Job] | None:
    """The failed deployment + job of a harness agent whose deploy stage ran out of
    wait, or None when the agent is not in that state."""
    if agent.method != "harness" or agent.status != "failed" or not agent.resource_id:
        return None
    if not hc.is_publish_timeout(agent.error):
        return None
    deployment = _latest_deployment(db, agent.id)
    if deployment is None or deployment.status != "failed" or not deployment.job_id:
        return None
    stage = next((s for s in deployment.stages if s.get("name") == "deploy"), None)
    if stage is None or stage.get("status") != "failed":
        return None
    if not hc.is_publish_timeout(stage.get("detail")):
        return None
    job = db.get(Job, deployment.job_id)
    if job is None or job.type != "deploy_agent" or job.status != "failed":
        return None
    return deployment, job


def _patch_deploy_stage(deployment: Deployment, **changes: Any) -> None:
    deployment.stages = [
        {**s, **changes} if s.get("name") == "deploy" else dict(s) for s in deployment.stages
    ]


def reconcile_publish_timeout(db: Session, agent: Agent) -> bool:
    """Bring a harness agent that failed by publish timeout in line with AWS. True when
    the ledger changed. Never raises: a read that fails leaves the agent as it was."""
    found = _timed_out_deploy(db, agent)
    if found is None:
        return False
    deployment, job = found
    try:
        harness = hc.get_harness(
            control_client(context_for_workspace(agent.workspace_id)), agent.resource_id
        )
    except Exception as exc:  # noqa: BLE001 — a refresh must not fail on an AWS read
        logger.warning("agent %s: reconcile could not read harness %s: %s",
                       agent.id, agent.resource_id, exc)
        return False
    status = str(harness.get("status") or "")
    if status == "READY":
        return _adopt_ready(db, agent, deployment, job, harness)
    if status in hc.TERMINAL_FAILURES:
        return _record_failure(db, agent, deployment, job, harness)
    return False


def _adopt_ready(
    db: Session, agent: Agent, deployment: Deployment, job: Job, harness: dict[str, Any]
) -> bool:
    now = datetime.now(UTC)
    # the single winner: a second reconcile (or a late retry) finds the job no longer failed
    claimed = db.execute(
        update(Job)
        .where(Job.id == job.id, Job.status == "failed")
        .values(status="queued", error=None, updated_at=now)
    ).rowcount
    db.commit()
    if claimed != 1:
        return False
    db.refresh(agent)
    db.refresh(deployment)
    arn = harness.get("arn") or agent.arn
    version = harness.get("harnessVersion")
    detail = f"READY · {arn} (confirmed after the wait timed out)"
    _patch_deploy_stage(deployment, status="succeeded", detail=detail, ended_at=now.isoformat(
        timespec="milliseconds"))
    deployment.status = "running"
    deployment.ended_at = None
    agent.status = "deploying"
    agent.error = None
    agent.arn = arn
    if version is not None:
        agent.version = str(version)
    db.commit()
    pipeline._append_log(
        db, job.id, "deploy",
        f"harness {agent.resource_id} is READY (version {agent.version}) — the wait had "
        "timed out; resuming the deploy from the next stage",
    )
    logger.info("agent %s: harness %s READY after the publish wait timed out — resuming job %s",
                agent.id, agent.resource_id, job.id)
    pipeline.start_deploy_async(job.id)
    db.refresh(agent)
    return True


def _record_failure(
    db: Session, agent: Agent, deployment: Deployment, job: Job, harness: dict[str, Any]
) -> bool:
    reason = harness.get("failureReason", "no failureReason provided")
    error = f"RuntimeError: harness {agent.resource_id} entered {harness.get('status')}: {reason}"
    # no longer a timeout: later reads find nothing to reconcile
    agent.error = error
    job.error = error
    _patch_deploy_stage(deployment, detail=error)
    db.commit()
    pipeline._append_log(db, job.id, "deploy", error, level="error")
    return True
