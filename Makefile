.PHONY: check fmt types test db-up db-down

check: fmt types test

fmt:
	uv run ruff format --check .
	uv run ruff check .

types:
	uv run mypy

test:
	uv run pytest

db-up:
	docker compose up -d --wait db

db-down:
	docker compose down -v
