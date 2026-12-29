#!/usr/bin/env bash
# Makes an empty database into one with all our tables, with nothing but psql: for the tests of a service that isn't written
# in Python. The backend itself applies the migrations with yoyo (db/migrate.py), and nothing here is noted for it.
#
#   migrations/make_database.sh <the database's url, as its owner>
set -euo pipefail

cd "$(dirname "$0")"
export PGOPTIONS="-c client_min_messages=warning"
for file in [0-9]*.sql; do
  case $file in *.rollback.sql) continue ;; esac
  how=(-1)                                                            # one transaction, unless the file says otherwise
  if head -n 1 "$file" | grep -q "transactional: false"; then how=(); fi
  psql "$1" -qXv ON_ERROR_STOP=1 "${how[@]}" -f "$file" > /dev/null || { echo "in $file" >&2; exit 1; }
done
