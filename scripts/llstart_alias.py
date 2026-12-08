#!/usr/bin/env python3
"""Install or restore the llstart alias for the dashboard user service."""

import sys
from pathlib import Path

LLAMA_ONLY = "alias llstart='systemctl --user start llama-cpp-wsl.service'"
LLAMA_AND_DASHBOARD = (
    "alias llstart='systemctl --user start llama-cpp-wsl.service llamacpp-dashboard.service'"
)


def update_alias(action: str, path: Path) -> None:
    content = path.read_text(encoding="utf-8") if path.exists() else ""
    if action == "install":
        if LLAMA_AND_DASHBOARD in content:
            return
        if content.count(LLAMA_ONLY) == 1:
            path.write_text(content.replace(LLAMA_ONLY, LLAMA_AND_DASHBOARD, 1), encoding="utf-8")
            return
        print(
            f"No standard llstart alias found in {path}; add the dashboard service to it manually."
        )
        return

    if action == "remove" and LLAMA_AND_DASHBOARD in content:
        path.write_text(content.replace(LLAMA_AND_DASHBOARD, LLAMA_ONLY, 1), encoding="utf-8")


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in {"install", "remove"}:
        raise SystemExit("usage: llstart_alias.py install|remove <bashrc-path>")
    update_alias(sys.argv[1], Path(sys.argv[2]))


if __name__ == "__main__":
    main()
