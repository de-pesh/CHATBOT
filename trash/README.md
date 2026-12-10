# Chatbot

A document chat stack: upload files, they get parsed/embedded/indexed, then
answered with citations. Two deployable pieces plus infrastructure.

```
FE/               React SPA - chat UI, served under /chatbot/
chatbot-service/  Merged service - HTTP API (auth, chat, files) + kb-worker (ingest worker, same image)
openshift/        OpenShift manifests (secrets, configmap, PVC, deployments, routes)
docs/             architecture.md, guide.md, pipeline.md, deploy.md, openshift-deploy.md, study-1/2
docker-compose.yml  full local stack - all containers
```

## Start here

* **Running locally** (Docker or native) → [guide.md](guide.md)
* **Running against prod infrastructure (VM)** → `python vm.py init && vm.py check && vm.py run`
* **How the ingestion pipeline works** (upload → parse → chunk → embed → index) → [INGESTION.md](INGESTION.md)
* **How the chat pipeline works** (rewrite → retrieve → rerank → answer → translate) → [CHAT.md](CHAT.md)
* **Debugging step by step in VSCode** → [DEBUG_GUIDE.md](DEBUG_GUIDE.md)
* **Frontend API integration** → [frontend-api-integration-guide.md](frontend-api-integration-guide.md)

**One rule for reading the code:** inside each service, `app/logic/` holds pure
functions only (no network, DB, disk or clock - text in, text out); every other
folder does the actual work and imports from it.

Everything is configured in ONE file, `.env` (start from `.env.sample`, which lists every
setting with its description and default - grouped by topic, and generated from the
code by `python scripts/gen_env_sample.py`). Docker ports, image tags, container names and build
registries are in its last section too.

Quickest path to a running stack:

```bash
cp .env.sample .env      # once: then fill in your model keys (the ONE config file)
docker compose build   # first time only
docker compose up -d
```

Then open <http://localhost:3006>.

Prefer your own SQL Server, Redis and MongoDB over containers (no Docker)? Copy
`.env.sample` to `.env`, edit it, then run `python local.py install`, `check`, `run`
(and `ui`) — see [guide.md](guide.md).

The database and tables are created by chatbot-service itself on its first start - in
Docker, natively and on OpenShift alike.
