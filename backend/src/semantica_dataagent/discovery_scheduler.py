"""Fork-safe Cron scheduler for cold-start discovery."""

from __future__ import annotations

import logging
import os
import threading
from datetime import UTC, datetime

from . import discovery_runner, project_context, scheduler
from .api_time import as_utc
from .db import Project, ProjectDiscoveryConfig, sessions

LOGGER = logging.getLogger(__name__)
DEFAULT_POLL_INTERVAL_SECONDS = 15.0


class DiscoveryScheduler:
    def __init__(
        self,
        poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
        clock=lambda: datetime.now(UTC),
    ):
        self._poll_interval = max(0.05, float(poll_interval))
        self._clock = clock
        self.fork_child()

    def fork_child(self) -> None:
        """Replace inherited synchronization and thread state after a fork."""
        self._condition = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self._wake_requested = False

    def start(self) -> None:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stopping = False
            self._thread = threading.Thread(
                target=self._run, name="dataagent-discovery-scheduler", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        with self._condition:
            self._stopping = True
            self._condition.notify_all()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def wake(self) -> None:
        with self._condition:
            self._wake_requested = True
            self._condition.notify_all()

    def tick_once(
        self, *, now: datetime | None = None, dispatch: bool = True
    ) -> list[str]:
        now_utc = as_utc(now if now is not None else self._clock())
        slot = now_utc.replace(second=0, microsecond=0)
        with sessions()() as db:
            candidates = (
                db.query(ProjectDiscoveryConfig)
                .join(Project, Project.id == ProjectDiscoveryConfig.project_id)
                .filter(
                    ProjectDiscoveryConfig.enabled.is_(True),
                    Project.status == project_context.ACTIVE_STATUS,
                )
                .all()
            )

        claimed: list[str] = []
        for config in candidates:
            project_id = config.project_id
            try:
                if scheduler.is_instance_due(config, now_utc, skip_missed=True):
                    run = discovery_runner.create_discovery_run(
                        project_id,
                        trigger_type="scheduled",
                        owner_id=None,
                        enable_fk_probing=False,
                        claim_scheduled_at=slot,
                    )
                else:
                    if not discovery_runner.coverage_sweep_interval():
                        continue
                    coverage_config = project_context.discovery_config(project_id)
                    if not (
                        coverage_config["doc_source_enabled"]
                        and coverage_config["doc_source_categories"]
                    ):
                        continue
                    try:
                        run = discovery_runner.create_discovery_run(
                            project_id,
                            trigger_type="scheduled",
                            owner_id=None,
                            claim_coverage_at=now_utc,
                        )
                    except discovery_runner.DiscoveryConflictError:
                        continue
            except (
                discovery_runner.DiscoveryConflictError,
                discovery_runner.DiscoveryFrozenError,
            ) as exc:
                LOGGER.warning(
                    "Skipping scheduled discovery for %s: %s", project_id, exc
                )
                continue
            except ValueError:
                LOGGER.warning(
                    "Invalid discovery configuration for project %s", project_id
                )
                continue
            except Exception:
                LOGGER.exception(
                    "Scheduled discovery creation failed for %s", project_id
                )
                continue
            claimed.append(run["id"])
            if dispatch and run["status"] == "running":
                discovery_runner.discovery_dispatcher.dispatch_run(run["id"], None)
        return claimed

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._stopping:
                    return
                self._wake_requested = False
            try:
                self.tick_once()
            except Exception:
                LOGGER.exception("Discovery scheduler tick failed")
            with self._condition:
                self._condition.wait_for(
                    lambda: self._stopping or self._wake_requested,
                    timeout=self._poll_interval,
                )


discovery_scheduler = DiscoveryScheduler()
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=discovery_scheduler.fork_child)
