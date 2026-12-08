.PHONY: setup lint build test check run install systemctl uninstall systemctl-remove

PYTHON ?= python3
SYSTEMCTL ?= systemctl
SYSTEMD_USER_DIR ?= $(HOME)/.config/systemd/user
BASHRC ?= $(HOME)/.bashrc
APP_DIR := $(CURDIR)
SYSTEMD_SERVICE := llamacpp-dashboard.service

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

systemctl: ## install and enable the dashboard user service
	@mkdir -p "$(SYSTEMD_USER_DIR)"
	@sed 's|@APP_DIR@|$(APP_DIR)|g' systemd/$(SYSTEMD_SERVICE).in > "$(SYSTEMD_USER_DIR)/$(SYSTEMD_SERVICE)"
	@$(SYSTEMCTL) --user daemon-reload
	@$(SYSTEMCTL) --user enable --now $(SYSTEMD_SERVICE)
	@$(PYTHON) scripts/llstart_alias.py install "$(BASHRC)"

install: systemctl ## alias for systemctl: install and start the dashboard service

systemctl-remove: ## stop, disable, and remove the dashboard user service
	@if [ -f "$(SYSTEMD_USER_DIR)/$(SYSTEMD_SERVICE)" ]; then \
		$(SYSTEMCTL) --user disable --now $(SYSTEMD_SERVICE); \
		rm -f "$(SYSTEMD_USER_DIR)/$(SYSTEMD_SERVICE)"; \
		$(SYSTEMCTL) --user daemon-reload; \
		$(SYSTEMCTL) --user reset-failed $(SYSTEMD_SERVICE); \
	else \
		echo "Dashboard service is not installed."; \
	fi
	@$(PYTHON) scripts/llstart_alias.py remove "$(BASHRC)"

uninstall: systemctl-remove ## alias for systemctl-remove

help: ## show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

.DEFAULT_GOAL := help
