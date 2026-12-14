from fastapi import APIRouter, Request
from sqlalchemy import text

router = APIRouter()


@router.get("/health")
async def health(request: Request):
    async with request.app.state.sessionmaker() as s:
        await s.execute(text("SELECT 1"))
    return {"status": "ok", "version": request.app.version}
