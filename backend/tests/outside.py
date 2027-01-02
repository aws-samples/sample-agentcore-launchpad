"""For tests about something else than `services/external_entry`: an agent that can run
commands, already allowed by an administrator to answer outside callers."""

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent
from app.services import external_entry


def allow_outside(agent_id: str) -> None:
    db = SessionLocal()
    try:
        with project_context(None):
            agent = db.get(Agent, agent_id)
            external_entry.allow(db, agent, seen=external_entry.assess(db, agent).digest(),
                                 actor="test-admin", actor_user_id=None)
            db.commit()
    finally:
        db.close()
