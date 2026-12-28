#!/usr/bin/env bash
# Show new persfin commits and install them after confirmation. Run as persfin.
set -euo pipefail

cd "$(dirname "$0")/.."
git fetch --quiet
if [[ $(git rev-list --count 'HEAD..@{upstream}') -eq 0 ]]; then
    echo "Already up to date."
    exit 0
fi
git log --oneline 'HEAD..@{upstream}'
git diff --stat 'HEAD...@{upstream}'
read -rp "Install these changes? [y/N] " answer
[[ $answer == [yY] ]] || exit 0
git merge --ff-only '@{upstream}'
~/.local/bin/uv sync --locked --no-dev
if ! cmp -s deploy/persfin-sync.service /etc/systemd/system/persfin-sync.service ||
    ! cmp -s deploy/persfin-sync.timer /etc/systemd/system/persfin-sync.timer; then
    echo "The systemd files changed. Copy them to /etc/systemd/system with sudo"
    echo "and run: sudo systemctl daemon-reload"
fi
