# Step-by-Step API Debugging Guide

## Context

This guide walks a junior developer through setting up the development environment for
debugging, launching the chatbot in debug mode, attaching breakpoints to each pipeline
stage, inspecting variables, and identifying errors. The pipeline has three processes
(main service, compute service, Celery worker); each can be debugged independently in VSCode.

---

## Part 1 — Environment Setup

### 1.1 Prerequisites

Install these before anything else:
- **Python 3.12+** — `python --version`
- **Node 22+** — `node --version` (only needed for the UI)
- **Git Bash or PowerShell** — to run commands
- **VSCode** with the **Python** extension installed

### 1.2 Copy and configure `.env`

```powershell
# In the repo root
copy .env.sample .env
```

Open `.env` and fill in every line that still says `CHANGE_ME`. Key settings for a local
debug session:

```ini
# Turn off JWT so you can call APIs without a token
DISABLE_AUTH=True

# Show all internal log lines (most important for debugging)
LOG_LEVEL=DEBUG
LOG_LEVEL_LIBRARIES=WARNING

# Enable the per-turn trace stored in the database
TRACE_ENABLED=True

# Keep the evidence gate on so you can test empty-search behaviour
NO_EVIDENCE_GATE_ENABLED=True
```

> **What `DISABLE_AUTH=True` does:** every request is treated as the built-in
> `dev@local.dev` identity. You can call every API endpoint with curl or the browser
> without a Bearer token.

### 1.3 Install dependencies

```bash
python local.py install
```

This creates one virtual environment per service under
`%LOCALAPPDATA%\chatbot-venvs\`. It will also download the embedding model (~600 MB)
if `EMBEDDING_TYPE=local`.

### 1.4 Verify infrastructure is reachable

```bash
python local.py check
```

Every line must print `OK`. Fix any `FAIL` lines before proceeding — the most common
are Redis not running and an incorrect `MONGO_CONNECTION_STRING`.

---

## Part 2 — Configuring VSCode for Debug Mode

The normal `python local.py run` starts all three processes as subprocesses with their
stdout piped together. That prevents the debugger from attaching. Instead, launch each
service individually from VSCode so you get full breakpoint support.

### 2.1 Launch configuration

The file `.vscode/launch.json` has already been created in the repo. It defines:

| Configuration | Service | Port |
|---|---|---|
| **Debug: Main Service** | FastAPI chat API | 8000 |
| **Debug: Compute Service** | Parsing & indexing REST server | 8001 |
| **Debug: Celery KB Worker** | Document ingestion worker | — |
| **Debug: Full Stack** | All three at once | — |

> **`justMyCode: false`** lets breakpoints fire inside library code (FastAPI, LangChain)
> if needed. Set it to `true` if you only want to stop in your own files.

### 2.2 Starting in Debug Mode

**Option A — Full stack at once:**
1. Open the Run & Debug panel (`Ctrl+Shift+D`)
2. Select **Debug: Full Stack** from the dropdown
3. Click the green play button (or press `F5`)

**Option B — Single service:**
- Pick **Debug: Main Service** when tracing chat API calls
- Pick **Debug: Celery KB Worker** when debugging a file upload/ingest

Each service opens in its own integrated terminal. Wait for the main service to print:

```
INFO:     Application startup complete.
```

before sending any requests.

---

## Part 3 — Setting Breakpoints

A breakpoint pauses execution at a line so you can inspect every variable at that
moment. In VSCode: **click to the left of the line number** in the gutter — a red dot
appears.

The stages below are in execution order. Set breakpoints at the locations marked with
`>>> BREAKPOINT`.

---

### Stage 1 — Request Entry & Authentication

**File:** [main-service-chatbot/app/dependencies.py](main-service-chatbot/app/dependencies.py)

Find the `get_current_user` function.

```python
# >>> BREAKPOINT here — fires on every authenticated request
async def get_current_user(request: Request, ...) -> CurrentUser:
    ...
