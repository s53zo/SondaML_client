#!/bin/sh
# Use a reviewed, root-owned client checkout. The installer uses only the
# active-revision policy and fixed host locations for privileged operations.
set -eu
exec /usr/bin/python3 -IB "$(dirname "$0")/model_install.py" "$@"
