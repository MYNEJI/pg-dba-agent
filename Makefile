# Every target has a plain docker compose / uv equivalent in README.md (Windows without make).
.PHONY: demo reset test lint ask eval eval-compare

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
	uv run --env-file .env python -m agent ask "$(Q)"

# Extra runner options: make eval ARGS="--case p1-orders-page-slow --repeat 3"
eval: .env
	uv run --env-file .env python -m evals $(ARGS)

eval-compare: .env
	uv run --env-file .env python -m evals --prompt-version v1 --prompt-version v2 --repeat 3 $(ARGS)