```

**What to inspect in the Variables panel:**

| Variable | What it tells you |
|---|---|
| `request.headers` | Is the Bearer token or `x-user-id` header present? |
| `current_user` (after it resolves) | Correct `user_id`, `tenant_id`, `email`? |

**Common error:** `401 Unauthorized` → `DISABLE_AUTH` is `False` in `.env` and no valid
token was sent.

---

### Stage 2 — Session Management

**File:** [main-service-chatbot/app/controllers/chat_controller.py](main-service-chatbot/app/controllers/chat_controller.py)

Find `ChatSessionController.ensure_session`.

```python
# >>> BREAKPOINT here
async def ensure_session(self, user_id, conversation_id, ...) -> str:
    ...
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `conversation_id` (parameter) | Was one sent in the request? |
| Return value | The session UUID that all history rows will use |

---

### Stage 3 — Pipeline Orchestrator

**File:** [main-service-chatbot/app/controllers/chat_controller.py](main-service-chatbot/app/controllers/chat_controller.py)

Find `process_chat_stream`.

```python
# >>> BREAKPOINT at the top of this function
async def process_chat_stream(settings, chat_history, query, ...) -> AsyncIterator[dict]:
    ...
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `query` | The raw user message |
| `chat_history` | List of previous messages; check length and content |
| `catalog` | KB catalog object; `.entries` shows what documents are indexed |

---

### Stage 4 — Query Rewrite (LLM Helper #1)

**File:** [main-service-chatbot/app/controllers/chat_steps.py](main-service-chatbot/app/controllers/chat_steps.py)

Find `ChatTurn.rewrite`.

```python
# >>> BREAKPOINT at the return statement
async def rewrite(self) -> tuple[list[str], str, str]:
    ...
    return questions, language, standalone
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `questions` | Expanded queries the vector search will use — should be a non-empty list |
| `language` | Detected query language (`"english"`, `"arabic"`, etc.) |
| `standalone` | The de-contextualised single question |

**Common error:** `questions` is empty or `None` → the LLM returned malformed JSON.
Check `LOG_LEVEL=DEBUG` output for the raw LLM response. Set a breakpoint one line
before the `parse_new_queries` call and hover over the variable holding the LLM reply.

---

### Stage 5 — Intent Classification (LLM Helper #2)

**File:** [main-service-chatbot/app/controllers/chat_steps.py](main-service-chatbot/app/controllers/chat_steps.py)

Find `ChatTurn.check_intent`.

```python
# >>> BREAKPOINT here
async def check_intent(self) -> tuple[str, str] | None:
    ...
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| Return value `None` | Proceed to KB search (correct for knowledge queries) |
| Return `("chitchat", "...")` | Pipeline short-circuits; no KB search will happen |

**Common error:** every query treated as chitchat → `INTENT_MAX_WORDS` is set too high,
or the intent prompt is returning the wrong classification. Temporarily set
`INTENT_ROUTING_ENABLED=False` in `.env` to skip this step entirely while isolating
another bug.

---

### Stage 6 — Vector Retrieval

**File:** [main-service-chatbot/app/controllers/chat_context.py](main-service-chatbot/app/controllers/chat_context.py)

Find `fetch_context`.

```python
# >>> BREAKPOINT at the return statement
async def fetch_context(query, search_runtime, ...) -> list[Hit]:
    ...
    return hits
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `hits` | List of retrieved passages; check `.score` on each |
| `len(hits)` | Should be > 0; if 0, vector search returned nothing |
| `hits[0].text` | First passage text — does it look relevant? |

**Common error:** `len(hits) == 0`:
- MongoDB collection name in `.env` does not match the indexed collection
- `MIN_RELEVANCE_SCORE` is set too high
- Embedding model mismatch (query embedding dimension ≠ index dimension)

Also set a breakpoint in
[main-service-chatbot/app/services/vector/search_runtime.py](main-service-chatbot/app/services/vector/search_runtime.py)
→ `SearchRuntime.search` to inspect the raw MongoDB pipeline and its result count.

---

