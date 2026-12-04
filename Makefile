.PHONY: help build up down restart logs shell test clean dev status ps exec install lint format type-check pre-commit install-irbrc start-rails attach-rails check-architecture config

# Default target
help: ## Show this help message
	@echo 'Usage: make [target]'
	@echo ''
	@echo 'Development Environment:'
	@echo '  build          Build development containers'
	@echo '  up             Start the development stack (app + default services)'
	@echo '  down           Stop all services'
	@echo '  restart        Restart development environment'
	@echo '  logs           Show logs from all services'
	@echo '  status         Show running containers'
	@echo '  ps             Alias for status'
	@echo ''
	@echo 'Development Tools:'
	@echo '  shell          Open shell in development container'
	@echo '  exec           Execute command in dev container (e.g., make exec CMD="python --version")'
	@echo '  install        Install/update Python dependencies'
	@echo '  test           Run tests in container'
	@echo '  lint           Run linting (ruff) + type checking (ty)'
	@echo '  format         Format code (ruff fmt)'
	@echo '  type-check     Run type checking (ty)'
	@echo '  pre-commit     Run pre-commit hooks'
	@echo ''
	@echo 'Remote Ops:'
	@echo '  install-irbrc  Install contrib/openproject.irbrc into remote OpenProject container'
	@echo '  start-rails    Start local tmux session connected to remote Rails console'
	@echo '  attach-rails   Attach to the tmux Rails console session'
	@echo ''
	@echo 'Maintenance:'
	@echo '  clean          Clean up containers, volumes, and cache'
	@echo '  rebuild        Clean build (no cache)'
	@echo ''
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  %-15s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

# =============================================================================
# Build and Environment Management
# =============================================================================

check-env: ## Validate required environment variables for services
	@echo "Checking environment configuration..."
	@if [ ! -f .env ]; then \
		echo "❌ Missing .env file!"; \
		echo ""; \
		echo "PostgreSQL service requires environment variables."; \
		echo "Quick fix:"; \
		echo "  cp .env.example .env"; \
		echo "  # Edit .env and set POSTGRES_PASSWORD"; \
		echo ""; \
		echo "For help: cat .env.example"; \
		exit 1; \
	fi
	@if [ -f .env ] && [ -z "$$(grep '^POSTGRES_PASSWORD=' .env | cut -d'=' -f2)" ]; then \
		echo "❌ POSTGRES_PASSWORD not set in .env file!"; \
		echo ""; \
		echo "Please edit .env and set a secure password:"; \
		echo "  POSTGRES_PASSWORD=your_secure_password_here"; \
		exit 1; \
	fi
	@echo "✅ Environment configuration OK"

## mocks configured via compose test profile

# The app service sits in the app/dev compose profiles, so a plain
# `docker compose up` (as in CI) leaves it out. The development-stack targets
# opt in to the dev profile: app plus the services without a profile.
DEV_COMPOSE := docker compose --profile dev

build: ## Build development containers
	$(DEV_COMPOSE) build

rebuild: ## Rebuild containers without cache
	$(DEV_COMPOSE) build --no-cache

up dev: ## Start the development stack (app + default services)
	$(DEV_COMPOSE) up -d


down dev-down: ## Stop all services
	$(DEV_COMPOSE) down

restart: ## Restart development environment
	$(DEV_COMPOSE) restart

stop: ## Stop services without removing containers
	$(DEV_COMPOSE) stop

# =============================================================================
# Monitoring and Logs
# =============================================================================

logs: ## Show logs from all services
	$(DEV_COMPOSE) logs -f

logs-app: ## Show logs from app service only
	docker compose logs -f app

status ps: ## Show running containers
	$(DEV_COMPOSE) ps

# =============================================================================
# Development Tools
# =============================================================================

shell: ## Open bash shell in development container
	docker compose exec app bash

exec: ## Execute command in dev container (use CMD="command here")
	@if [ -z "$(CMD)" ]; then \
		echo "Usage: make exec CMD=\"your command here\""; \
		echo "Example: make exec CMD=\"python --version\""; \
		exit 1; \
	fi
	docker compose exec app $(CMD)

install: ## Rebuild the app image after dependency changes and recreate the app container (its venv lives in the image at /opt/venv)
	docker compose build app
	docker compose up -d app

install-test: ## Prepare the test container and its dependencies
	docker compose --profile test up -d test
	docker compose exec test sh -lc 'uv sync --frozen --no-install-project || uv sync --frozen'
	docker compose exec test sh -lc 'mkdir -p var/data var/results var/logs'

