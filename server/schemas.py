from datetime import datetime
from pydantic import BaseModel, Field, field_validator
from typing import Literal
from uuid import UUID

from llm import MODEL_PROFILES
from prompts import PERSONAS

class _WithContext(BaseModel):
    """Shared run-context fields. Empty = server default."""
    profile: str = Field(default="", max_length=32)
    persona: str = Field(default="", max_length=32)
    expected_last_run_id: str | None = None

    @field_validator("profile")
    @classmethod
    def _check_profile(cls, v: str) -> str:
        if v and v not in MODEL_PROFILES:
            raise ValueError(f"Unknown profile: {v!r}")
        return v

    @field_validator("persona")
    @classmethod
    def _check_persona(cls, v: str) -> str:
        if v and v not in PERSONAS:
            raise ValueError(f"Unknown persona: {v!r}")
        return v

class ChatRequest(_WithContext):
    thread_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1, max_length=10_000)


class ResumeRequest(_WithContext):
    action: Literal["approve", "reject"] = Field(..., description="Human decision")
    note: str | None = Field(default=None, max_length=1_000)


class FinishRequest(_WithContext):
    """No extra fields: the body only carries and validates the run context."""


class ThreadCreate(BaseModel):
    label: str | None = Field(default=None, max_length=120)


class ThreadRename(BaseModel):
    label: str = Field(..., min_length=1, max_length=120)


class ThreadOut(BaseModel):
    thread_id: UUID
    label: str | None
    created_at: datetime
    updated_at: datetime