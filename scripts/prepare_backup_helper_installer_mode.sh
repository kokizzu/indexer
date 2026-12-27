#!/usr/bin/env sh
set -eu

project_dir="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
installer="$project_dir/scripts/install-backup-sudoers.sh"
if [ ! -f "$installer" ] || [ -L "$installer" ]; then
  echo "backup helper installer is not a regular project file" >&2
  exit 1
fi
chmod 0755 "$installer"
