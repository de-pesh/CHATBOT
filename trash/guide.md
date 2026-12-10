# Local Development Guide

## Architecture

Two application processes run from your terminal; three infrastructure services run as Docker containers.

| Process | How it runs | Port |
|---|---|---|
| **chatbot-service** | Terminal (Python / uvicorn) | 8000 |
| **kb-worker** | Terminal (Python, same venv) | — |
| Redis | Docker | 6379 |
| MongoDB | Docker | 27017 |
| MSSQL | Docker | 1433 |

Both processes use the same `chatbot-service/` code and the same venv. The worker is started with a different entry point (`python -m app.worker.run`).

---

## Prerequisites

- Python 3.12+
- Docker Desktop (running)
- The repo cloned locally

---

## Step 1 — Configure `.env`

Copy the sample and fill in the three connection strings:

```powershell
copy .env.sample .env
```

Open `.env` and update these values:

### MSSQL

```env
DB_CONNECTION_STRING=Server=localhost,1433;UserID=sa;Password=YOUR_PASSWORD;Database=chatbot
```

The Docker container uses `MSSQL_SA_PASSWORD` as the `sa` password. The default in `.env.sample` is `Chatbot_Local_1`. Keep them in sync:

```env
MSSQL_SA_PASSWORD=Chatbot_Local_1
```

### Redis

```env
REDIS_URL=redis://localhost:6379/0
```

If your Redis has a password:

```env
REDIS_URL=redis://:YOUR_REDIS_PASSWORD@localhost:6379/0
```

### MongoDB

```env
MONGO_CONNECTION_STRING=mongodb://localhost:27017
MONGO_DATABASE_NAME=chatbot
```

### LLM (pick one block and fill it in)

**LiteLLM / Azure AI Foundry:**
```env
LLM_TYPE=litellm
LITELLM_BASE_URL=https://<your-resource>.services.ai.azure.com/openai/v1
LITELLM_API_KEY=YOUR_KEY
LITELLM_MODEL_NAME=YOUR_MODEL_NAME
```

**Azure OpenAI:**
```env
LLM_TYPE=azure
AZURE_OPENAI_API_KEY=YOUR_KEY
AZURE_OPENAI_ENDPOINT=https://<your-resource>.cognitiveservices.azure.com/
AZURE_OPENAI_DEPLOYMENT_NAME=YOUR_DEPLOYMENT
```

### Embeddings

```env
EMBEDDING_TYPE=remote
EMBEDDING_BASE_URL=https://<your-resource>.openai.azure.com/openai/v1
EMBEDDING_MODEL_NAME=text-embedding-3-large
EMBEDDING_API_KEY=YOUR_KEY
EMBEDDING_DIMENSION=3072
```

> `EMBEDDING_DIMENSION` must match what the model actually outputs (3072 for `text-embedding-3-large`, 1536 for `text-embedding-ada-002`, 4096 for `qwen3-embedding-8b`).

### File Storage

For local folder storage:
```env
STORAGE_TYPE=local
LOCAL_STORAGE_PATH=C:/chatbot-files
```

For Azure Blob:
```env
STORAGE_TYPE=azure
AZURE_STORAGE_ACCOUNT_URL=https://<your-account>.blob.core.windows.net
AZURE_STORAGE_ACCOUNT_NAME=<your-account>
AZURE_STORAGE_ACCOUNT_KEY=YOUR_KEY
AZURE_STORAGE_CONTAINER_NAME=YOUR_CONTAINER
```

### Queue

```env
QUEUE_TYPE=redis
CHATBOT_QUEUE_NAME=chatbot_queue
```

---

## Step 2 — Start Docker infra

```powershell
docker compose up -d
```

This starts Redis, MongoDB, and MSSQL. Verify they are healthy:

```powershell
docker compose ps
```

All three should show `healthy` or `running`. MSSQL takes ~30 seconds on first start.

---

## Step 3 — Install Python dependencies

Run once (or after `requirements.txt` changes):

```powershell
python local.py install
```

This creates a venv for `chatbot-service` and installs its dependencies. On Windows the venv lands in `%LOCALAPPDATA%\chatbot-venvs\chatbot-service\`.

---

## Step 4 — Verify connectivity

```powershell
python local.py check
```

Expected output: all items `OK`. If anything shows `FAIL`, fix the corresponding `.env` value and re-run.

---

## Step 5 — Run all services

**Option A — single terminal (recommended):**

```powershell
python local.py run
```

This starts `chatbot-service` on :8000 and `kb-worker` in the same terminal. Both log to stdout with a `[chatbot-service]` / `[kb-worker]` prefix.

**Option B — two separate terminals (easier to read per-service logs):**

Terminal 1 — chatbot-service:
```powershell
cd chatbot-service
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Terminal 2 — kb-worker:
```powershell
cd chatbot-service
.\.venv\Scripts\python.exe -m app.worker.run
```

> On first start, chatbot-service automatically creates the `chatbot` database and applies all SQL schema scripts (`AUTO_APPLY_SCHEMA=true`). Give it ~30 seconds.

---

## Verify it is running

```powershell
start http://127.0.0.1:8000/docs
```

---

## Stopping

- **Option A**: `Ctrl+C` in the `local.py run` terminal.
- **Option B**: `Ctrl+C` in each of the two terminals.
- **Docker infra**: `docker compose down` (add `-v` to wipe database volumes).

---

## Common issues

| Symptom | Fix |
|---|---|
| `MSSQL connection refused` | MSSQL container takes ~30 s to accept logins after `docker compose up`. Wait and retry. |
| `No .env yet` error from `local.py` | Run `copy .env.sample .env` and fill in the values. |
| `No .venv yet` error | Run `python local.py install` first. |
| Embedding dimension mismatch on startup | Set `EMBEDDING_DIMENSION` in `.env` to match your model's actual output size. |
| `CHANGE_ME` error from `local.py check` | Search `.env` for `CHANGE_ME` and replace every occurrence. |
| Port already in use | Something else is on :8000. Stop it or change `MAIN_SERVICE_HOST_PORT` in `.env`. |
