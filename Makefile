PY ?= python3
VENV ?= .venv
BIN := $(VENV)/bin

.PHONY: help install dev-backend dev-frontend test lint eval eval-hash train corpus up down up-sso down-sso sso-test up-saml saml-test up-saml-keys saml-keys-test ragas bench scale-data scale-test load-test demo-usage

help:            ## Show targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

install:         ## Create venv and install backend + frontend dependencies
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -r backend/requirements-dev.txt
	cd frontend && npm ci

dev-backend:     ## Run the API with the sample corpus on :8000
	cd backend && SEED_SAMPLE_CORPUS=true HF_HUB_DISABLE_XET=1 ../$(BIN)/uvicorn app.main:app --reload --port 8000

dev-frontend:    ## Run the React dev server on :5173
	cd frontend && npm run dev

test:            ## Run the backend test suite
	cd backend && ../$(BIN)/pytest -q

lint:            ## Lint backend (ruff) and type-check frontend
	cd backend && ../$(BIN)/ruff check .
	cd frontend && npm run typecheck

eval:            ## Retrieval / answer / RBAC / guardrail evaluation with calibration sweep
	cd backend && HF_HUB_DISABLE_XET=1 ../$(BIN)/python -m scripts.evaluate --embedder fastembed --sweep

eval-hash:       ## Same evaluation with the dependency-free hash embedder
	cd backend && ../$(BIN)/python -m scripts.evaluate --embedder hash --sweep

ragas:           ## LLM-judged Ragas metrics (needs an LLM: LLM_PROVIDER=local is free, or a Groq/OpenAI key)
	cd backend && ../$(BIN)/pip install -r requirements-eval.txt && ../$(BIN)/python -m scripts.ragas_eval

scale-data:      ## Download public distractor documents for the scale test (~60 MB, not committed)
	mkdir -p backend/data/scale && cd backend/data/scale && \
	curl -fL -r 0-31999999 -o edgar.jsonl https://huggingface.co/datasets/eloukas/edgar-corpus/resolve/main/2020/test.jsonl && \
	curl -fL -o fiqa.parquet https://huggingface.co/datasets/BeIR/fiqa/resolve/main/corpus/corpus-00000-of-00001.parquet

scale-test:      ## Demo corpus + ~10k public documents: throughput, latency, RBAC, accuracy (Qdrant on :6333)
	cd backend && HF_HUB_DISABLE_XET=1 ../$(BIN)/python -m scripts.scale_test \
	  --edgar data/scale/edgar.jsonl --fiqa data/scale/fiqa.parquet --qdrant-url http://127.0.0.1:6333

load-test:       ## Concurrent users against a running API (start it with RATE_LIMIT_PER_MINUTE=100000)
	cd backend && ../$(BIN)/python -m scripts.load_test --base-url http://127.0.0.1:8000

train:           ## Retrain the prompt-injection classifier
	cd backend && ../$(BIN)/python -m scripts.train_injection_classifier

demo-usage:      ## Fill an empty demo install with a month of usage for the Analytics page (before dev-backend)
	cd backend && ../$(BIN)/python -m scripts.ingest_corpus && ../$(BIN)/python -m scripts.simulate_usage

corpus:          ## Regenerate the synthetic sample corpus
	cd backend && ../$(BIN)/python -m scripts.generate_sample_corpus

up:              ## Start Qdrant + API + UI with Docker (UI on :8080)
	docker compose up -d --build

down:            ## Stop the Docker stack
	docker compose down

up-sso:          ## Docker stack + Keycloak single sign-on demo (UI on :8080, Keycloak on :8180)
	docker compose -f docker-compose.yml -f docker-compose.sso.yml up -d --build

down-sso:        ## Stop the stack started with up-sso
	docker compose -f docker-compose.yml -f docker-compose.sso.yml down

sso-test:        ## Live single sign-on test against the up-sso stack (real Keycloak sign-ins)
	cd backend && ../$(BIN)/python scripts/sso_live_test.py --app http://localhost:8080 --out eval/results/sso_live

up-saml:         ## The SSO demo over SAML 2.0 instead of OpenID Connect (same Keycloak realm and users)
	docker compose -f docker-compose.yml -f docker-compose.sso.yml -f docker-compose.saml.yml up -d --build

saml-test:       ## Live SAML test against the up-saml stack (sign-ins, RBAC, attacks on a real signed response)
	cd backend && ../$(BIN)/python scripts/sso_live_test.py --protocol saml --app http://localhost:8080 --out eval/results/saml_live

up-saml-keys:    ## up-saml with our own key pair: signed requests, encrypted assertions, single logout (makes sp.key/sp.crt)
	@test -f .saml-sp/sp.key || (mkdir -p .saml-sp && openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
	  -subj /CN=copilot-sp -keyout .saml-sp/sp.key -out .saml-sp/sp.crt 2>/dev/null)
	SAML_SP_PRIVATE_KEY="$$(cat .saml-sp/sp.key)" SAML_SP_CERTIFICATE="$$(cat .saml-sp/sp.crt)" docker compose \
	  -f docker-compose.yml -f docker-compose.sso.yml -f docker-compose.saml.yml -f docker-compose.saml-keys.yml up -d --build

saml-keys-test:  ## Live SAML test against the up-saml-keys stack (also signed requests, encryption, single logout)
	cd backend && ../$(BIN)/python scripts/sso_live_test.py --protocol saml --saml-sp-cert ../.saml-sp/sp.crt \
	  --app http://localhost:8080 --out eval/results/saml_live_keys

bench:           ## Prompt-injection detector on 4 public benchmarks (downloads datasets once)
	cd backend && HF_HUB_DISABLE_XET=1 ../$(BIN)/python -m scripts.benchmark_injection
