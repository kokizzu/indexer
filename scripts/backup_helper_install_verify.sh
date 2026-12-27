#!/usr/bin/env sh
set -eu

if [ "$(id -u)" != "0" ]; then
  echo "must run as root through make backup-helper-install-verify" >&2
  exit 1
fi

source_binary="${1:-}"
backup_user="${2:-${SUDO_USER:-}}"
if [ -z "$source_binary" ] || [ ! -f "$source_binary" ] || [ -z "$backup_user" ] || [ "$backup_user" = "root" ]; then
  echo "usage: backup_helper_install_verify.sh /path/to/indexer-backup-helper backup-user" >&2
  exit 2
fi
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "$backup_user" ]; then
  echo "backup user does not match the invoking account" >&2
  exit 2
fi
if ! id "$backup_user" >/dev/null 2>&1; then
  echo "backup destination user is unavailable" >&2
  exit 2
fi

project_dir="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
installer="$project_dir/scripts/install-backup-sudoers.sh"
installed_binary="/usr/local/lib/indexer/indexer-backup-helper"
installed_wrapper="/usr/local/sbin/indexer-backup-sudo-helper"
installed_sudoers="/etc/sudoers.d/indexer-backup-helper"
rollback_id=""

on_exit() {
  result="$?"
  trap - EXIT HUP INT TERM
  if [ "$result" -ne 0 ] && [ -n "$rollback_id" ]; then
    if ! sh "$installer" --rollback "$rollback_id"; then
      echo "automatic helper rollback failed; rollback-id=$rollback_id" >&2
    else
      echo "helper installation rolled back; rollback-id=$rollback_id" >&2
    fi
  fi
  exit "$result"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

install_output="$(sh "$installer" --user "$backup_user" "$source_binary")"
printf '%s\n' "$install_output"
rollback_id="$(printf '%s\n' "$install_output" | sed -n 's/.*rollback-id=\([A-Za-z0-9_-][A-Za-z0-9_-]*\).*/\1/p')"
if [ -z "$rollback_id" ]; then
  echo "installed helper did not return a rollback id" >&2
  exit 1
fi

if [ "$(stat -c '%u:%g:%a' "$installed_binary")" != "0:0:755" ]; then
  echo "installed helper ownership or permissions are unsafe" >&2
  exit 1
fi
if [ "$(stat -c '%u:%g:%a' "$installed_wrapper")" != "0:0:755" ]; then
  echo "installed wrapper ownership or permissions are unsafe" >&2
  exit 1
fi
if [ "$(stat -c '%u:%g:%a' "$installed_sudoers")" != "0:0:440" ]; then
  echo "installed sudoers ownership or permissions are unsafe" >&2
  exit 1
fi
if ! cmp -s "$source_binary" "$installed_binary"; then
  echo "installed helper differs from the compiled fixture" >&2
  exit 1
fi
sh -n "$installed_wrapper"
visudo -cf "$installed_sudoers" >/dev/null
python3 -I "$project_dir/scripts/backup_helper_fixture.py" "$backup_user"

trap - EXIT HUP INT TERM
echo "isolated helper verification passed; rollback-id=$rollback_id"
