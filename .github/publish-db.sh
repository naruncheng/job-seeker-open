#!/usr/bin/env bash
# Replaces the jobs-data branch with a single commit holding the database.
# Usage: publish-db.sh <path to jobs.db> <git remote>
set -euo pipefail

db=$1
remote=$2
if [ ! -f "$db" ]; then
  echo "No database at $db, nothing to publish."
  exit 0
fi

work=$(mktemp -d)
cp "$db" "$work/jobs.db"
cd "$work"
git init --quiet --initial-branch=jobs-data
git config core.autocrlf false
git add jobs.db
git -c user.name="nightly" -c user.email="nightly@users.noreply.github.com" \
  commit --quiet --message "jobs.db from $(date -u +%Y-%m-%dT%H:%MZ)"
git push --quiet --force "$remote" jobs-data
echo "Published $(wc -c < jobs.db) bytes to jobs-data."
