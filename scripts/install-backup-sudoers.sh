#!/usr/bin/env sh
set -eu

usage() {
  cat >&2 <<'EOF_USAGE'
usage: install-backup-sudoers.sh [--root ROOT] [--project-dir DIR] [--user USER] /path/to/indexer-backup-helper
       install-backup-sudoers.sh [--root ROOT] --rollback ROLLBACK_ID
EOF_USAGE
}

root_prefix="/"
project_dir=""
backup_user="${BACKUP_SUDO_USER:-${SUDO_USER:-}}"
rollback_id=""
source_binary=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --root)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      root_prefix="$2"
      shift 2
      ;;
    --project-dir)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      project_dir="$2"
      shift 2
      ;;
    --user)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      backup_user="$2"
      shift 2
      ;;
    --rollback)
      [ "$#" -ge 2 ] || { usage; exit 2; }
      rollback_id="$2"
      shift 2
      ;;
    --)
      shift
      [ "$#" -le 1 ] || { usage; exit 2; }
      source_binary="${1:-}"
      shift || true
      ;;
    -*|"")
      usage
      exit 2
      ;;
    *)
      [ -z "$source_binary" ] || { usage; exit 2; }
      source_binary="$1"
      shift
      ;;
  esac
done

case "$root_prefix" in
  /*) ;;
  *) echo "install root must be an absolute path" >&2; exit 2 ;;
esac
mkdir -p "$root_prefix"
root_prefix="$(CDPATH= cd -P -- "$root_prefix" && pwd)"
if [ "$root_prefix" = "/" ] && [ "$(id -u)" != "0" ]; then
  echo "system installation requires root; use: make install-backup-sudoers" >&2
  exit 1
fi

rooted() {
  if [ "$root_prefix" = "/" ]; then
    printf '%s' "$1"
  else
    printf '%s%s' "$root_prefix" "$1"
  fi
}

helper_path="$(rooted /usr/local/sbin/indexer-backup-sudo-helper)"
binary_path="$(rooted /usr/local/lib/indexer/indexer-backup-helper)"
sudoers_path="$(rooted /etc/sudoers.d/indexer-backup-helper)"
rollback_base="$(rooted /var/lib/indexer-backup-helper/rollback)"

if [ -L "$rollback_base" ] || { [ -e "$rollback_base" ] && [ ! -d "$rollback_base" ]; }; then
  echo "backup helper rollback directory is not a regular directory" >&2
  exit 1
fi

for path_value in "$helper_path" "$binary_path" "$sudoers_path"; do
  case "$path_value" in
    *[!A-Za-z0-9_./-]*)
      echo "install paths may contain only letters, numbers, slash, dot, underscore, and dash" >&2
      exit 2
      ;;
  esac
done

restore_one() {
  name="$1"
  destination="$2"
  state=""
  while IFS=' ' read -r entry_state entry_name; do
    if [ "$entry_name" = "$name" ]; then
      state="$entry_state"
      break
    fi
  done < "$backup_dir/manifest"
  case "$state" in
    present)
      [ -e "$backup_dir/$name" ] || [ -L "$backup_dir/$name" ] || {
        echo "rollback snapshot is incomplete" >&2
        return 1
      }
      restore_stage="${destination}.restore.$$"
      rm -f "$restore_stage"
      cp -a "$backup_dir/$name" "$restore_stage"
      mv -f "$restore_stage" "$destination"
      ;;
    absent)
      rm -f "$destination"
      ;;
    *)
      echo "rollback snapshot manifest is invalid" >&2
      return 1
      ;;
  esac
}

if [ -n "$rollback_id" ]; then
  case "$rollback_id" in
    *[!A-Za-z0-9_-]*|"") echo "invalid backup helper rollback id" >&2; exit 2 ;;
  esac
  if [ "$(id -u)" != "0" ] && [ "$root_prefix" = "/" ]; then
    echo "system rollback requires root" >&2
    exit 1
  fi
  backup_dir="$rollback_base/$rollback_id"
  if [ ! -d "$backup_dir" ] || [ -L "$backup_dir" ] || [ ! -f "$backup_dir/manifest" ]; then
    echo "backup helper rollback snapshot is unavailable" >&2
    exit 1
  fi
  if [ "$(id -u)" = "0" ] && [ "$(stat -c '%u:%a' "$backup_dir")" != "0:700" ]; then
    echo "backup helper rollback snapshot permissions are unsafe" >&2
    exit 1
  fi

  restore_one wrapper "$helper_path"
  restore_one binary "$binary_path"
  restore_one sudoers "$sudoers_path"
  echo "restored backup helper rollback-id=$rollback_id"
  exit 0
fi

if [ -z "$backup_user" ] || [ "$backup_user" = "root" ]; then
  echo "set BACKUP_SUDO_USER to the non-root web user, or run via sudo from that user" >&2
  exit 1
fi
case "$backup_user" in
  *[!A-Za-z0-9_.-]*|"") echo "invalid backup helper user" >&2; exit 2 ;;
esac
if [ -z "$source_binary" ] || [ ! -f "$source_binary" ]; then
  usage
  exit 2
fi
case "$source_binary" in
  /*) ;;
  *) source_binary="$(CDPATH= cd -P -- "$(dirname -- "$source_binary")" && pwd)/$(basename -- "$source_binary")" ;;
esac

if [ -z "$project_dir" ]; then
  project_dir="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
fi
case "$project_dir" in
  /*) ;;
  *) echo "project directory must be an absolute path" >&2; exit 2 ;;
esac
project_dir="$(CDPATH= cd -P -- "$project_dir" && pwd)"
for path_value in "$source_binary" "$project_dir"; do
  case "$path_value" in
    *[!A-Za-z0-9_./-]*)
      echo "helper and project paths may contain only letters, numbers, slash, dot, underscore, and dash" >&2
      exit 2
      ;;
  esac
done

mkdir -p "$(dirname -- "$helper_path")" "$(dirname -- "$binary_path")" "$(dirname -- "$sudoers_path")" "$rollback_base"
chmod 0700 "$rollback_base"
if [ "$(id -u)" = "0" ]; then
  chown root:root "$rollback_base"
  file_owner=0
  file_group=0
else
  file_owner="$(id -u)"
  file_group="$(id -g)"
fi

umask 077
rollback_id="$(date +%Y%m%d%H%M%S)-$$"
backup_dir="$rollback_base/$rollback_id"
mkdir "$backup_dir"
chmod 0700 "$backup_dir"
manifest="$backup_dir/manifest"
: > "$manifest"
chmod 0600 "$manifest"

save_one() {
  name="$1"
  path_value="$2"
  if [ -f "$path_value" ] || [ -L "$path_value" ]; then
    cp -a "$path_value" "$backup_dir/$name"
    printf 'present %s\n' "$name" >> "$manifest"
  elif [ -e "$path_value" ]; then
    echo "refusing to replace non-file helper path" >&2
    return 1
  else
    printf 'absent %s\n' "$name" >> "$manifest"
  fi
}

save_one wrapper "$helper_path"
save_one binary "$binary_path"
save_one sudoers "$sudoers_path"

stage_wrapper="$(mktemp "${helper_path}.stage.XXXXXX")"
stage_binary="$(mktemp "${binary_path}.stage.XXXXXX")"
stage_sudoers="$(mktemp "${sudoers_path}.stage.XXXXXX")"
cleanup_stages() {
  rm -f "${stage_wrapper:-}" "${stage_binary:-}" "${stage_sudoers:-}"
}
restore_all() {
  restore_rc=0
  restore_one wrapper "$helper_path" || restore_rc=1
  restore_one binary "$binary_path" || restore_rc=1
  restore_one sudoers "$sudoers_path" || restore_rc=1
  return "$restore_rc"
}
apply_started=0
on_exit() {
  result="$?"
  trap - EXIT HUP INT TERM
  if [ "$result" -ne 0 ] && [ "$apply_started" -eq 1 ]; then
    if ! restore_all; then
      echo "automatic rollback failed; use rollback-id=$rollback_id" >&2
    else
      echo "automatic rollback restored rollback-id=$rollback_id" >&2
    fi
  fi
  cleanup_stages
  exit "$result"
}
trap on_exit EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

install -o "$file_owner" -g "$file_group" -m 0755 "$source_binary" "$stage_binary"
cat > "$stage_wrapper" <<EOF_HELPER
#!/usr/bin/env sh
set -eu

if [ "\$#" -lt 2 ] || [ "\$#" -gt 3 ] || [ "\$1" != "backup-helper" ]; then
  echo "usage: indexer-backup-sudo-helper backup-helper <backup/estimate|backup/run|backup/archive-sources|backup/archive-stream> [json-payload]" >&2
  exit 2
fi

action="\$2"
payload="\${3:-}"
if [ -z "\$payload" ]; then
  payload='{}'
fi
case "\$action" in
  backup/estimate|backup/run|backup/archive-sources|backup/archive-stream) ;;
  *)
    echo "unsupported backup helper action: \$action" >&2
    exit 2
    ;;
esac

cd "$project_dir"
INDEXER_BACKUP_HELPER_CHILD=1 exec "$binary_path" backup-helper "\$action" "\$payload"
EOF_HELPER
chown "$file_owner:$file_group" "$stage_wrapper"
chmod 0755 "$stage_wrapper"
printf '%s ALL=(root) NOPASSWD: %s\n' "$backup_user" "$helper_path" > "$stage_sudoers"
chown "$file_owner:$file_group" "$stage_sudoers"
chmod 0440 "$stage_sudoers"
visudo -cf "$stage_sudoers" >/dev/null

apply_started=1
mv -f "$stage_binary" "$binary_path"
stage_binary=""
mv -f "$stage_wrapper" "$helper_path"
stage_wrapper=""
mv -f "$stage_sudoers" "$sudoers_path"
stage_sudoers=""
apply_started=0

echo "installed backup helper paths; rollback-id=$rollback_id"
