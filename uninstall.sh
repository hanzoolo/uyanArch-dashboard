#!/usr/bin/env bash
# Remove this uyanArch component from ~/.config and put back what it replaced.
#
#   ./uninstall.sh             undo every install of this component, newest first
#   ./uninstall.sh --dry-run   show what would happen
#
# Files the installer added are removed; files it replaced are restored from
# ~/.config/uyanarch-backup/<component>-<time>/. Files you changed since are
# kept as <file>.uyanarch-mine next to the restored one.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=repo.env
. "$here/repo.env"
dry=0
case "${1:-}" in --dry-run|-n) dry=1 ;; -h|--help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;; esac

config="${XDG_CONFIG_HOME:-$HOME/.config}"
run() { if [ "$dry" = 1 ]; then echo "would: $*"; else "$@"; fi; }

shopt -s nullglob
backups=("$config/uyanarch-backup/$REPO-"*/)
if [ ${#backups[@]} -eq 0 ]; then
  echo "No install of $REPO recorded in $config/uyanarch-backup/; nothing to undo."
  exit 0
fi

if [ ${#UNITS[@]} -gt 0 ] && command -v systemctl >/dev/null 2>&1; then
  run systemctl --user disable --now "${UNITS[@]}" 2>/dev/null || true
fi

for ((i=${#backups[@]}-1; i>=0; i--)); do
  b="${backups[$i]%/}"
  [ -f "$b/installed.txt" ] || continue
  echo "Undoing $(basename "$b")"
  while read -r kind rel; do
    dest="$config/$rel" ours="$here/config/$rel"
    changed=0
    if [ -f "$dest" ] && [ ! -L "$dest" ] && [ -f "$ours" ] && ! cmp -s "$dest" "$ours"; then changed=1; fi
    case "$kind" in
      new)
        if [ "$changed" = 1 ]; then run mv "$dest" "$dest.uyanarch-mine"; else run rm -f "$dest"; fi ;;
      replaced)
        [ "$changed" = 1 ] && run cp -a "$dest" "$dest.uyanarch-mine"
        run rm -f "$dest"
        run cp -a "$b/$rel" "$dest" ;;
    esac
  done < "$b/installed.txt"
  run mv "$b" "$b.undone"
done
[ ${#UNITS[@]} -gt 0 ] && command -v systemctl >/dev/null 2>&1 && run systemctl --user daemon-reload || true
echo "Done. Restart Hyprland (or log out and in) to drop anything still running."
