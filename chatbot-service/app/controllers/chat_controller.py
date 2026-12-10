"""Session/history bookkeeping shared by POST /chat and POST /chat/stream.

`ChatSessionController` holds the CRUD that both endpoints need: open a session
if there is not one, insert the prompt, then update that row with either the
answer or the error. The pipeline itself lives in app/chat/pipeline.py.
"""
import logging

from app.config import Settings
from app.logic.chat_records import (
    convo_history_params,
    history_error_params,
    history_success_params,
    inserted_id,
    new_history_params,
    new_session_params,
    owned_history_params,
    owned_session_params,
    page_of,
)
from app.models.auth import CurrentUser
from app.logic.user_context import recent_questions_of, recent_questions_params
from app.services.db.database_service import DatabaseService
from app.services.db.stored_procedures import StoredProcedures
from fastapi import HTTPException, status

logger = logging.getLogger(__name__)


class ChatSessionController:
    """Session/history bookkeeping shared by POST /chat and POST /chat/stream."""

    def __init__(self, db_service: DatabaseService):
        self.db_service = db_service

    async def get_owned_session(self, session_id: int, user_id: str) -> dict | None:
        """The session row if it exists, is active, and belongs to user_id - else None.

        Folding "doesn't exist" and "exists but isn't yours" into the same None
        (and therefore the same 404 at the call site) avoids confirming to a
        caller that a session id they don't own exists at all.
        """
        results = await self.db_service.call_procedure(
            StoredProcedures.FILTER_CHATBOT_SESSIONS, owned_session_params(session_id, user_id),
        )
        rows = results[0] if results else []
        return rows[0] if rows else None

    async def ensure_session(
        self, conversation_id: int | None, user_id: str, prompt: str,
        current_user: "CurrentUser | None" = None,
    ) -> int:
        """Returns the conversation to log against, creating one if needed.

        An explicit conversation_id must already belong to user_id - otherwise a
        caller could read or append to someone else's history just by passing a
        guessed or incremented id.

        `current_user` is forwarded to new_session_params so entity/tenant context
        is stored on the row when TENANT_CONTEXT_ENABLED is on.
        """
        if conversation_id:
            if await self.get_owned_session(conversation_id, user_id) is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Conversation {conversation_id} not found.",
                )
            return conversation_id

        params = new_session_params(
            prompt, user_id,
            entity_id=getattr(current_user, "entity_id", None),
            tenant_id=getattr(current_user, "tenant_id", None),
            user_id_guid=getattr(current_user, "user_id", None),
            user_type=getattr(current_user, "user_type", None),
            is_admin=getattr(current_user, "is_admin", False),
        ) if current_user is not None else new_session_params(prompt, user_id)
        result = await self.db_service.call_procedure(
            StoredProcedures.UPSERT_CHATBOT_SESSION, params
        )
        if not result or not result[0]:
            raise HTTPException(status_code=500, detail="Failed to create a new chat session.")
        return inserted_id(result)

    async def insert_prompt(self, conversation_id: int, prompt: str, user_id: str) -> int:
        """Logs the incoming question and returns the new history row id."""
        result = await self.db_service.call_procedure(
            StoredProcedures.UPSERT_CHATBOT_HISTORY, new_history_params(conversation_id, prompt, user_id),
        )
        return inserted_id(result)

    async def get_owned_history(self, history_id: int, user_id: str) -> dict | None:
        """The history row (one chat turn) if it exists and belongs to user_id - else None.

        Same "doesn't exist" / "isn't yours" fold as get_owned_session, and for the same
        reason: POST /chat/history/{id}/feedback must not let a caller rate, or discover
        anything about, a turn that is not theirs.
        """
        results = await self.db_service.call_procedure(
            StoredProcedures.FILTER_CHATBOT_HISTORY, owned_history_params(history_id, user_id),
        )
        rows = results[0] if results else []
        return rows[0] if rows else None

    async def record_success(
        self, history_id: int, conversation_id: int, response: str, user_id: str, rag_collections: str | None,
    ) -> None:
        await self.db_service.call_procedure(
            StoredProcedures.UPSERT_CHATBOT_HISTORY,
            history_success_params(history_id, conversation_id, response, user_id, rag_collections),
        )

    async def record_error(
        self, history_id: int | None, conversation_id: int | None, error_message: str, user_id: str,
        rag_collections: str | None,
    ) -> None:
        """Best-effort: a failure to log the failure must not mask the original one."""
        if not (history_id and conversation_id):
            return
        try:
            await self.db_service.call_procedure(
                StoredProcedures.UPSERT_CHATBOT_HISTORY,
                history_error_params(history_id, conversation_id, error_message, user_id, rag_collections),
            )
        except Exception as db_err:
            logger.critical(f"Failed to log error to database for history_id {history_id}: {db_err}")


async def load_history_as_messages(
    db_service: DatabaseService, conversation_id, user_id: str, max_messages: int,
) -> list[dict]:
    """The session's recent turns as LLM message dicts, oldest first.

    Called when the client sent an empty history for an existing conversation_id —
    the server reloads context from the DB so follow-up questions work even when
    the client does not carry history forward. Only completed turns (both prompt
    and response present) are included; a turn that errored has no response and
    would leave an orphaned user message at the tail of the history.
    """
    try:
        result = await db_service.call_procedure(
            StoredProcedures.FILTER_CHATBOT_HISTORY,
            convo_history_params(conversation_id, user_id, max_messages),
        )
        rows, _ = page_of(result)
    except Exception:
        logger.warning("Could not reload conversation history from DB; continuing without it.", exc_info=True)
        return []
    messages = []
    for row in reversed(rows):  # filter returns newest-first; LLM needs oldest-first
        if row.get("prompt") and row.get("response"):
            messages.append({"role": "user", "content": row["prompt"]})
            messages.append({"role": "assistant", "content": row["response"]})
    return messages


async def recent_questions(
    db_service: DatabaseService, settings: Settings, email: str,
) -> list[str]:
    """The caller's newest questions across all their conversations - part of what POST /chat[/stream]
    tells the model about who is asking (app.logic.user_context.user_context). [] when the feature is
    off (USER_CONTEXT_RECENT_QUESTIONS) or the read fails; a chat turn never fails because
    personalization could not be read."""
    count = settings.USER_CONTEXT_RECENT_QUESTIONS
    if count <= 0:
        return []
    try:
        result = await db_service.call_procedure(
            StoredProcedures.FILTER_CHATBOT_HISTORY, recent_questions_params(email, count),
        )
        return recent_questions_of(result, settings.USER_CONTEXT_QUESTION_CHARS)
    except Exception:
        logger.warning("Could not read the user's recent questions; leaving them out.", exc_info=True)
        return []
