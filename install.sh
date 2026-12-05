#!/bin/sh
# EarnMcp installer: installs uv if needed, installs earnmcp, runs the setup wizard.
#   curl -LsSf https://raw.githubusercontent.com/singidranta/EarnMcp/main/install.sh | sh
set -eu

REPO="git+https://github.com/singidranta/EarnMcp"

if ! command -v uv >/dev/null 2>&1; then
    echo "Installing uv (Python package manager)..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    # make uv usable in this shell
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

echo "Installing earnmcp..."
uv tool install --force --python 3.13 "$REPO"
uv tool update-shell >/dev/null 2>&1 || true
export PATH="$(uv tool dir --bin):$PATH"

# the wizard needs a keyboard even when this script is piped into sh
if [ -t 0 ]; then
    earnmcp init
elif [ -r /dev/tty ]; then
    earnmcp init < /dev/tty
else
    earnmcp init --yes
fi
