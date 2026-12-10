"""Unified application configuration.

Every setting for the merged chatbot service lives here. Settings are loaded
from environment variables and the repo-root .env file.  Pydantic validates
them at startup so a misconfiguration is a hard error, not a runtime surprise.

Each section is labelled.  Read the section header to understand what it
controls; read the Field description to understand a single knob.

Backend selection follows a simple rule: a *_TYPE setting picks the
implementation; its credentials sit beside it.

    STORAGE_TYPE   azure | local          -> services/storage/
    VECTOR_STORE   mongo                  -> services/vector/
    EMBEDDING_TYPE litellm | azure | remote -> services/embedding/
    QUEUE_TYPE     redis | celery         -> services/queue/
    VISION_LLM_TYPE litellm | azure | foundry | ollama | openai | none
                                          -> ingestion/vision/
"""
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class Settings(BaseSettings):

    # =========================================================================
    # Application
    # =========================================================================

    TENANT_CONTEXT_ENABLED: bool = Field(
        False,
        description="When true, tenant context (entity_id, tenant_id, user_id, user_type) "
                    "is read from the caller and stored on every chatbot_session row. "
                    "With DISABLE_AUTH=False the values come from JWT claims. "
                    "With DISABLE_AUTH=True they are read from request headers set by the host.",
    )
    INTERNAL_API_SECRET: SecretStr | None = Field(
        None,
        description="When set, every request in DISABLE_AUTH=True + TENANT_CONTEXT_ENABLED=True mode "
                    "must carry X-Internal-Token matching this secret. Store in a Kubernetes Secret.",
    )
    DISABLE_AUTH: bool = Field(
        False,
        description="Bypass JWT validation; every caller becomes dev@local.dev. "
                    "Safe only when a host app is the access-control boundary.",
    )
    CORS_LOCAL_ORIGINS: str = Field(
        "http://localhost:3000,http://localhost:3006,http://127.0.0.1:3006,http://localhost:5173",
        description="Comma-separated browser origins always allowed (local dev UIs). No trailing slash.",
    )
    CORS_ALLOWED_ORIGINS: str | None = Field(
        None,
        description="Comma-separated extra CORS origins added to CORS_LOCAL_ORIGINS.",
    )
    GZIP_MIN_SIZE_BYTES: int = Field(
        102400,
        description="Responses smaller than this are sent uncompressed.",
    )

    # =========================================================================
    # Server
    # =========================================================================

    PORT: int = Field(8000, description="Port the HTTP server binds.")
    HOST: str = Field("0.0.0.0", description="Address the server binds.")

    # =========================================================================
    # Logging
    # =========================================================================

    LOG_LEVEL: str = Field(
        "INFO",
        description="Log level for this service's own code. DEBUG|INFO|WARNING|ERROR|CRITICAL.",
    )
    LOG_LEVEL_LIBRARIES: str = Field(
        "WARNING",
        description="Log level for all third-party libraries (azure, pymongo, etc.). "
                    "Lower only to diagnose a library; at INFO the Azure SDK logs every HTTP call.",
    )

    # =========================================================================
    # Auth / JWT
    # =========================================================================

    SECRET_KEY: SecretStr = Field(..., description="Secret key for JWT encoding and decoding.")
    ALGORITHM: str = Field("HS256", description="Algorithm used for JWT signing.")
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(30, description="JWT expiry, minutes.")

    # =========================================================================
    # File Storage
    # =========================================================================

    # 'local' is the OpenShift target: a mounted PVC shared between the ingestion
    # and chat paths. 'azure' is the typical cloud development target.
    STORAGE_TYPE: Literal["azure", "local"] = Field(
        "azure", description="File storage backend. azure | local."
    )

    # local / PVC
    LOCAL_STORAGE_PATH: str | None = Field(
        None, description="Root directory for the local file store; a mounted PVC on OpenShift."
    )
    LOCAL_STORAGE_DIR_MODE: str = Field(
        "770",
        description="Octal permission bits for directories the local store creates (e.g. '770'). "
                    "Group-writable by default so two pods with different arbitrary UIDs sharing "
                    "group 0 can both write to the PVC.",
    )
    LOCAL_STORAGE_PUBLIC_URL: str | None = Field(
        None,
        description="Optional base URL serving LOCAL_STORAGE_PATH over HTTP. "
                    "Without it citation links cannot be generated for local storage.",
    )

    # Azure Blob Storage
    AZURE_STORAGE_ACCOUNT_URL: SecretStr | None = Field(
        None, description="Azure Blob Storage account URL (https://<account>.blob.core.windows.net)"
    )
    AZURE_STORAGE_ACCOUNT_NAME: SecretStr | None = Field(
        None, description="Azure Blob Storage account name."
    )
    AZURE_STORAGE_ACCOUNT_KEY: SecretStr | None = Field(
        None, description="Azure Blob Storage account key."
    )
    AZURE_STORAGE_CONTAINER_NAME: SecretStr | None = Field(
        None, description="Azure Blob Storage container name."
    )
    AZURE_STORAGE_SAS_EXPIRY_MINUTES: int = Field(
        30, description="Expiry time for generated Azure SAS tokens, in minutes."
    )

    # =========================================================================
    # File Upload
    # =========================================================================

    ALLOWED_UPLOAD_EXTENSIONS: str = Field(
        ".pdf,.docx,.doc,.txt,.xlsx,.png,.jpeg,.jpg,.webp,.pptx,.ppt,.html,.htm,.eml,.msg",
        description="Comma-separated extensions POST /files accepts.",
    )
    MAX_UPLOAD_SIZE_MB: int = Field(
        50, description="Largest single file POST /files accepts, in MB."
    )

    # =========================================================================
    # Database (MSSQL)
    # =========================================================================

    DB_TYPE: Literal["mssql"] = Field("mssql", description="Relational database backend.")
    DB_CONNECTION_STRING: SecretStr | None = Field(
        None,
        description="ADO-style MSSQL connection string: "
                    "Server=host,port;UserID=...;Password=...;Database=...",
    )
    AUTO_APPLY_SCHEMA: bool = Field(
        True,
        description="At startup, create the database if missing and apply pending scripts/mssql/*.sql. "
                    "Turn off when a DBA owns the schema.",
    )
    DB_TLS_CA_FILE: str | None = Field(
        None,
        description="Path to a CA bundle (PEM) inside the container for MSSQL TLS verification.",
    )
    DB_LOGIN_TIMEOUT_SECONDS: int = Field(
        10, description="How long an MSSQL connection attempt may take before giving up."
    )
    MSSQL_POOL_SIZE: int = Field(
        5, ge=1, description="MSSQL connections opened at startup and shared by every request."
    )
    SCHEMA_LOCK_TIMEOUT_SECONDS: int = Field(
        120,
        description="How long a starting instance waits for another instance to finish applying "
                    "the schema before giving up.",
    )

    # =========================================================================
    # Message Queue
    # =========================================================================

    QUEUE_TYPE: Literal["redis", "celery"] = Field(
        "redis",
        description="Queue backend. "
                    "'redis' (recommended): a separate kb-worker pod (python -m app.worker.run) consumes the queue. "
                    "'celery': the API sends tasks as Celery tasks; requires a Celery worker app (not yet implemented).",
    )
    REDIS_URL: SecretStr = Field(..., description="Redis connection URL.")
    REDIS_PASSWORD: SecretStr | None = Field(None, description="Redis password (optional).")
    CHATBOT_QUEUE_NAME: str = Field(..., description="Name of the main ingestion queue.")
    CHATBOT_QUEUE_DLQ_NAME: str | None = Field(
        "chatbot_queue_dlq", description="Dead-letter queue name."
    )
    CHATBOT_QUEUE_MAX_RETRIES: int = Field(
        3, description="Retries before a task is dead-lettered."
    )
    REDIS_SOCKET_TIMEOUT_MARGIN_SECONDS: float = Field(
        10,
        description="Extra seconds added to WORKER_BRPOP_TIMEOUT before a Redis socket is "
                    "considered dead.",
    )
    REDIS_HEALTH_CHECK_INTERVAL_SECONDS: int = Field(
        30, gt=0, description="How often an idle Redis connection is PINGed to detect failures."
    )

    # Worker tuning
    KB_WORKER_ENABLED: bool = Field(
        True,
        description="Run the queue consumer in-process. Ignored with QUEUE_TYPE=celery.",
    )
    WORKER_BRPOP_TIMEOUT: int = Field(5, description="Blocking pop timeout, seconds.")
    WORKER_ERROR_RETRY_DELAY: int = Field(5, description="Delay after a worker error, seconds.")
    WORKER_LEASE_SECONDS: int = Field(
        900,
        gt=0,
        description="How long a worker may hold a task before the queue treats it as lost. "
                    "Must comfortably exceed the longest legitimate parse + index of one file.",
    )
    WORKER_REAP_INTERVAL_SECONDS: int = Field(
        60, gt=0, description="How often each worker looks for expired task leases."
    )
    WORKER_ERROR_MESSAGE_MAX_CHARS: int = Field(
        1000,
        description="Max characters of a failure message stored on the file record.",
    )

    # Celery-specific
    CELERY_CONCURRENCY: int = Field(
        4, ge=1, description="QUEUE_TYPE=celery: files processed at once per worker pod."
    )
    CELERY_VISIBILITY_MARGIN_SECONDS: int = Field(
        300, ge=0, description="QUEUE_TYPE=celery: extra seconds added to WORKER_LEASE_SECONDS for visibility timeout."
    )
    CELERY_QUEUE_NAME: str | None = Field(
        None,
        description="QUEUE_TYPE=celery: queue name. Unset = CHATBOT_QUEUE_NAME + '_celery'.",
    )
    CELERY_CATALOG_REFRESH_DELAY_SECONDS: float = Field(
        30.0,
        description="QUEUE_TYPE=celery: debounce delay before refreshing the KB catalog after ingest.",
    )

    # =========================================================================
    # Ingest Recovery
    # =========================================================================

    INGEST_RECOVERY_STUCK_SECONDS: int = Field(
        1800, gt=0,
        description="A file stuck in 'pending' or 'processing' longer than this is requeued. "
                    "Should be well above WORKER_LEASE_SECONDS.",
    )
    INGEST_RECOVERY_INTERVAL_SECONDS: int = Field(
        300, gt=0,
        description="How often the ingest-recovery background task runs. 0 disables it.",
    )
    CHATBOT_SERVICE_URL: str | None = Field(
        None,
        description="Internal URL of the chatbot-service HTTP API, used by the kb-worker "
                    "to call back for in-cluster operations (e.g. terminology extraction). "
                    "Example: http://chatbot-service:8000. Leave unset to skip those calls.",
    )

    # =========================================================================
    # Vector Store (MongoDB)
    # =========================================================================

    VECTOR_STORE: Literal["mongo"] = Field("mongo", description="Vector database backend.")
    MONGO_CONNECTION_STRING: SecretStr | None = Field(
        None, description="MongoDB connection string."
    )
    MONGO_DATABASE_NAME: str | None = Field(None, description="MongoDB database name.")
    MONGO_SERVER_SELECTION_TIMEOUT_MS: int = Field(
        5000, description="How long the Mongo driver waits for a server before giving up."
    )

    # Active collections — one per document language
    MONGODB_COLLECTION_NAME: str = Field(
        "chatbot_policies",
        description="Active collection for English documents (document_language='en').",
    )
    MONGODB_COLLECTION_NAME_AR: str = Field(
        "chatbot_policies_ar",
        description="Active collection for Arabic documents (document_language='ar').",
    )
    MONGODB_COLLECTION_NAME_MIXED: str = Field(
        "chatbot_policies_mixed",
        description="Active collection for mixed-language documents (document_language='mixed').",
    )

    # Disabled/inactive collections (chunks of deactivated files)
    MONGODB_DISABLED_COLLECTION_NAME: str = Field(
        "chatbot_policies_disabled",
        description="Inactive English chunks.",
    )
    MONGODB_DISABLED_COLLECTION_NAME_AR: str = Field(
        "chatbot_policies_ar_disabled",
        description="Inactive Arabic chunks.",
    )
    MONGODB_DISABLED_COLLECTION_NAME_MIXED: str = Field(
        "chatbot_policies_mixed_disabled",
        description="Inactive mixed-language chunks.",
    )

    # Arabic terminology store
    MONGODB_TERMINOLOGY_COLLECTION_NAME: str = Field(
        "chatbot_terminology_ar",
        description="Collection storing Arabic framework terminology dictionaries, used to "
                    "inject accurate domain terms when translating English answers.",
    )

    # Arabic search behaviour
    ARABIC_SEARCH_MIN_HITS: int = Field(
        5,
        description="Minimum hits from the Arabic collection before it is considered sufficient. "
                    "Below this, the search also covers English and mixed collections.",
    )
    ARABIC_SEARCH_LIMIT_MULTIPLIER: float = Field(
        1.5,
        description="Arabic queries fetch limit * this candidates per query so more reach the "
                    "reranker; rounded up to the nearest integer.",
    )

    # Search algorithm tuning
    VECTOR_SEARCH_EXACT: bool = Field(
        False,
        description="False: ANN (approximate, HNSW). True: ENN (exact, exhaustive). "
                    "Has no effect on community MongoDB, which always does an exact search.",
    )
    VECTOR_OVERFETCH_MULTIPLIER: int = Field(
        10,
        description="ANN search asks for this many times `limit` candidates before narrowing "
                    "to the closest `limit`. Not used with VECTOR_SEARCH_EXACT=True.",
    )
    VECTOR_INDEX_NAME: str = Field(
        "vector_index", description="Atlas $vectorSearch index name on each collection."
    )
    TEXT_INDEX_NAME: str = Field(
        "text_search_index", description="MongoDB $text index name on each collection."
    )
    LEXICAL_SEARCH: Literal["bm25", "text"] = Field(
        "bm25",
        description="Lexical half of hybrid search. bm25: in-process stemmed index. "
                    "text: MongoDB $text index.",
    )
    BM25_K1: float = Field(1.5, description="Okapi BM25 term-frequency saturation constant.")
    BM25_B: float = Field(0.75, description="Okapi BM25 length-normalisation constant.")
    BM25_B_AR: float = Field(
        0.4,
        description="Okapi BM25 length-normalisation for the Arabic collection. Lower than BM25_B "
                    "because Arabic regulatory PDFs produce long page-level chunks; aggressive "
                    "length normalisation would unfairly penalise them against short preamble chunks.",
    )
    HYBRID_FUSION_DEPTH_MULTIPLIER: int = Field(
        4,
        description="Hybrid search fetches depth = max(limit * this, HYBRID_FUSION_DEPTH_MIN) "
                    "from each of its two ranked lists before fusing them.",
    )
    HYBRID_FUSION_DEPTH_MIN: int = Field(
        60, description="Floor on the hybrid fusion depth."
    )
    HYBRID_LEXICAL_WEIGHT: float = Field(
        0.5,
        description="RRF weight of the lexical list relative to the vector list (which is 1.0).",
    )
    HYBRID_RRF_K: int = Field(
        10,
        description="Reciprocal Rank Fusion rank-damping constant: score = weight / (k + rank).",
    )
    SEARCH_RESULT_LIMIT: int = Field(
        35, description="How many hits a Search asks the vector store for."
    )
    SEARCH_WARMUP_SECONDS: int = Field(
        45,
        description="After this many idle seconds, one search is run in the background to keep "
                    "the embedding model and DB warm. 0 turns it off.",
    )
    LEGACY_EMBEDDING_MODEL_ID: str = Field(
        "gte-multilingual-base",
        description="Chunks indexed before 'embeddingModel' was recorded are assumed to use "
                    "this model, for the stale-index check at startup.",
    )

    # =========================================================================
    # Embedding
    # =========================================================================

    EMBEDDING_TYPE: Literal["litellm", "azure", "remote"] = Field(
        "remote",
        description="Embedding backend. litellm | azure | remote.",
    )
    EMBEDDING_BASE_URL: str | None = Field(
        None, description="Embeddings endpoint base URL."
    )
    EMBEDDING_MODEL_NAME: str | None = Field(
        None, description="Embedding model name or deployment name."
    )
    EMBEDDING_API_KEY: SecretStr | None = Field(
        None, description="Embeddings endpoint API key."
    )
    EMBEDDING_API_VERSION: str = Field(
        "2024-10-21", description="API version. Only for EMBEDDING_TYPE=azure."
    )
    EMBEDDING_DIMENSION: int = Field(
        768,
        description="Vector dimension the index was created with. Must match the model's output. "
                    "Changing the model requires changing this and reindexing.",
    )
    EMBEDDING_BATCH_SIZE: int = Field(
        32, description="Texts per embeddings request."
    )
    EMBEDDING_SEND_DIMENSIONS: bool = Field(
        False,
        description="Send EMBEDDING_DIMENSION as the request's `dimensions` field, "
                    "for models that can shorten their output.",
    )
    EMBEDDING_TIMEOUT: float = Field(
        60.0, description="How long to wait for one embeddings HTTP call."
    )
    EMBEDDING_MAX_RETRIES: int = Field(
        3, description="Retries on rate-limit or transient server error."
    )
    EMBEDDING_RETRY_BACKOFF_BASE: float = Field(
        2.0,
        description="Retry n waits this ** (n-1) seconds (1s, 2s, 4s at 2.0).",
    )
    EMBEDDING_RETRY_STATUS_CODES: str = Field(
        "429,500,502,503,504",
        description="Comma-separated HTTP statuses that trigger a retry.",
    )
    REINDEX_BATCH_SIZE: int = Field(
        32,
        description="Chunks embedded per request by tools/reindex.py. "
                    "Overridable per run with --batch-size.",
    )

    # =========================================================================
    # Ingestion: Aggregate summary chunks
    # =========================================================================

    AGGREGATE_CHUNKS_ENABLED: bool = Field(
        True,
        description="At ingestion time, generate synthetic inventory chunks that consolidate "
                    "multi-page lists (Arabic article refs, numbered section sub-headings). "
                    "These let counting questions like 'how many requirements are there?' "
                    "be answered from a single retrieved passage. "
                    "Set to False to disable (existing indexed files are unaffected).",
    )
    AGGREGATE_CHUNKS_MIN_ITEMS: int = Field(
        3,
        ge=2,
        description="Minimum number of distinct items (arabic_refs or sub-headings) needed "
                    "before an aggregate summary chunk is emitted for that group.",
    )

    # =========================================================================
    # Ingestion: LLM document summary chunk
    # =========================================================================

    SUMMARY_CHUNK_ENABLED: bool = Field(
        True,
        description="After indexing, generate one LLM section-summary chunk per document section "
                    "(grouped by section heading). Each summary is embedded and stored in the same "
                    "vector-store collection so it co-retrieves with the section's regular chunks. "
                    "Requires CHATBOT_SERVICE_URL so the worker can POST to "
                    "/internal/summary/generate/{file_id}. Set to False to disable.",
    )
    SUMMARY_SECTION_MAX_CHARS: int = Field(
        24_000,
        ge=500,
        description="Maximum characters of concatenated chunk text fed to the LLM per section. "
                    "Sections longer than this are truncated before the prompt is sent. "
                    "Raised from 12 000 to cover long regulatory sections (e.g. a 4-stage lifecycle "
                    "methodology) where the later stages were being cut before the summary was written.",
    )
    SUMMARY_SECTION_MIN_CHUNKS: int = Field(
        2,
        ge=1,
        description="Minimum number of chunks a section must have before a summary is generated. "
                    "Single-chunk sections are skipped — the chunk already IS the full content.",
    )

    # =========================================================================
    # Ingestion: Chunking
    # =========================================================================

    CHUNK_SIZE: int = Field(
        4000,
        description="Characters per chunk for plain-text and email formats "
                    "(RecursiveCharacterTextSplitter).",
    )
    CHUNK_OVERLAP: int = Field(
        200, description="Overlap in characters between consecutive chunks."
    )

    # =========================================================================
    # Ingestion: Image / Vision preprocessing
    # =========================================================================

    VISION_MAX_IMAGE_SIDE: int = Field(
        2048,
        description="The long side of any image handed to the vision model is capped at this, "
                    "so it cannot overrun the model's context window.",
    )
    MAX_BLANK_PAGE_SHARE: float = Field(
        0.5,
        description="Maximum share of a multi-page document's pages that may come out blank. "
                    "Above this, parsing is refused as unreliable. 1.0 turns the check off.",
    )
    VISION_PAGE_RENDER_DPI: int = Field(
        200, description="DPI at which a scanned PDF page is rasterised before the vision model."
    )
    IMAGE_JPEG_QUALITY: int = Field(
        92,
        description="JPEG re-encode quality for uploaded images that need re-encoding "
                    "(EXIF rotation or scale-down).",
    )

    # =========================================================================
    # Vision LLM (ingestion: images and scanned PDFs)
    # =========================================================================

    # 'none' means no vision model; scanned PDFs use tesseract only and images fail.
    # Only fill in the credential block for the value set here.
    VISION_LLM_TYPE: Literal["litellm", "azure", "foundry", "ollama", "openai", "none"] = Field(
        "none",
        description="Vision LLM backend for image OCR+description during ingestion. "
                    "none = opt-out (no credentials needed).",
    )
    VISION_TEMPERATURE: float = Field(
        0.1, description="Sampling temperature for the vision model."
    )
    VISION_NUM_CTX: int = Field(
        8192,
        description="Context window for the vision model (Ollama only). "
                    "Other backends use their deployment's own window.",
    )

    # VISION_LLM_TYPE=litellm — shared with the chat LLM if both use LiteLLM
    LITELLM_BASE_URL: str | None = Field(None, description="LiteLLM proxy base URL.")
    LITELLM_API_KEY: SecretStr | None = Field(None, description="LiteLLM proxy virtual API key.")
    LITELLM_MODEL_NAME: str | None = Field(None, description="Model alias on the LiteLLM proxy.")

    # VISION_LLM_TYPE=openai — a direct OpenAI-compatible endpoint for the vision model
    # (uses its own variables so the chat LLM's LITELLM_* on a different resource can coexist)
    VISION_OPENAI_BASE_URL: str | None = Field(None, description="Vision OpenAI-compatible endpoint.")
    VISION_OPENAI_API_KEY: SecretStr | None = Field(None, description="Vision OpenAI API key.")
    VISION_OPENAI_MODEL: str | None = Field(None, description="Vision model deployment name.")

    # VISION_LLM_TYPE=azure
    AZURE_OPENAI_API_KEY: SecretStr | None = Field(None, description="Azure OpenAI API key (vision).")
    AZURE_OPENAI_ENDPOINT: str | None = Field(None, description="Azure OpenAI endpoint (vision).")
    AZURE_OPENAI_API_VERSION: str = Field("2024-05-01-preview", description="Azure OpenAI API version (vision).")
    AZURE_OPENAI_DEPLOYMENT_NAME: str | None = Field(None, description="Azure OpenAI deployment (vision).")

    # VISION_LLM_TYPE=foundry — Azure AI Foundry catalog model (e.g. a Llama vision model)
    AZURE_AI_FOUNDRY_ENDPOINT: str | None = Field(None, description="Azure AI Foundry endpoint.")
    AZURE_AI_FOUNDRY_API_KEY: SecretStr | None = Field(None, description="Azure AI Foundry API key.")
    AZURE_AI_FOUNDRY_MODEL: str | None = Field(None, description="Azure AI Foundry model name.")
    AZURE_AI_FOUNDRY_API_VERSION: str = Field("2024-05-01-preview", description="Azure AI Foundry API version.")

    # VISION_LLM_TYPE=ollama
    OLLAMA_BASE_URL: str | None = Field(None, description="Ollama server base URL.")
    OLLAMA_MODEL: str = Field("llama3.2-vision:11b", description="Ollama model tag.")

    # =========================================================================
    # Chat LLM
    # =========================================================================

    LLM_TYPE: Literal["litellm"] = Field(
        "litellm", description="Chat model backend. Only litellm is supported."
    )
    TEMPERATURE: float = Field(0.0, description="Sampling temperature for chat completions.")

    # Per-step model overrides — unset means "use the main model (LITELLM_MODEL_NAME)"
    LLM_HELPER_MODEL: str | None = Field(
        None,
        description="Model for rewrite, rerank and translate steps. "
                    "Unset = same as the main model.",
    )
    LLM_FALLBACK_MODEL: str | None = Field(
        None,
        description="Fallback model when the main model errors or times out before the first word.",
    )
    LLM_REWRITE_MODEL: str | None = Field(
        None, description="Overrides LLM_HELPER_MODEL for the query rewrite step."
    )
    LLM_RERANK_MODEL: str | None = Field(
        None, description="Overrides LLM_HELPER_MODEL for the rerank step."
    )
    LLM_TRANSLATE_MODEL: str | None = Field(
        None, description="Overrides LLM_HELPER_MODEL for the translation step."
    )
    LLM_INTENT_MODEL: str | None = Field(
        None, description="Overrides LLM_HELPER_MODEL for the intent routing step."
    )
    LLM_DESCRIBE_MODEL: str | None = Field(
        None, description="Overrides LLM_HELPER_MODEL for writing KB catalog descriptions."
    )
    LLM_AUX_REASONING_EFFORT: str | None = Field(
        None,
        description="Reasoning effort for the helper model (rewrite/rerank/translate). "
                    "'minimal'|'low'|'medium'|'high'. Only for reasoning models (o-series); "
                    "leave unset for other models.",
    )
    LLM_ANSWER_REASONING_EFFORT: str | None = Field(
        None,
        description="Reasoning effort for the answer model. "
                    "'minimal'|'low'|'medium'|'high'. Only for reasoning models.",
    )

    # HTTP connection pool for the shared LLM client
    LLM_WARM_CONNECTIONS: int = Field(
        3,
        description="Connections kept open between chat turns to avoid TCP+TLS handshake latency. "
                    "0 = leave the SDK's own client alone.",
    )
    LLM_HTTP_MAX_CONNECTIONS: int = Field(100, description="Max simultaneous connections on the LLM HTTP client.")
    LLM_HTTP_MAX_KEEPALIVE_CONNECTIONS: int = Field(20, description="Max idle keep-alive connections.")
    LLM_HTTP_KEEPALIVE_EXPIRY_SECONDS: float = Field(300.0, description="How long an idle connection is kept.")
    LLM_HTTP_TIMEOUT_SECONDS: float = Field(600.0, description="Overall timeout for a model call.")
    LLM_HTTP_CONNECT_TIMEOUT_SECONDS: float = Field(10.0, description="TCP/TLS connect timeout.")
    LLM_WARM_PING_INTERVAL_SECONDS: float = Field(
        20.0,
        description="How often idle warm connections are touched so the server doesn't close them.",
    )
    INTENT_ROUTING_ENABLED: bool = Field(
        True,
        description="Run an intent check before searching, so a greeting or list-request is "
                    "answered directly without the full pipeline.",
    )
    RERANK_SHORT_IDS: bool = Field(
        False,
        description="Speed-up: the rerank model writes back only the first 8 characters of each "
                    "chunk id. Slightly shifts lower-rank results; off until validated on your queries.",
    )

    # =========================================================================
    # Chat: Knowledge Base Catalog
    # =========================================================================

    KB_OVERVIEW_ENABLED: bool = Field(
        False,
        description="Allow the bot to tell users what the knowledge base holds. "
                    "Off: the catalog is built but never shown; KB names are removed from replies.",
    )
    NO_OVERVIEW_REPLY: str = Field(
        "I couldn't find relevant information in the knowledge base. "
        "Please try rephrasing your question.",
        description="Reply used when the intent step would name a KB document but "
                    "KB_OVERVIEW_ENABLED is off.",
    )
    KB_CATALOG_CACHE_SECONDS: float = Field(
        60.0, description="How long a replica caches the KB catalog before re-reading it."
    )
    KB_CATALOG_RENDER_MAX_CHARS: int = Field(
        3500,
        description="Past this many characters the catalog is cut to names only in prompts.",
    )
    KB_CATALOG_DESCRIBE_CHARS: int = Field(
        6000, description="Characters from a document's start read to write its catalog description."
    )
    KB_CATALOG_DESCRIPTION_MAX_CHARS: int = Field(
        320, description="Longest catalog description per document."
    )
    KB_CATALOG_NAME_WIDTH: int = Field(
        60, description="Longest a document name gets in the catalog before it is cut."
    )
    KB_NAME_MENTION_MIN_CHARS: int = Field(
        3,
        description="Names shorter than this are ignored by the overview-off name check "
                    "(avoids matching two-letter names inside ordinary words).",
    )
    KB_CATALOG_KEY: str = Field(
        "_kb_catalog/catalog.json",
        description="Path of the catalog file inside the file store.",
    )

    # =========================================================================
    # Chat: Retrieval and Rerank
    # =========================================================================

    NEIGHBOUR_CHUNKS: int = Field(
        5,
        ge=0,
        description="After retrieval, fetch up to this many successor chunks (by chunk_index) "
                    "for each hit, within the same document. Pulls in content that follows a "
                    "retrieved chunk but ranked too low to be retrieved on its own — the main "
                    "failure mode when a topic spans many pages. 0 disables expansion.",
    )
    RERANK_TOP_K: int = Field(
        18, description="Passages kept after reranking and given to the answer model."
    )
    RERANK_SUMMARY_PINS: int = Field(
        2,
        ge=0,
        description="Number of section_summary chunks guaranteed to reach the LLM reranker, "
                    "regardless of their retrieval score. Prevents a summary that covers all "
                    "lifecycle stages from being cut by the RERANK_MAX_CANDIDATES cap before "
                    "the reranker ever sees it. 0 disables pinning.",
    )
    RERANK_MAX_CANDIDATES: int = Field(
        120, description="Max passages sent to the rerank call."
    )
    RERANK_COMPARE_MIN_PER_VERSION: int = Field(
        2, ge=1,
        description="For comparison queries: minimum passages from each document version that "
                    "must reach the reranker and the final context.",
    )
    RERANK_PASSAGE_CHARS: int = Field(
        2500, description="Characters of each passage shown to the rerank call."
    )
    RERANK_ID_CHARS: int = Field(
        8, description="Characters of a chunk id written back by the rerank model (RERANK_SHORT_IDS)."
    )
    USER_CONTEXT_RECENT_QUESTIONS: int = Field(
        0, ge=0, le=20,
        description="Recent questions from the user's other conversations shown to the model for context. "
                    "0 skips the extra DB read.",
    )
    USER_CONTEXT_QUESTION_CHARS: int = Field(
        200, ge=20, description="Each recent question is cut to this many characters."
    )
    QUERY_FUSION_RRF_K: int = Field(
        10, ge=1,
        description="RRF rank-damping constant for fusing multiple rewritten queries from one turn.",
    )
    VERSION_DETECTION_ENABLED: bool = Field(
        True,
        description="Detect which document version a question targets. "
                    "Off = every question uses only the latest versions.",
    )
    VERSION_OVERFETCH_MULTIPLIER: int = Field(
        2, ge=1,
        description="For non-'every version' scopes, fetch this many times as many hits then filter "
                    "to scope, to avoid a version using up a slot meant for another.",
    )

    # =========================================================================
    # Chat: Rate Limit, Evidence Gate, and Trace
    # =========================================================================

    CHAT_RATE_LIMIT_PER_MINUTE: int = Field(
        30,
        description="Max chat turns per user per minute. 0 disables. Counted in Redis.",
    )
    NO_EVIDENCE_GATE_ENABLED: bool = Field(
        True,
        description="When search finds nothing, return NO_EVIDENCE_REPLY immediately instead "
                    "of calling the model with no passages.",
    )
    NO_EVIDENCE_REPLY: str = Field(
        "I couldn't find enough information in the knowledge base to answer that. "
        "Try rephrasing, or ask about a specific document or topic.",
        description="Reply used by the evidence gate when search finds nothing.",
    )
    MIN_RELEVANCE_SCORE: float = Field(
        0.0,
        description="Hits below this score are dropped before fusion. "
                    "0 keeps everything. Read top_score from /admin/chat-trace before setting this.",
    )
    TRACE_MAX_HITS: int = Field(
        30, ge=1, description="Max retrieved passages recorded in one turn's trace."
    )
    TRACE_QUERY_MAX_CHARS: int = Field(
        300, ge=1, description="Longest search query kept in a trace."
    )
    TRACE_ENABLED: bool = Field(
        True,
        description="Store a per-turn trace (queries, passages, outcome, model, config) in "
                    "dbo.chatbot_trace for GET /admin/chat-trace/{history_id}.",
    )
    AUDIT_RETENTION_DAYS: int = Field(
        365, description="Audit-log rows older than this are deleted at startup. 0 = keep forever."
    )
    TRACE_RETENTION_DAYS: int = Field(
        180, description="Chat-trace rows older than this are deleted at startup. 0 = keep forever."
    )

    # =========================================================================
    # Chat: Version Comparison
    # =========================================================================

    COMPARISON_ENABLED: bool = Field(
        True,
        description="Allow generating and retrieving prebaked comparison chunks. "
                    "Off: the generate-comparison endpoint is disabled.",
    )
    COMPARISON_MAX_CHARS_PER_VERSION: int = Field(
        15000,
        description="Max characters taken from each document version when building a comparison prompt.",
    )

    # =========================================================================
    # Chat: Query Rewrite and Expansion
    # =========================================================================

    REWRITE_MAX_QUERIES: int = Field(
        8, description="Hard ceiling on how many searches one chat turn fans out into."
    )
    REWRITE_EXPANSION_BUDGET: int = Field(
        6,
        description="Target fan-out for the rewrite step (splits + alternates). "
                    "REWRITE_MAX_QUERIES is the hard limit.",
    )
    REWRITE_HISTORY_TURNS: int = Field(
        6, description="Recent chat messages shown to the query-rewrite step."
    )
    REWRITE_HISTORY_CHARS: int = Field(
        600, description="Characters per message in the rewrite history window."
    )
    REWRITE_LAST_TURN_CHARS: int = Field(
        2000,
        description="Characters kept from the most recent Q&A pair in the rewrite step "
                    "(higher than REWRITE_HISTORY_CHARS to resolve follow-up references).",
    )
    LIST_EXPANSION_ENABLED: bool = Field(
        True,
        description="For list queries (stages, steps, phases), inject ordinal sub-queries "
                    "('first…', 'second…') to bias vector search toward each section.",
    )
    LIST_EXPANSION_MAX_EXTRAS: int = Field(
        9, description="How many ordinal sub-queries to inject for a list query (covers up to 9 steps/stages)."
    )
    CROSS_LINGUAL_SEARCH_ENABLED: bool = Field(
        True,
        description="When True, non-Arabic queries also search the Arabic collection. "
                    "The multilingual embedding model (text-embedding-3-large) bridges languages, "
                    "so English queries can still retrieve relevant Arabic content. "
                    "Needed when users ask in English about documents that are stored in the Arabic collection.",
    )

    # =========================================================================
    # Chat: Intent Routing
    # =========================================================================

    INTENT_HISTORY_TURNS: int = Field(
        4, description="Recent messages shown to the intent-routing step."
    )
    INTENT_HISTORY_CHARS: int = Field(
        400, description="Characters per message in the intent history window."
    )
    INTENT_MAX_WORDS: int = Field(
        12,
        description="Only messages this short or shorter are offered to the intent step. "
                    "Longer messages go straight to the full pipeline.",
    )

    # =========================================================================
    # Chat: Greeting
    # =========================================================================

    GREETING_MORNING_START_HOUR: int = Field(5, ge=0, le=23, description="Hour 'Good Morning' starts (0-23).")
    GREETING_AFTERNOON_START_HOUR: int = Field(12, ge=0, le=23, description="Hour 'Good Afternoon' starts.")
    GREETING_EVENING_START_HOUR: int = Field(17, ge=0, le=23, description="Hour 'Good Evening' starts.")
    GREETING_NIGHT_START_HOUR: int = Field(21, ge=0, le=23, description="Hour 'Good Night' starts.")

    # =========================================================================
    # Chat: Display and Formatting
    # =========================================================================

    CHATBOT_BASE_URL: str | None = Field(
        None,
        description="Public base URL of this service. When set, citation markers link to "
                    "GET /files/download-by-name on this service rather than directly to storage.",
    )
    CITATION_LINK_STYLE: str = Field(
        "color:#eed202", description="Inline CSS on citation links in answers."
    )
    CITATION_LABEL_NAME_WIDTH: int = Field(
        18, description="Max characters of a document name in an inline citation label."
    )
    CHAT_PAGE_SIZE_DEFAULT: int = Field(
        10, description="Default page size for GET /chat/history and GET /chat/session."
    )
    CHAT_PAGE_SIZE_MAX: int = Field(
        100, description="Max page size accepted; a larger request is a 422."
    )
    TRANSLATION_MIN_RATIO: float = Field(
        0.5,
        description="Minimum length of a translation relative to the original. "
                    "Below this the model is assumed to have summarised instead of translated.",
    )
    LANGUAGE_SCRIPT_SHARE: float = Field(
        0.6,
        description="A script holding at least this share of a text's letters determines its language.",
    )
    LANGUAGE_QUERY_MIN_LETTERS: int = Field(
        4, description="Minimum letters in a query before its script is read."
    )
    LANGUAGE_ANSWER_MIN_LETTERS: int = Field(
        12, description="Minimum letters in an answer before its script is read."
    )

    # =========================================================================
    # Validators
    # =========================================================================

    @field_validator("LOG_LEVEL", "LOG_LEVEL_LIBRARIES")
    @classmethod
    def _log_level(cls, value: str) -> str:
        level = value.strip().upper()
        if level not in LOG_LEVELS:
            raise ValueError(f"must be one of {', '.join(LOG_LEVELS)} (got {value!r})")
        return level

    @field_validator("LOCAL_STORAGE_DIR_MODE")
    @classmethod
    def _octal_permission(cls, value: str) -> str:
        try:
            mode = int(value.strip(), 8)
        except ValueError:
            raise ValueError(f"{value!r} is not an octal permission such as '770' or '755'.")
        if not 0 <= mode <= 0o777:
            raise ValueError(f"{value!r} is outside the permission range 000-777.")
        return value

    @model_validator(mode="after")
    def _greeting_hours_ascend(self) -> "Settings":
        hours = (
            self.GREETING_MORNING_START_HOUR,
            self.GREETING_AFTERNOON_START_HOUR,
            self.GREETING_EVENING_START_HOUR,
            self.GREETING_NIGHT_START_HOUR,
        )
        if list(hours) != sorted(set(hours)):
            raise ValueError(
                "GREETING_MORNING/AFTERNOON/EVENING/NIGHT_START_HOUR must be strictly ascending "
                f"(got {', '.join(map(str, hours))})"
            )
        return self

    model_config = SettingsConfigDict(
        env_file="../.env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )


# ---------------------------------------------------------------------------
# Language-aware collection routing
# ---------------------------------------------------------------------------

def collection_name_for(language: str, settings: "Settings") -> str:
    """The active MongoDB collection for documents of the given language."""
    if language == "ar":
        return settings.MONGODB_COLLECTION_NAME_AR
    if language == "mixed":
        return settings.MONGODB_COLLECTION_NAME_MIXED
    return settings.MONGODB_COLLECTION_NAME


def disabled_collection_name_for(language: str, settings: "Settings") -> str:
    """The disabled/inactive MongoDB collection for documents of the given language."""
    if language == "ar":
        return settings.MONGODB_DISABLED_COLLECTION_NAME_AR
    if language == "mixed":
        return settings.MONGODB_DISABLED_COLLECTION_NAME_MIXED
    return settings.MONGODB_DISABLED_COLLECTION_NAME


@lru_cache
def get_settings() -> Settings:
    """Return the application settings, loaded once from the environment."""
    return Settings()
