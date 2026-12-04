.PHONY: install lint fmt typecheck test cov check

install:
	uv sync

lint:
	uv run ruff check src tests

fmt:
	uv run ruff format src tests

typecheck:
	uv run mypy src tests

test:
	uv run pytest

cov:
	uv run coverage run -m pytest
	uv run coverage report

check: lint typecheck test
