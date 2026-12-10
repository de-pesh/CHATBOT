"""Prompt Management API — reads/writes the pipeline's configurable system-instruction overrides.

GET  /prompts          - list all prompts (base template or active override)
GET  /prompts/{key}    - get one prompt's current text
PUT  /prompts/{key}    - admin: set a custom system-instruction override (takes effect on the next chat turn)
POST /prompts/{key}/reset - admin: remove the override, revert to the built-in template
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.dependencies import get_db_service, require_admin
from app.logic.prompt_registry import (
    all_prompts,
    clear_override,
    get_prompt,
    set_override,
)
from app.services.db.database_service import DatabaseService

router = APIRouter()

DbDep = Annotated[DatabaseService, Depends(get_db_service)]


class PromptItem(BaseModel):
    key: str
    name: str
    description: str
    template: str
    version: int
    has_override: bool = False


class PromptUpdate(BaseModel):
    template: str = Field(..., min_length=5, description="Custom system-instruction text that will be prepended to this prompt step.")
    description: str | None = Field(None, description="Ignored — descriptions are fixed per step.")


class PromptListResponse(BaseModel):
    total_records: int
    prompts: list[PromptItem]


@router.get(
    "",
    response_model=PromptListResponse,
    summary="List System Prompts",
    description="Lists all pipeline prompt steps with their current template.",
)
async def list_prompts() -> PromptListResponse:
    prompts = [PromptItem(**p) for p in all_prompts()]
    return PromptListResponse(total_records=len(prompts), prompts=prompts)


@router.get(
    "/{prompt_key}",
    response_model=PromptItem,
    summary="Get Prompt",
    description="Returns the current template for one prompt step.",
)
async def get_prompt_detail(prompt_key: str) -> PromptItem:
    item = get_prompt(prompt_key)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Prompt '{prompt_key}' not found.")
    return PromptItem(**item)


@router.put(
    "/{prompt_key}",
    response_model=PromptItem,
    dependencies=[Depends(require_admin)],
    summary="Override System Prompt",
    description="Admin only. Sets a custom system instruction for this prompt step. Takes effect on the next chat turn.",
)
async def update_prompt(prompt_key: str, update: PromptUpdate, db_service: DbDep) -> PromptItem:
    if get_prompt(prompt_key) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Prompt '{prompt_key}' not found.")
    version = await set_override(db_service, prompt_key, update.template)
    item = get_prompt(prompt_key)
    item["version"] = version
    return PromptItem(**item)


@router.post(
    "/{prompt_key}/reset",
    response_model=PromptItem,
    dependencies=[Depends(require_admin)],
    summary="Reset Prompt Override",
    description="Admin only. Removes any custom override, reverting to the built-in template.",
)
async def reset_prompt(prompt_key: str, db_service: DbDep) -> PromptItem:
    if get_prompt(prompt_key) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Prompt '{prompt_key}' not found.")
    await clear_override(db_service, prompt_key)
    return PromptItem(**get_prompt(prompt_key))
