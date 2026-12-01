#!/bin/bash
# Build and install the plx_aead extension (in-database opening of comms envelopes) into one
# Postgres server, then create it in one database. An ops step run by hand, once per server
# and Postgres major version; never by a migration or a deploy (docs/data-protection.md 13).
#
#   deploy/pg/plx_aead/install.sh --pg-config /usr/bin/pg_config [--dsn 'dbname=plx'] [--check]
#
# Needs the server headers (Debian/Ubuntu: postgresql-server-dev-17) and libssl-dev; the
# install step writes into the server's pkglibdir and sharedir (sudo on the box). --dsn: the
# database to CREATE EXTENSION in (a superuser login). --check: build and stop (no install).
# Nothing here turns encryption on: that is PLX_COMMS_CRYPTO (default off).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
pg_config=pg_config; dsn=""; check=0
while [ $# -gt 0 ]; do
  case "$1" in
    --pg-config) pg_config=$2; shift 2 ;;
    --dsn) dsn=$2; shift 2 ;;
    --check) check=1; shift ;;
    *) echo "unknown argument $1" >&2; exit 2 ;;
  esac
done
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT
cp "$here"/plx_aead.c "$here"/plx_aead.control "$here"/plx_aead--1.0.sql "$here"/Makefile "$build"/
make -C "$build" PG_CONFIG="$pg_config" >/dev/null
echo "built $build/plx_aead.so for $("$pg_config" --version)"
[ "$check" = 1 ] && exit 0
sudo=""; [ -w "$("$pg_config" --pkglibdir)" ] || sudo=sudo
$sudo make -C "$build" PG_CONFIG="$pg_config" install >/dev/null
echo "installed into $("$pg_config" --pkglibdir) and $("$pg_config" --sharedir)/extension"
if [ -n "$dsn" ]; then
  psql "$dsn" -X -v ON_ERROR_STOP=1 -q -c "CREATE EXTENSION IF NOT EXISTS plx_aead"
  echo "extension created in: $dsn"
fi
