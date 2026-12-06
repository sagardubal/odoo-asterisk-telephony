#!/bin/bash
# Build the Grandstream presence module for a given Asterisk version, inside a throw-away
# Debian 12 container (so the PBX needs no compiler). The module must be built with the
# same build options as the running Asterisk, so we build the Asterisk tree it ships with.
#
# Usage:  modules/build.sh --version 22.11.0 [--arch linux/amd64|linux/arm64] [--out DIR]
# Needs:  docker (or compatible), internet access. Output: DIR/res_pjsip_pidf_grandstream_body_supplement.so
# Check:  the printed AST_BUILDOPT_SUM must equal the one in /usr/include/asterisk/buildopts.h
#         of your Asterisk (Sangoma packages: asterisk22-devel). If the sums differ,
#         Asterisk refuses to load the module.
set -euo pipefail
VER=22.11.0; ARCH=""; OUT="$(pwd)/build-out"
usage() { sed -n 2,11p "$0"; exit "${1:-0}"; }
while [ $# -gt 0 ]; do case $1 in
  --version) VER=$2; shift 2;; --arch) ARCH=$2; shift 2;; --out) OUT=$2; shift 2;;
  -h|--help) usage;; *) usage 2;; esac; done
HERE=$(cd "$(dirname "$0")" && pwd); mkdir -p "$OUT"
cp "$HERE/res_pjsip_pidf_grandstream_body_supplement.c" "$OUT/"
docker run --rm ${ARCH:+--platform "$ARCH"} -e VER="$VER" -v "$OUT:/out" debian:bookworm bash -euo pipefail -c '
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq && apt-get install -y -qq --no-install-recommends build-essential pkg-config \
  libjansson-dev libxml2-dev libsqlite3-dev uuid-dev libssl-dev libedit-dev libsrtp2-dev \
  libcurl4-openssl-dev libspeexdsp-dev curl ca-certificates bzip2 patch python3 file >/dev/null
cd /usr/src
R=https://downloads.asterisk.org/pub/telephony/asterisk/releases
curl -sSfO $R/asterisk-$VER.tar.gz && curl -sSfO $R/asterisk-$VER.sha256 && sha256sum -c asterisk-$VER.sha256
tar xzf asterisk-$VER.tar.gz && cd asterisk-$VER
cp /out/res_pjsip_pidf_grandstream_body_supplement.c res/
./configure --with-pjproject-bundled --with-jansson >/dev/null
make menuselect.makeopts >/dev/null
menuselect/menuselect --disable BUILD_NATIVE --disable-category MENUSELECT_CORE_SOUNDS \
  --disable-category MENUSELECT_MOH --disable-category MENUSELECT_EXTRA_SOUNDS menuselect.makeopts
make -j"$(nproc)" >/dev/null
M=res/res_pjsip_pidf_grandstream_body_supplement.so
cp $M /out/ && file /out/$(basename $M)
grep -o "AST_BUILDOPT_SUM \"[0-9a-f]*\"" include/asterisk/buildopts.h
sha256sum /out/$(basename $M)'
echo BUILD-OK
