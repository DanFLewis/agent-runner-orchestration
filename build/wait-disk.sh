#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Exits when C: has at least N GB free as build-slot.sh counts it (default 40). Run in the background.
until [ "$(df -BG --output=avail /c | tail -1 | tr -dc 0-9)" -ge "${1:-40}" ]; do sleep 60; done
date; df -BM /c | tail -1
