.PHONY: venv lock test lint up down

venv:  ## create .venv with runtime + dev dependencies
	uv venv --python 3.13 --allow-existing .venv
	uv pip sync --python .venv/bin/python requirements.txt requirements-dev.txt

lock:  ## re-pin dependencies after editing a .in file
	uv pip compile requirements.in -o requirements.txt --python-version 3.13
	uv pip compile requirements-dev.in -o requirements-dev.txt --python-version 3.13

test:
	.venv/bin/pytest -q

lint:
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .

up:
	docker compose up --build

down:
	docker compose down
