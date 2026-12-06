PYTHON ?= .env/bin/python
CARGO ?= $(if $(wildcard .env/bin/cargo),.env/bin/cargo,cargo)
export PATH := $(CURDIR)/.env/bin:$(PATH)

.PHONY: install codec modem phy test test-unit lint format demo build check companion grc-demo-data test-grc
install:
	$(PYTHON) -m pip install --no-build-isolation -e '.[dev,system]'

codec:
	sh scripts/build_codec.sh

modem:
	sh scripts/build_modem.sh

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

grc-demo-data:
	$(PYTHON) -m lorawan_gateway.grc.demo_data

lint:
	$(PYTHON) -m ruff check src tests
	$(PYTHON) -m ruff format --check src tests
	$(CARGO) fmt --manifest-path native/codec/Cargo.toml --check

format:
	$(PYTHON) -m ruff check --fix src tests
	$(PYTHON) -m ruff format src tests
	$(CARGO) fmt --manifest-path native/codec/Cargo.toml

demo:
	$(PYTHON) -m lorawan_gateway simulate --config configs/lab.toml

build:
	$(PYTHON) -m build --no-isolation

check: lint test build