# Internal helper: prepare test container (deps + var dirs)
test-prep:
	docker compose --profile test up -d test
	docker compose exec test sh -lc 'uv sync --frozen --no-install-project || uv sync --frozen'
	docker compose exec test sh -lc 'mkdir -p var/data var/results var/logs'

# =============================================================================
# Testing and Quality
# =============================================================================

test: test-prep ## Run tests in dedicated test container (parallel execution)
	docker compose exec test sh -lc 'uv run python -m pytest -n auto'

test-verbose: test-prep ## Run tests with verbose output (parallel execution)
	docker compose exec test sh -lc 'uv run python -m pytest -v -n auto'

test-coverage: test-prep ## Run tests with coverage report (parallel execution)
	docker compose exec test sh -lc 'uv run python -m pytest -n auto --cov=src --cov-report=html --cov-report=term'

test-slow: test-prep ## Run slow tests only (integration/end-to-end)
	docker compose exec test sh -lc 'uv run python -m pytest -m "slow or integration or end_to_end" -n auto'

test-fast: test-prep ## Run fast tests only (unit tests)
	docker compose exec test sh -lc 'uv run python -m pytest -m "not slow and not integration and not end_to_end" -n auto'

test-live-ssh: test-prep ## Run tests with live SSH connections
	docker compose exec test sh -lc 'uv run python -m pytest --live-ssh -n auto'

lint: ## Run linting (ruff) + type checking (ty)
	docker compose exec app sh -lc 'uvx ruff check --fix src tests'
	$(MAKE) type-check

format: ## Format code (ruff fmt)
	docker compose exec app sh -lc 'uvx ruff format src tests'
	# isort replaced by ruff format

type-check: ## Run type checking (ty) in the test image, which carries the dev and test extras
	@mkdir -p var/logs
	DOCKER_UID=$$(id -u) DOCKER_GID=$$(id -g) docker compose --profile test build test
	# The image sets PYTHONPATH=/app, which ty reads as an extra search path and which
	# then reports 11 sibling imports in scripts/ that CI (uv run ty check) does not.
	DOCKER_UID=$$(id -u) DOCKER_GID=$$(id -g) docker compose --profile test run --rm --no-deps test env -u PYTHONPATH ty check --python /usr/local/bin/python

pre-commit: ## Run pre-commit hooks
	docker compose exec app pre-commit run --all-files

# =============================================================================
# Remote Operations (OpenProject Host/Container)
# =============================================================================

install-irbrc: ## Install contrib/openproject.irbrc into remote OpenProject container
	@echo "Installing .irbrc into remote OpenProject container..."
	@set -a; [ -f .env ] && . ./.env; set +a; \
		if [ -z "$$J2O_OPENPROJECT_SERVER" ] || [ -z "$$J2O_OPENPROJECT_CONTAINER" ]; then \
			echo "Missing env: J2O_OPENPROJECT_SERVER and/or J2O_OPENPROJECT_CONTAINER"; \
			exit 1; \
		fi; \
		target=$${J2O_OPENPROJECT_USER:+$$J2O_OPENPROJECT_USER@}$$J2O_OPENPROJECT_SERVER; \
		scp contrib/openproject.irbrc "$$target:/tmp/.irbrc" && \
		ssh -t "$$target" "docker cp /tmp/.irbrc $$J2O_OPENPROJECT_CONTAINER:/app/.irbrc && rm -f /tmp/.irbrc && docker exec -u root -t $$J2O_OPENPROJECT_CONTAINER chmod 644 /app/.irbrc"

start-rails: install-irbrc ## Start local tmux session connected to the remote Rails console
	python scripts/start_rails_tmux.py $(if $(ATTACH),--attach,)

attach-rails: ## Attach to the tmux Rails console session
	tmux attach -t $${J2O_OPENPROJECT_TMUX_SESSION_NAME:-rails_console}

# =============================================================================
# Migration Helpers
# =============================================================================

.PHONY: migrate-stop migrate-start-ff migrate-status
migrate-stop: ## Stop all local/remote migration processes and watchers
	bash scripts/migrate-stop.sh

migrate-start-ff: ## Start NRS migration with fast-forward and larger TE batches
	bash scripts/migrate-start-fast-forward.sh

migrate-status: ## Show current migration status
	bash scripts/migrate-status.sh

# =============================================================================
# Local Development (when not using containers)
# =============================================================================

