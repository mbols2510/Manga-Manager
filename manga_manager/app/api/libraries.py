"""CRUD for library mappings (Suwayomi category rule -> Kavita library -> folder)."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..models import Library
from ..security import require_admin, require_viewer
from ..validation import check_library_path

router = APIRouter(prefix="/api/libraries", tags=["libraries"])

LibraryType = Literal["manga", "novel", "fanfic"]


class LibraryIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    category_rule: str = Field(min_length=1, max_length=200)
    kavita_library_id: int | None = None
    path: str
    type: LibraryType = "manga"
    notify_topic: str | None = None
    intake_path: str | None = None
    enabled: bool = True

    @field_validator("name", "category_rule")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v


class LibraryPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    category_rule: str | None = Field(default=None, min_length=1, max_length=200)
    kavita_library_id: int | None = None
    path: str | None = None
    type: LibraryType | None = None
    notify_topic: str | None = None
    intake_path: str | None = None
    enabled: bool | None = None


class LibraryOut(LibraryIn):
    model_config = ConfigDict(from_attributes=True)
    id: int


def _validate_path(path: str) -> None:
    problems = check_library_path(path)
    if problems:
        raise HTTPException(422, detail=problems)


def _conflict(rule: str) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, f"a library is already mapped to category rule {rule!r}")


@router.get("", response_model=list[LibraryOut])
async def list_libraries(request: Request, _=Depends(require_viewer)):
    async with request.app.state.sessionmaker() as s:
        return (await s.execute(select(Library).order_by(Library.id))).scalars().all()


@router.post("", response_model=LibraryOut, status_code=201)
async def create_library(body: LibraryIn, request: Request, _=Depends(require_admin)):
    _validate_path(body.path)
    try:
        async with request.app.state.sessionmaker() as s, s.begin():
            lib = Library(**body.model_dump())
            s.add(lib)
            await s.flush()
    except IntegrityError:
        raise _conflict(body.category_rule) from None
    return lib


@router.get("/{library_id}", response_model=LibraryOut)
async def get_library(library_id: int, request: Request, _=Depends(require_viewer)):
    async with request.app.state.sessionmaker() as s:
        lib = await s.get(Library, library_id)
    if lib is None:
        raise HTTPException(404, "library not found")
    return lib


@router.patch("/{library_id}", response_model=LibraryOut)
async def update_library(library_id: int, body: LibraryPatch, request: Request, _=Depends(require_admin)):
    changes = body.model_dump(exclude_unset=True)
    if "path" in changes:
        _validate_path(changes["path"])
    for key in ("name", "category_rule", "path", "type", "enabled"):
        if key in changes and changes[key] is None:
            raise HTTPException(422, f"{key} must not be null")
    try:
        async with request.app.state.sessionmaker() as s, s.begin():
            lib = await s.get(Library, library_id)
            if lib is None:
                raise HTTPException(404, "library not found")
            for k, v in changes.items():
                setattr(lib, k, v)
            await s.flush()
    except IntegrityError:
        raise _conflict(changes.get("category_rule", "")) from None
    return lib


@router.delete("/{library_id}", status_code=204)
async def delete_library(library_id: int, request: Request, _=Depends(require_admin)):
    async with request.app.state.sessionmaker() as s, s.begin():
        lib = await s.get(Library, library_id)
        if lib is None:
            raise HTTPException(404, "library not found")
        await s.delete(lib)
