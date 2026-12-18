#!/bin/sh
# Start LAB//CONTROL in the foreground.  Port and bind address come from lab.json.
cd "$(dirname "$0")" && exec python3 labctl.py "$@"
