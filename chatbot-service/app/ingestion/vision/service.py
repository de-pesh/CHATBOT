"""Vision LLM client used by the image extractor and (optionally) the PDF extractor.

Wraps a LangChain BaseChatModel configured via VISION_LLM_TYPE. The model is
None when VISION_LLM_TYPE='none' (the default): every other file format parses
without it, so a missing vision backend must not block the service from starting.
Callers that actually need it get a clear error at the point of use.
"""
import logging
from typing import Any

from app.ingestion.vision.prompts import (
    IMAGE_INDEXING_PROMPT,
    PAGE_TRANSCRIPTION_PROMPT,
    image_message,
    response_text,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage

logger = logging.getLogger(__name__)


class VisionService:
    """Reads text and meaning out of images using a vision-capable LLM.

    Two entry points:
    - extract_text_from_image: transcribes one rendered page of a scanned PDF.
    - read_image: OCRs and describes a whole uploaded image file.
    """

    def __init__(self, llm: BaseChatModel | None):
        self.llm = llm

    async def _ask(self, content: str | list[dict[str, Any]], label: str) -> str:
        if self.llm is None:
            raise RuntimeError(
                "No vision LLM backend is configured (VISION_LLM_TYPE='none'). "
                "Scanned PDFs and image uploads need one; every other file type does not."
            )
        try:
            return response_text(await self.llm.ainvoke([HumanMessage(content=content)]))
        except Exception as e:
            logger.error("Vision LLM call failed in %s: %s", label, e)
            raise

    async def extract_text_from_image(self, image_base64: str) -> str:
        """Transcribe one rendered page of a scanned PDF as Markdown."""
        return await self._ask(
            image_message(PAGE_TRANSCRIPTION_PROMPT, image_base64),
            "extract_text_from_image",
        )

    async def read_image(self, image_base64: str, mime: str = "image/png") -> str:
        """OCR and describe an uploaded image file as Markdown with two sections."""
        return await self._ask(
            image_message(IMAGE_INDEXING_PROMPT, image_base64, mime),
            "read_image",
        )
