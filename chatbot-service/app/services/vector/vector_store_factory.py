"""Chooses the vector database backend from VECTOR_STORE.

One switch so swapping databases is a config change, not a code change.
Adding a backend means implementing VectorStore and adding one branch.
"""
from app.config import Settings
from app.logic.config_checks import require_settings
from app.services.vector.vector_store import VectorStore


def create_vector_store(settings: Settings, collection_name: str = "") -> VectorStore:
    """Build the configured vector store. Use it as an async context manager."""
    store_type = settings.VECTOR_STORE

    if store_type == "mongo":
        from app.services.vector.mongo_service import MongoEmbeddingStore

        require_settings(settings, "VECTOR_STORE", "MONGO_CONNECTION_STRING", "MONGO_DATABASE_NAME")
        return MongoEmbeddingStore(
            settings,
            default_collection_name=collection_name or settings.MONGODB_COLLECTION_NAME,
        )

    raise ValueError(
        f"Unsupported VECTOR_STORE: {settings.VECTOR_STORE!r}. Expected: mongo."
    )