### Stage 7 — Rerank (LLM Helper #3)

**File:** [main-service-chatbot/app/controllers/chat_steps.py](main-service-chatbot/app/controllers/chat_steps.py)

Find `ChatTurn.rerank`.

```python
# >>> BREAKPOINT at the return statement
async def rerank(self, hits) -> list[Hit]:
    ...
    return reranked
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `hits` (input) | Passages before reranking, in fused-score order |
| `reranked` (output) | Passages after LLM reordering — top passage should be most relevant |
| `len(reranked)` | Should be ≤ `RERANK_TOP_K` (default 10) |

**Common error:** reranked list is in the same order as the input → the LLM returned
malformed `ranked_ids`. Check DEBUG logs for the raw rerank LLM response.

---

### Stage 8 — Evidence Gate

**File:** [main-service-chatbot/app/controllers/chat_controller.py](main-service-chatbot/app/controllers/chat_controller.py)

Inside `process_chat_stream`, find the evidence-gate block.

```python
# >>> BREAKPOINT here
if not passages and settings.NO_EVIDENCE_GATE_ENABLED:
    # Pipeline returns early — no LLM answer call
    ...
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `passages` | Should be non-empty for a knowledge query; empty triggers gate |

---

### Stage 9 — Prompt Construction & Answer Streaming (Main LLM)

**File:** [main-service-chatbot/app/logic/prompts/answer.py](main-service-chatbot/app/logic/prompts/answer.py)

Find `fetch_final_prompt`.

```python
# >>> BREAKPOINT at the return statement
def fetch_final_prompt(all_results, question, ...) -> list[dict]:
    ...
    return messages
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `messages` | Full list of dicts sent to the LLM |
| `messages[-1]["content"]` | Should contain numbered `[1]`, `[2]` passage blocks |

**To inspect the full prompt text while paused:**
1. Open the **Debug Console** (`Ctrl+Shift+Y`)
2. Type: `print(messages[-1]["content"][:3000])`

Then, for the streaming call:

**File:** [main-service-chatbot/app/services/llm/chat_llm.py](main-service-chatbot/app/services/llm/chat_llm.py)

Find `stream_llm`.

```python
# >>> BREAKPOINT here — fires when tokens start flowing
async def stream_llm(self, messages) -> AsyncIterator[str]:
    ...
```

| Variable | What it tells you |
|---|---|
| `messages` | Exactly what is sent to the model |
| Tokens (each iteration) | A long pause before first token = model slow or cold |

---

### Stage 10 — Translation (LLM Helper #4, Arabic only)

**File:** [main-service-chatbot/app/controllers/chat_steps.py](main-service-chatbot/app/controllers/chat_steps.py)

Find `ChatTurn.translate`.

```python
# >>> BREAKPOINT here — only fires for non-English queries
async def translate(self, response, language) -> str:
    ...
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `response` | The English answer going in |
| `language` | Should be `"arabic"` or another non-English language |
| Return value | The translated answer; check that `[n]` citation markers are preserved |

---

### Stage 11 — Post-Pipeline: Save & Done Event

**File:** [main-service-chatbot/app/routers/chat.py](main-service-chatbot/app/routers/chat.py)

Find the block after `process_chat_stream` returns, where `record_success` is called.

```python
# >>> BREAKPOINT here
await sessions.record_success(history_id, final_answer, ...)
```

**What to inspect:**

| Variable | What it tells you |
|---|---|
| `final_answer` | Complete answer string with citation links |
| `history_id` | DB row that was just updated |

---

## Part 4 — Inspecting Variables During a Paused Breakpoint

When execution pauses, three panels are useful:

**Variables panel (left sidebar)**
- Expand any object to see all its fields
- Hover over a variable name in the editor to see its current value

**Debug Console (`Ctrl+Shift+Y`)**
- Run any Python expression while paused

```python
# Full prompt text
print(messages[-1]["content"])

# Count retrieved hits
len(hits)

# Top hit score
hits[0].score if hits else "no hits"

# All settings in effect
vars(settings)

# Documents in the KB catalog
[e.name for e in catalog.entries]

# Query list from rewrite
questions
```

