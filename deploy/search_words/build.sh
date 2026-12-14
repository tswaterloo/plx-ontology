#!/bin/bash
# A fresh words-only search index under <root>/build-<UTC stamp>, then <root>/current pointed at
# it (atomic rename); the build before stays, older ones are removed. The data key is wrapped by
# <root>/dev.key (made once, mode 600) until the search class's KMS key exists.
set -euo pipefail
root=${1:?usage: build.sh <root>}
mkdir -p -m 700 "$root"
key="$root/dev.key"
if [ ! -f "$key" ]; then
  python3 -c "import sys; from pathlib import Path; from operating.crypto.local import LocalDevProvider; LocalDevProvider.create_key_file(Path(sys.argv[1]), ['comms-kek'])" "$key"
fi
new="$root/build-$(date -u +%Y%m%dT%H%M%SZ)"
python3 -m operating.sealed_search.build --dsn default --out "$new" --dev-key-file "$key" \
  --words-only --workers 1 --cores 2 --segment-blocks 60000
ln -sfn "$new" "$root/current.next"
mv -T "$root/current.next" "$root/current"
# keep the current build and the one before it
ls -1dt "$root"/build-* | tail -n +3 | xargs -r rm -rf --
