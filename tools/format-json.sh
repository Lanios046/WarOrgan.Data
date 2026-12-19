#!/usr/bin/env bash
# Formats dataset JSON files with `jq --indent 2`, keeping any UTF-8 BOM.
# Usage: tools/format-json.sh [--check] [file...]
# With no files, every tracked roster/asset JSON file is used.
set -euo pipefail

check=0
if [[ "${1:-}" == "--check" ]]; then
  check=1
  shift
fi

cd "$(git rev-parse --show-toplevel)"

if [[ $# -gt 0 ]]; then
  files=("$@")
else
  mapfile -t files < <(git ls-files 'WarOrgan.Data.BuildDataset/Assets/**/*.json')
fi

bad=0
for f in "${files[@]}"; do
  [[ "$f" == *.json && -f "$f" ]] || continue
  tmp=$(mktemp)
  if ! { head -c3 "$f" | cmp -s - <(printf '\xef\xbb\xbf') && printf '\xef\xbb\xbf'; jq --indent 2 . "$f"; } > "$tmp"; then
    echo "Invalid JSON: $f" >&2
    rm -f "$tmp"
    bad=1
    continue
  fi
  # Line endings are handled by Git, so ignore CR differences.
  if cmp -s <(tr -d "\r" < "$f" 2>/dev/null) <(tr -d "\r" < "$tmp" 2>/dev/null); then
    rm -f "$tmp"
  elif [[ $check -eq 1 ]]; then
    echo "Not formatted: $f" >&2
    rm -f "$tmp"
    bad=1
  else
    mv "$tmp" "$f"
    echo "Formatted: $f"
  fi
done

if [[ $bad -ne 0 && $check -eq 1 ]]; then
  echo "Run tools/format-json.sh on the files above." >&2
fi
exit $bad
