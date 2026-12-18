export PYTHONPATH := $(shell pwd)

install:
	@uv sync --all-extras
	@uv run pre-commit install -f

update:
	@uv lock --upgrade
	@uv run pre-commit autoupdate

test:
	@uv run pytest -v -x -p no:warnings --cov-report term-missing --cov=./coraline

lint:
	@uv run pre-commit run --all-files

audit:
	@uv export --locked --all-extras --no-dev --no-emit-project --no-hashes --output-file /tmp/requirements.txt
	@uvx pip-audit==2.10.1 -r /tmp/requirements.txt
