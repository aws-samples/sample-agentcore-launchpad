"""What the console's derived records hold of a withheld preset's content.

``greenlight_steward.admin_only`` hides the preset agent and its sessions from members.
Feedback, issues, evaluation runs, online results and datasets are rows of their own that
can quote those sessions, so their routes ask ``Withheld`` as well. It is built from the
caller's viewer and is empty (falsy, no query) for every caller nothing is withheld from.
"""

from __future__ import annotations

from functools import cached_property
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.project_scope import project_context
from app.evaluation.models import EvalDataset, EvalRun
from app.evaluation.pipelines import scenario_id_for
from app.greenlight_steward.access import conversation_session_ids, withholds_name
from app.models.dlc import AdmissionCandidate, AnnotationTask, CalibrationRecord
from app.models.ledger import Agent
from app.services.agent_access import HiddenAgents
from app.services.visibility import Viewer


class Withheld:
    """The withheld preset's agent and sessions, and what was made from them. Every read
    is workspace-wide (``project_context(None)``): these are deny-lists."""

    def __init__(self, db: Session, viewer: Viewer, workspace_id: str | None):
        self._db = db
        self.workspace_id = workspace_id
        self._keys = viewer.withheld
        self.agent_ids: frozenset[str] = frozenset()
        self.agent_names: frozenset[str] = frozenset()
        if not self._keys:
            return
        self._only = Viewer(user_id=None, filters=False, withheld=self._keys)
        with project_context(None):
            rows = db.execute(select(Agent.id, Agent.name).where(
                Agent.workspace_id == workspace_id, Agent.system_key.in_(sorted(self._keys))
            )).all()
        self.agent_ids = frozenset(agent_id for agent_id, _ in rows)
        self.agent_names = frozenset(name for _, name in rows)

    @classmethod
    def presets(cls, db: Session, workspace_id: str | None) -> Withheld:
        """The presets ``admin_only`` can withhold, whether or not anyone is kept from
        them now: what a write records provenance for."""
        from app.system_agents.presets import GREENLIGHT_STEWARD_KEY

        return cls(db, Viewer(user_id=None, filters=False,
                              withheld=frozenset({GREENLIGHT_STEWARD_KEY})), workspace_id)

    def __bool__(self) -> bool:
        return bool(self._keys)

    def names(self, text: str | None) -> bool:
        """A log group, service or agent name that is the preset's."""
        return withholds_name(self._keys, text)

    def agent(self, agent_id: str | None) -> bool:
        return bool(agent_id) and agent_id in self.agent_ids

    @cached_property
    def session_ids(self) -> frozenset[str]:
        if not self._keys:
            return frozenset()
        with project_context(None):
            chats = HiddenAgents(self._db, self._only, self.workspace_id).session_ids
            return chats | conversation_session_ids(self._db, self.workspace_id)

    @cached_property
    def _scenario_ids(self) -> frozenset[str]:
        """The scenario ids an extraction gives these sessions (`pipelines`)."""
        return frozenset(scenario_id_for(sid, source)
                         for sid in self.session_ids for source in ("trace", "logs"))

    def provenance(self, meta: dict[str, Any]) -> bool:
        """Whether an item's ``metadata`` says it came from the preset."""
        source, dlc = meta.get("source"), meta.get("dlc")
        sessions = [meta.get("session_id"),
                    source.get("session_id") if isinstance(source, dict) else None,
                    dlc.get("source_session") if isinstance(dlc, dict) else None]
        if any(isinstance(s, str) and s in self.session_ids for s in sessions):
            return True
        agent, group = meta.get("agent"), meta.get("log_group")
        if isinstance(agent, str) and (agent in self.agent_names or self.names(agent)):
            return True
        return isinstance(group, str) and self.names(group)

    def _item(self, item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        meta = item.get("metadata")
        if isinstance(meta, dict) and self.provenance(meta):
            return True
        return str(item.get("scenario_id") or "") in self._scenario_ids

    def dataset(self, dataset: EvalDataset | None) -> bool:
        """A dataset holding an item from the preset — a golden set also when one of
        its splits does."""
        if not self._keys or dataset is None:
            return False
        items = list(dataset.items or [])
        if dataset.split_of is None:
            with project_context(None):
                for split in self._db.scalars(select(EvalDataset).where(
                        EvalDataset.split_of == dataset.id)):
                    items += split.items or []
        return any(self._item(item) for item in items)

    @cached_property
    def _datasets(self) -> tuple[frozenset[str], frozenset[str]]:
        """(local ids, cloud ids) of the workspace's withheld datasets."""
        with project_context(None):
            rows = self._db.scalars(select(EvalDataset).where(
                EvalDataset.workspace_id == self.workspace_id)).all()
            held = [row for row in rows if self.dataset(row)]
        return (frozenset(row.id for row in held),
                frozenset(cid for row in held
                          if (cid := (row.cloud or {}).get("dataset_id"))))

    @property
    def cloud_dataset_ids(self) -> frozenset[str]:
        return self._datasets[1] if self._keys else frozenset()

    def run(self, run: EvalRun | None) -> bool:
        """A run of the preset, over its telemetry or sessions, or replaying a dataset
        made from them."""
        if not self._keys or run is None:
            return False
        if self.agent(run.agent_id):
            return True
        source = run.log_source or {}
        if self.names(source.get("service_name")) or any(
                self.names(g) for g in source.get("log_group_names") or []):
            return True
        if not self.session_ids.isdisjoint(s for s in run.session_ids or []
                                           if isinstance(s, str)):
            return True
        if run.dataset_id and (run.dataset_id in self._datasets[0]
                               or run.dataset_id in self._datasets[1]):
            return True
        # the dataset may be gone: the replay still says which scenarios it ran
        return any(isinstance(v, dict) and v.get("scenario_id") in self._scenario_ids
                   for v in (run.scenario_map or {}).values())

    def run_ids(self) -> set[str]:
        """Every withheld run of the workspace, to leave out of a query before its
        count and limit."""
        if not self._keys:
            return set()
        with project_context(None):
            rows = self._db.scalars(select(EvalRun).where(
                EvalRun.workspace_id == self.workspace_id))
            return {row.id for row in rows if self.run(row)}

    def task(self, task: AnnotationTask | None) -> bool:
        """A labelling task whose samples are the preset's."""
        if not self._keys or task is None:
            return False
        if self.agent(task.agent_id):
            return True
        if task.run_id and self.run(self._db.get(EvalRun, task.run_id)):
            return True
        if task.dataset_id and task.dataset_id in self._datasets[0]:
            return True
        return any(isinstance(i, dict) and i.get("session_id") in self.session_ids
                   for i in task.items or [])

    def calibration(self, record: CalibrationRecord) -> bool:
        """A calibration verdict that quotes the preset's samples: judged by its agent
        and by its labelling task (a task of a log-source run has no agent)."""
        if not self._keys:
            return False
        if self.agent(record.agent_id):
            return True
        with project_context(None):
            return bool(record.task_id) and self.task(
                self._db.get(AnnotationTask, record.task_id))

    def candidate(self, candidate: AdmissionCandidate | None) -> bool:
        """A golden-set candidate taken from the preset's feedback or issues."""
        if not self._keys or candidate is None:
            return False
        return self.agent(candidate.agent_id) or (
            bool(candidate.session_id) and candidate.session_id in self.session_ids)