**Call Stack panel**
- Shows exactly which function called the current one
- Click any frame to inspect its local variables

---

## Part 5 — Tracing API Execution with curl

Use these from a second terminal to trigger each stage while breakpoints are active.

### Chat (streaming — SSE frames print as they arrive)

```bash
curl -N -X POST http://127.0.0.1:8000/chat/stream \
  -H "Content-Type: application/json" \
  -d '{"query": "what are the CII criteria?", "chat_history": []}'
```

### Chat (non-streaming — easier to read the full response)

```bash
curl -s -X POST http://127.0.0.1:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"query": "what are the CII criteria?", "chat_history": []}' | python -m json.tool
```

### Check indexed documents

```bash
curl http://127.0.0.1:8000/internal/catalog | python -m json.tool
```

### Upload a document and watch ingestion

```bash
curl -X POST http://127.0.0.1:8000/files/upload -F "file=@path\to\document.pdf"

# Poll until "status": "COMPLETED"
curl http://127.0.0.1:8000/files/{file_id}
```

---

## Part 6 — Reading Log Output

With `LOG_LEVEL=DEBUG` in `.env`:

| Log line pattern | What it means |
|---|---|
| `INFO: Application startup complete` | Main service ready |
| `DEBUG: rewrite →` | Rewrite step result (questions, language) |
| `DEBUG: retrieve →` | Hit counts per collection |
| `DEBUG: rerank →` | Reranked passage ids |
| `INFO: chat turn` | Full turn summary with timing per stage |
| `WARNING: rerank fallback` | LLM returned bad ids; fell back to score order |
| `ERROR: LLM` | Model call failed; check endpoint, API key, rate limits |
| `ERROR: schema` | DB stored procedure error; check DB connection |

---

## Part 7 — Common Errors and How to Fix Them

| Symptom | Where to look | Fix |
|---|---|---|
| `401 Unauthorized` on every request | `dependencies.py` → `get_current_user` | Set `DISABLE_AUTH=True` in `.env` |
| `422 Unprocessable Entity` | FastAPI validation — check response body for field name | Fix the request JSON structure |
| `500` with `NoneType has no attribute` | Breakpoint at crash site — which variable is `None`? | Likely a missing `.env` value or service that failed to start |
| Zero hits from vector search | `search_runtime.py` → `SearchRuntime.search` | Check `MONGODB_COLLECTION_NAME`, `EMBEDDING_DIMENSION`, `VECTOR_INDEX_NAME` match the indexed data |
| All queries answered as chitchat | `chat_steps.py` → `check_intent` | Lower `INTENT_MAX_WORDS` or set `INTENT_ROUTING_ENABLED=False` |
| Answer has no `[n]` citations | `answer.py` → `fetch_final_prompt` — inspect `messages[-1]["content"]` | Check `all_results` is non-empty before the prompt is built |
| File stuck at `PROCESSING` | Celery worker terminal | Is the worker running? Is Redis reachable? |
| `ConnectionError` to MongoDB | Startup log | Fix `MONGO_CONNECTION_STRING` in `.env` |
| Embedding dimension mismatch | Retrieval returns no hits; MongoDB logs a schema error | Match `EMBEDDING_DIMENSION` in `.env` to the model's actual output size |

---

## Verification Checklist

Run through these in order after any code change:

- [ ] `python local.py check` — all infrastructure reachable
- [ ] Main service starts with no errors
- [ ] `GET http://127.0.0.1:8000/internal/catalog` — returns at least one document
- [ ] `POST /chat` with a knowledge question — answer contains `[1]` citation
- [ ] `POST /chat` with `"hello"` — answered without KB search (intent routing)
- [ ] `POST /chat` with a topic not in the KB — `no_evidence` reply, no LLM answer called
- [ ] Upload a PDF → poll until `COMPLETED` → re-query on that document → new passages in answer
