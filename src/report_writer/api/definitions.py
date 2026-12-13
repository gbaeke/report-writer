"""Report definitions: what kind of report to write. Starting a run from one lives in runs.py.

Everyone signed in can see and start every definition; only admins create, change or delete them."""

from datetime import datetime

from fastapi import APIRouter, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ..auth import User, UserDep
from ..db import SessionDep
from ..documents import MAX_BYTES, DocumentError, to_markdown
from ..models import ReportDefinition, SourceFile
from .errors import ApiError, get_or_404

router = APIRouter(prefix="/definitions", tags=["definitions"])


class DefinitionIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    report_type: str = Field(min_length=1, max_length=100)
    topic: str = Field(min_length=1, max_length=2000)
    audience: str = Field(default="", max_length=200)
    tone: str = Field(default="", max_length=100)
    length_words: int = Field(default=1200, ge=200, le=5000)
    sections: list[str] = Field(default_factory=list, max_length=12)  # empty: the agent decides the outline
    guidance: str = Field(default="", max_length=4000)
    allow_questions: bool = True
    allow_tables: bool = True  # the agent may use Markdown tables, where it judges them useful
    allow_charts: bool = True  # the agent may add charts (save_chart), where it judges them useful


class SourceFileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    content_type: str
    size: int
    created_at: datetime


class DefinitionOut(DefinitionIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime
    files: list[SourceFileOut]  # source documents: a run copies them (as Markdown) into its /sources/ folder


def _admin_only(user: User) -> None:
    if not user.is_admin:
        raise ApiError("forbidden", "Only admins can change report definitions.", 403)


def _clean(data: DefinitionIn) -> dict:
    values = data.model_dump()
    values["sections"] = [s.strip() for s in data.sections if s.strip()]
    return values


@router.get("")
def list_definitions(session: SessionDep) -> list[DefinitionOut]:
    rows = session.scalars(select(ReportDefinition).order_by(ReportDefinition.name))
    return [DefinitionOut.model_validate(d) for d in rows]


@router.post("", status_code=201)
def create_definition(data: DefinitionIn, session: SessionDep, user: UserDep) -> DefinitionOut:
    _admin_only(user)
    definition = ReportDefinition(**_clean(data), owner=user.id)
    session.add(definition)
    session.commit()
    return DefinitionOut.model_validate(definition)


@router.get("/{definition_id}")
def get_definition(definition_id: int, session: SessionDep) -> DefinitionOut:
    return DefinitionOut.model_validate(get_or_404(session, ReportDefinition, definition_id))


@router.put("/{definition_id}")
def update_definition(definition_id: int, data: DefinitionIn, session: SessionDep, user: UserDep) -> DefinitionOut:
    _admin_only(user)
    definition = get_or_404(session, ReportDefinition, definition_id)
    for key, value in _clean(data).items():
        setattr(definition, key, value)
    session.commit()
    return DefinitionOut.model_validate(definition)


@router.delete("/{definition_id}", status_code=204)
def delete_definition(definition_id: int, session: SessionDep, user: UserDep) -> None:
    """Runs keep their own copy of the definition, so they survive this."""
    _admin_only(user)
    session.delete(get_or_404(session, ReportDefinition, definition_id))
    session.commit()


@router.post("/{definition_id}/files", status_code=201)
def upload_file(definition_id: int, file: UploadFile, session: SessionDep, user: UserDep) -> SourceFileOut:
    """Attach a source document. It is converted to Markdown now, once, so a file that can't be read is refused here
    instead of failing a run later."""
    _admin_only(user)
    definition = get_or_404(session, ReportDefinition, definition_id)
    name = (file.filename or "document").strip()
    if any(f.name == name for f in definition.files):
        raise ApiError("duplicate", f"{name} is already attached. Remove it first to replace it.", 409)
    data = file.file.read(MAX_BYTES + 1)  # a sync route runs in the threadpool: conversion doesn't block
    try:
        markdown = to_markdown(name, data)
    except DocumentError as e:
        raise ApiError("unreadable_file", str(e), 422) from e
    source = SourceFile(name=name, content_type=file.content_type or "", size=len(data), data=data, markdown=markdown)
    definition.files.append(source)
    session.commit()
    return SourceFileOut.model_validate(source)


@router.delete("/{definition_id}/files/{file_id}", status_code=204)
def delete_file(definition_id: int, file_id: int, session: SessionDep, user: UserDep) -> None:
    """Runs keep their own copy, so they survive this."""
    _admin_only(user)
    source = session.get(SourceFile, file_id)
    if source is None or source.definition_id != definition_id:
        raise ApiError("not_found", f"File {file_id} not found", 404)
    session.delete(source)
    session.commit()
