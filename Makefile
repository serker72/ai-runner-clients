UV ?= uv
PYTEST_TARGETS ?= tests/unit
# services/ появится на следующем подэтапе — wildcard не ломает lint сейчас.
MYPY_TARGETS := $(wildcard libs services)

.PHONY: sync lint test init-db

sync:
	$(UV) sync --all-packages

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy $(MYPY_TARGETS)

test:
	$(UV) run pytest $(PYTEST_TARGETS)

init-db:
	./scripts/init_db.sh
