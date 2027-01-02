#!/usr/bin/env bash
set -euo pipefail
THIS_DIR="$(cd "$(dirname "$0")" && pwd)"
if [[ -f "$THIS_DIR/../config.env" ]]; then
  PKG_ROOT="$(cd "$THIS_DIR/.." && pwd)"
else
  PKG_ROOT="$(cd "$THIS_DIR/../.." && pwd)/ocean-packages"
fi
# shellcheck source=/dev/null
source "$PKG_ROOT/config.env"
[[ "$OCEAN_REPOSITORY_URL" == https://raw.githubusercontent.com/leonpresistforever-png/Oceanstudio-packages/main/apt ]]
EXPECTED=$(tr -d '[:space:]' < "$PKG_ROOT/keys/ocean-development-repository.fingerprint")
ACTUAL=$(gpg --batch --show-keys --with-colons "$PKG_ROOT/keys/ocean-development-repository.asc" 2>/dev/null | awk -F: '$1=="fpr"{print $10;exit}')
[[ "$EXPECTED" == "$ACTUAL" ]]
grep -Fq 'ocean.list' "$PKG_ROOT/scripts/hydrate-signed-bootstrap.py"
if grep -Fq 'ocean.list.disabled' "$PKG_ROOT/scripts/hydrate-signed-bootstrap.py"; then
  echo 'Online Ocean repository is still disabled in generated bootstraps.' >&2
  exit 1
fi
echo 'Ocean repository configuration tests passed.'
