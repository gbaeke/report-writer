"""Report definitions: what kind of report to write. Starting a run from one lives in runs.py.

Everyone signed in can see and start every definition; only admins create, change or delete them."""

from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ..auth import User, UserDep
from ..db import SessionDep
from ..models import ReportDefinition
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


class DefinitionOut(DefinitionIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime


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
