.PHONY: setup lint build test smoke check run install uninstall start stop restart status
.PHONY: systemctl systemctl-remove reset-password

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

smoke: ## boot the server with a temporary database and probe its endpoints
	$(PYTHON) scripts/smoke_test.py

check: lint build test smoke ## everything CI would run

run: ## start the dashboard
	$(PYTHON) server.py

install: ## install, enable, and start the dashboard user service
	@mkdir -p "$(SYSTEMD_USER_DIR)"
	@sed 's|@APP_DIR@|$(APP_DIR)|g' systemd/$(SYSTEMD_SERVICE).in > "$(SYSTEMD_USER_DIR)/$(SYSTEMD_SERVICE)"
	@$(SYSTEMCTL) --user daemon-reload
	@$(SYSTEMCTL) --user enable --now $(SYSTEMD_SERVICE)
	@$(PYTHON) scripts/llstart_alias.py install "$(BASHRC)"

systemctl: install ## alias for install

uninstall: ## stop, disable, and remove the dashboard user service
	@set -e; \
	if [ -f "$(SYSTEMD_USER_DIR)/$(SYSTEMD_SERVICE)" ]; then \
		$(SYSTEMCTL) --user disable --now $(SYSTEMD_SERVICE); \
		rm -f "$(SYSTEMD_USER_DIR)/$(SYSTEMD_SERVICE)"; \
		$(SYSTEMCTL) --user daemon-reload; \
		$(SYSTEMCTL) --user reset-failed $(SYSTEMD_SERVICE); \
	else \
		echo "Dashboard service is not installed."; \
	fi
	@$(PYTHON) scripts/llstart_alias.py remove "$(BASHRC)"

systemctl-remove: uninstall ## alias for uninstall

start: ## start the dashboard user service
	$(SYSTEMCTL) --user start $(SYSTEMD_SERVICE)

stop: ## stop the dashboard user service
	$(SYSTEMCTL) --user stop $(SYSTEMD_SERVICE)

restart: ## restart the dashboard user service
	$(SYSTEMCTL) --user restart $(SYSTEMD_SERVICE)

status: ## show dashboard user service status
	$(SYSTEMCTL) --user status $(SYSTEMD_SERVICE)

reset-password: ## clear the dashboard password; next visit shows setup again
	$(PYTHON) scripts/reset_password.py

help: ## show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

.DEFAULT_GOAL := help