local-install: ## Install dependencies locally (uv)
	uv sync --frozen

# Fast development path - bypasses Docker overhead
dev-test: ## Run tests locally for fast development feedback (recommended for daily use)
	python -m pytest -n auto $(TEST_OPTS)

container-test: ## Run tests inside the Docker test profile (full dependency stack)
	@# Create var directories on host (volume mount overwrites container /app)
	@mkdir -p var/backups var/data var/debug var/exports var/logs var/output var/output_test var/results var/temp var/run var/snapshots var/snapshots/current var/snapshots/archive
	@# Run the container as the host user so it can write to mounted var/.
	@# Without this, host-mkdir'd dirs are owned by the host UID (e.g. 1001
	@# on GitHub Actions runners) but the container's appuser is UID 1000,
	@# and logging.FileHandler at import time fails with PermissionError.
	DOCKER_UID=$$(id -u) DOCKER_GID=$$(id -g) docker compose --profile test build test
	DOCKER_UID=$$(id -u) DOCKER_GID=$$(id -g) docker compose --profile test run --rm test python -m pytest -m "unit and not slow" $(TEST_OPTS)

container-test-integration: ## Run integration tests inside Docker mocks (slower)
	@# Create var directories on host (volume mount overwrites container /app)
	@mkdir -p var/backups var/data var/debug var/exports var/logs var/output var/output_test var/results var/temp var/run var/snapshots var/snapshots/current var/snapshots/archive
	DOCKER_UID=$$(id -u) DOCKER_GID=$$(id -g) docker compose --profile test build test
	DOCKER_UID=$$(id -u) DOCKER_GID=$$(id -g) docker compose --profile test run --rm test bash -lc 'python -m pytest -m "integration and not slow" $(TEST_OPTS); status=$$?; if [ $$status -ne 0 ] && [ $$status -ne 5 ]; then exit $$status; fi'

dev-test-fast: ## Run fast tests locally for immediate feedback (unit tests only)
	python -m pytest -m "not slow and not integration and not end_to_end" -n auto $(TEST_OPTS)

dev-test-slow: ## Run slow tests locally (integration/end-to-end)
	python -m pytest -m "slow or integration or end_to_end" -n auto $(TEST_OPTS)

dev-test-live-ssh: ## Run tests locally with live SSH connections
	python -m pytest --live-ssh -n auto $(TEST_OPTS)

# Legacy local targets (kept for compatibility)
local-test: ## Run tests locally (parallel execution)
	python -m pytest -n auto

local-test-fast: ## Run fast tests locally (unit tests only)
	python -m pytest -m "not slow and not integration and not end_to_end" -n auto

local-test-slow: ## Run slow tests locally (integration/end-to-end)
	python -m pytest -m "slow or integration or end_to_end" -n auto

local-test-live-ssh: ## Run tests locally with live SSH connections
	python -m pytest --live-ssh -n auto

local-lint: ## Run linting locally
	ruff check --fix src tests || uvx ruff check --fix src tests
	uv run ty check

check-architecture: ## Enforce Cosmic Python layered architecture (import-linter)
	uv run lint-imports

local-format: ## Format code locally
	ruff format src tests || uvx ruff format src tests

# =============================================================================
# Maintenance and Cleanup
# =============================================================================

clean: ## Clean up containers, volumes, and cache
	$(DEV_COMPOSE) down -v --remove-orphans
	docker compose --profile test down -v --remove-orphans
	docker system prune -f
	docker volume prune -f

clean-all: ## Nuclear option: remove everything including images
	$(DEV_COMPOSE) down -v --remove-orphans --rmi all
	docker system prune -af
	docker volume prune -f

# =============================================================================
# Docker Compose Shortcuts
# =============================================================================

pull: ## Pull latest images
	$(DEV_COMPOSE) pull

config: ## Show docker compose configuration
	$(DEV_COMPOSE) config

# =============================================================================
# Development Workflow Helpers
# =============================================================================

check: lint test ## Run all checks (lint + test)

dev-setup: build dev ## Complete development setup (build + start)

dev-reset: clean build dev ## Reset development environment

# Quality gates
ci: format lint test ## Run CI pipeline locally

# =============================================================================
# Variables and Configuration
# =============================================================================

# Allow passing additional docker compose arguments
COMPOSE_ARGS ?=

# Default service profiles (simplified: default and test)
PROFILES ?=

# Test options for flexible test execution
TEST_OPTS ?=
