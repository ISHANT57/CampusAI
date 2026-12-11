"""Drill data for CampusAgent (M-37). Runs INSIDE the agent container:

    docker compose ... exec -T agent python - < deploy/ops/seed_agent.py

Three finished runs with their step traces, written through the real
repository, so the drill restores rows shaped exactly like production's.
"""

import sys

sys.path.insert(0, "/app")

from app.core.database import SessionLocal  # noqa: E402
from app.models.run import RunStatus  # noqa: E402
from app.models.step import StepKind  # noqa: E402
from app.repositories.run_repository import UNSCOPED, RunRepository  # noqa: E402

db = SessionLocal()
repo = RunRepository(db, identity=UNSCOPED)
for i, goal in enumerate(["What is the tuition per semester?", "List the hostel rules.",
                          "Which companies hired interns?"], start=1):
    run = repo.create(goal, session_id="drill", mode="trial", identity=f"drill-{i}")
    repo.start(run)
    repo.add_step(run, StepKind.TOOL_CALL.value, tool_name="knowledge_search", input={"query": goal})
    repo.add_step(run, StepKind.OBSERVATION.value, tool_name="knowledge_search",
                  output={"ok": True, "data": f"[1] drill passage {i}"})
    repo.add_step(run, StepKind.FINAL.value, output={"answer": f"drill answer {i} [1]"})
    repo.finish(run, RunStatus.COMPLETED, answer=f"drill answer {i} [1]")
print(f"seeded {len(repo.recent(limit=50))} runs")
