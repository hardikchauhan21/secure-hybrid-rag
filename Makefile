PY ?= python3
VENV ?= .venv
BIN := $(VENV)/bin

.PHONY: help install dev-backend dev-frontend test lint eval eval-hash train corpus up down ragas bench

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

ragas:           ## LLM-judged Ragas metrics (needs OPENAI_API_KEY or GROQ_API_KEY)
	cd backend && ../$(BIN)/pip install -r requirements-eval.txt && ../$(BIN)/python -m scripts.ragas_eval

train:           ## Retrain the prompt-injection classifier
	cd backend && ../$(BIN)/python -m scripts.train_injection_classifier

corpus:          ## Regenerate the synthetic sample corpus
	cd backend && ../$(BIN)/python -m scripts.generate_sample_corpus

up:              ## Start Qdrant + API + UI with Docker (UI on :8080)
	docker compose up -d --build

down:            ## Stop the Docker stack
	docker compose down

bench:           ## Prompt-injection detector on 4 public benchmarks (downloads datasets once)
	cd backend && HF_HUB_DISABLE_XET=1 ../$(BIN)/python -m scripts.benchmark_injection
