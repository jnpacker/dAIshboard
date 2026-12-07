.PHONY: setup lint build test check run

PYTHON ?= python3

setup: ## one-time: install the JS syntax checker (user site, pure Python)
	pip install --user --break-system-packages esprima

lint: ## ruff (lint + format check) on Python, esprima on JavaScript
	ruff check server.py tests scripts
	ruff format --check server.py tests scripts
	$(PYTHON) scripts/check_js.py

build: ## byte-compile everything (catches syntax errors without running)
	$(PYTHON) -m compileall -q server.py tests scripts

test: ## runtime tests (unittest, no network required beyond loopback)
	$(PYTHON) -m unittest discover -s tests -t . -v

check: lint build test ## everything CI would run

run: ## start the dashboard
	$(PYTHON) server.py

help: ## show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

.DEFAULT_GOAL := help
