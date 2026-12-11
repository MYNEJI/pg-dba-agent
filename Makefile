# Every target has a plain docker compose / uv equivalent in README.md (Windows without make).
.PHONY: demo reset test lint ask eval

# Create .env from the example on first run; never overwrite an existing one.
.env:
	cp .env.example .env

demo: .env
	docker compose up -d --build --wait

reset: .env
	docker compose down -v
	$(MAKE) demo

test: .env
	uv run --env-file .env pytest

lint:
	uv run ruff check . && uv run ruff format --check .

ask: .env
	@echo "make ask: the agent arrives in phase 3" && exit 1

eval: .env
	@echo "make eval: the eval runner arrives in phase 4" && exit 1
