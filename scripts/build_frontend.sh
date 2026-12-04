#!/usr/bin/env bash
# Rebuild the shipped public and private dashboard bundles as the checkout owner.
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$root"

node_ok() {
  command -v npm >/dev/null && command -v node >/dev/null &&
    node -e 'process.exit(Number(process.versions.node.split(".")[0]) >= 22 ? 0 : 1)'
}

# Serialize builders without creating a lock file in the checkout.
exec 9<"$root"
flock -x 9
if ! node_ok; then
  version=22.23.5
  case $(uname -sm) in
    'Linux x86_64') arch=x64; digest=cdeb8670a0c81f51b4dc4ac61919f9b1ad917b304bf8221eb939570663d240f8 ;;
    'Linux aarch64'|'Linux arm64') arch=arm64; digest=2babb9eb5264860d540849f4b064a6fbdebcdc323657d9d382ce23d313fd5e09 ;;
    *) echo 'Install Node 22+ and npm for this platform.' >&2; exit 1 ;;
  esac
  cache=${XDG_CACHE_HOME:-$HOME/.cache}/tokens-4-patches
  name=node-v${version}-linux-${arch}
  toolchain=$cache/$name
  if [[ ! -d "$toolchain" ]]; then
    mkdir -p -- "$cache"
    tmp=$(mktemp -d "$cache/node-download.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    (
      cd "$tmp"
      url=https://nodejs.org/dist/v$version
      curl --proto '=https' --proto-redir '=https' -fsSL --retry 3 "$url/$name.tar.xz" -o "$name.tar.xz"
      printf '%s  %s\n' "$digest" "$name.tar.xz" | sha256sum -c -
      tar -xJf "$name.tar.xz"
      # Another checkout can finish installing the same version concurrently.
      mv -T -- "$name" "$toolchain" || [[ -d "$toolchain" ]]
    )
    rm -rf -- "$tmp"
    trap - EXIT
  fi
  export PATH="$toolchain/bin:$PATH"
  node_ok || { echo "Invalid Node toolchain: $toolchain" >&2; exit 1; }
fi

# Build outside the served directory; npm ci only touches this private copy.
stage=$(mktemp -d "$root/.frontend-build.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
mkdir "$stage/frontend"
cp package.json package-lock.json "$stage/"
cp frontend/*.{jsx,css} "$stage/frontend/"
(
  cd "$stage"
  npm ci --include=dev --include=optional --ignore-scripts --no-audit --no-fund --prefer-offline
  npm run build
)

assets=(web/ui.css web/ui.js review/desk.css review/desk.js)
for asset in "${assets[@]}"; do
  [[ -s "$stage/$asset" ]] || { echo "Build missing $asset" >&2; exit 1; }
done
for asset in "${assets[@]}"; do
  if ! cmp -s -- "$stage/$asset" "$asset"; then
    chmod 644 "$stage/$asset"
    mv -T -- "$stage/$asset" "$asset"
  fi
done
