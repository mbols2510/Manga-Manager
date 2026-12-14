from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select

from ..models import Run
from ..runner import ALREADY_RUNNING, UnknownJob
from ..security import require_admin, require_viewer

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@router.get("")
async def list_jobs(request: Request, _=Depends(require_viewer)):
    runner = request.app.state.runner
    return [{"name": j.name, "interval_seconds": j.interval, "running": runner.is_running(j.name)}
            for j in runner.jobs.values()]


@router.post("/{name}/run", status_code=202)
async def run_job(name: str, request: Request, _=Depends(require_admin)):
    runner = request.app.state.runner
    if name not in runner.jobs:
        raise HTTPException(404, f"unknown job {name!r}")
    try:
        result = await runner.run(name)
    except UnknownJob:
        raise HTTPException(404, f"unknown job {name!r}") from None
    if result == ALREADY_RUNNING:
        raise HTTPException(409, f"job {name!r} is already running")
    return {"run_id": result}


@router.get("/runs")
async def list_runs(request: Request, limit: int = 50, _=Depends(require_viewer)):
    async with request.app.state.sessionmaker() as s:
        rows = (await s.execute(select(Run).order_by(Run.id.desc()).limit(min(max(limit, 1), 500)))).scalars()
        return [{"id": r.id, "job": r.job, "status": r.status, "started_at": r.started_at,
                 "finished_at": r.finished_at, "message": r.message, "details": r.details} for r in rows]
