#!/bin/bash
# macOS launcher: double-click in Finder (opens a Terminal window; keep it open while trading).
cd "$(dirname "$0")" || exit 1
exec ./.venv/bin/python -m qtrader.app
