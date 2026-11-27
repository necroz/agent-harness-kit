PYTHON ?= python3

.PHONY: test lint check

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m ruff check .

check: lint test
