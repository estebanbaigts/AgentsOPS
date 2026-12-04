.PHONY: install lint fmt typecheck test cov check migrate

install:
	uv sync

lint:
	uv run ruff check src tests

fmt:
	uv run ruff format src tests

typecheck:
	uv run mypy src tests

# Database tests read the role passwords from deploy/dev/.env.
ENV_FILE := ../deploy/dev/.env
LOAD_ENV := if [ -f $(ENV_FILE) ]; then set -a; . $(ENV_FILE); set +a; fi;

test:
	@$(LOAD_ENV) uv run pytest

cov:
	@$(LOAD_ENV) uv run coverage run -m pytest
	uv run coverage report

migrate:
	@$(LOAD_ENV) AGENTOPS_DATABASE_MIGRATOR_URL=postgresql+asyncpg://agentops_migrator:$$AGENTOPS_MIGRATOR_DB_PASSWORD@127.0.0.1:5432/agentops uv run alembic upgrade head

check: lint typecheck test
