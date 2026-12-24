#!/usr/bin/env bash
# Build the pinned OpenSSL LTS on Jammy, then replace only the AppDir's private TLS libraries.
set -Eeuo pipefail
appdir=$(realpath -- "${1:?AppDir path required}")
test -f "$appdir/libssl.so.3" && test -f "$appdir/libcrypto.so.3"
test -f "$appdir/home2play"
version=3.5.10
digest=809c73022dfbda5dc7c6c6908cb838d59cbbace61c02f4e6b5cbf0b3c456ca03
[[ $(getconf GNU_LIBC_VERSION) = 'glibc 2.35' ]]

verify_glibc_235() {
  local lib="$1"
  local max_glibc
  max_glibc=$(readelf --version-info "$lib" | grep -Eo 'GLIBC_[0-9.]+' | sort -Vu | tail -n1)
  printf '%s max ABI requirement: %s\n' "$(basename "$lib")" "$max_glibc"
  [[ -n "$max_glibc" && $(printf '%s\n' "$max_glibc" GLIBC_2.35 | sort -Vu | tail -n1) = GLIBC_2.35 ]]
}

cache_dir="${HOME2PLAY_OPENSSL_CACHE_DIR:-}"
if [[ -n "$cache_dir" \
      && -f "$cache_dir/libssl.so.3" \
      && -f "$cache_dir/libcrypto.so.3" \
      && -f "$cache_dir/OpenSSL-${version}.txt" \
      && -f "$cache_dir/SHA256SUMS" ]] \
   && (cd "$cache_dir" && sha256sum -c SHA256SUMS >/dev/null 2>&1); then
  echo "Reusing verified cached OpenSSL ${version} libraries from $cache_dir"
  for name in libssl.so.3 libcrypto.so.3; do
    verify_glibc_235 "$cache_dir/$name"
    install -m 755 -T -- "$cache_dir/$name" "$appdir/$name"
  done
  install -Dm 644 "$cache_dir/OpenSSL-${version}.txt" "$appdir/licenses/OpenSSL-${version}.txt"
  exit 0
fi

scratch=$(mktemp -d "${TMPDIR:-/tmp}/home2play-openssl.XXXXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
cd -- "$scratch"
archive="openssl-${version}.tar.gz"
if [[ -n ${HOME2PLAY_OPENSSL_ARCHIVE:-} ]]; then
  cp -- "$HOME2PLAY_OPENSSL_ARCHIVE" "$archive"
else
  curl --fail --location --retry 3 --max-time 120 --proto '=https' \
    "https://www.openssl.org/source/$archive" -o "$archive"
fi
printf '%s  %s\n' "$digest" "$archive" | sha256sum -c -
tar -xzf "$archive"
cd "openssl-$version"
# ccache (when present, as in CI) turns the ~2 min compile into seconds once its cache is warm.
if command -v ccache >/dev/null 2>&1; then export CC="ccache ${CC:-gcc}"; fi
perl Configure linux-x86_64 shared no-tests --prefix=/opt/home2play-openssl --openssldir=/etc/ssl --libdir=lib
make -j "${HOME2PLAY_BUILD_JOBS:-$(nproc)}" build_sw
make DESTDIR="$scratch/stage" install_sw
libdir="$scratch/stage/opt/home2play-openssl/lib"
for name in libssl.so.3 libcrypto.so.3; do
  verify_glibc_235 "$libdir/$name"
  install -m 755 -T -- "$libdir/$name" "$appdir/$name"
done
install -Dm 644 LICENSE.txt "$appdir/licenses/OpenSSL-${version}.txt"
if [[ -n "$cache_dir" ]]; then
  mkdir -p "$cache_dir"
  install -m 755 -T -- "$libdir/libssl.so.3" "$cache_dir/libssl.so.3"
  install -m 755 -T -- "$libdir/libcrypto.so.3" "$cache_dir/libcrypto.so.3"
  install -Dm 644 LICENSE.txt "$cache_dir/OpenSSL-${version}.txt"
  (cd "$cache_dir" && sha256sum libssl.so.3 libcrypto.so.3 "OpenSSL-${version}.txt" > SHA256SUMS)
fi
