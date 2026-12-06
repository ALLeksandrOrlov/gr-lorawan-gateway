PYTHON ?= .env/bin/python
export PATH := $(CURDIR)/.env/bin:$(PATH)

.PHONY: install phy test test-unit lint format build check companion test-grc
install:
	$(PYTHON) -m pip install --no-build-isolation -e '.[dev]'

phy:
	sh scripts/build_phy.sh

test:
	$(PYTHON) -m pytest -q

test-unit:
	$(PYTHON) -m pytest -q --without-dsp -m "not radio"

test-grc:
	QT_QPA_PLATFORM=offscreen $(PYTHON) -m pytest -q tests/test_grc.py

companion:
	$(PYTHON) -m lorawan_gateway.grc.launcher

lint:
	$(PYTHON) -m ruff check src tests
	$(PYTHON) -m ruff format --check src tests

format:
	$(PYTHON) -m ruff check --fix src tests
	$(PYTHON) -m ruff format src tests

build:
	$(PYTHON) -m build --no-isolation

check: lint test build
