#!/usr/bin/env bash
# Pull a Docker Hub image without depending on one registry being up.
#
#   pull-image.sh IMAGE[:TAG] [ATTEMPTS]
#
# Tries Google's public Docker Hub mirror (mirror.gcr.io) first, then Docker Hub itself, each up to
# ATTEMPTS times (default 3) with growing back-off, and tags the result as IMAGE[:TAG] so later steps
# can use the plain name. Both registries rate-limit shared CI runners from time to time; one bad minute
# on either should not fail a run.
set -uo pipefail

image="${1:?usage: pull-image.sh IMAGE[:TAG] [ATTEMPTS]}"
attempts="${2:-3}"
case "$image" in
  */*) path="$image" ;;          # e.g. bitnami/redis:7
  *)   path="library/$image" ;;  # official images live under library/
esac

for source in "mirror.gcr.io/$path" "docker.io/$path"; do
  for try in $(seq 1 "$attempts"); do
    if docker pull --quiet "$source"; then
      [ "$source" = "$image" ] || docker tag "$source" "$image"
      echo "Pulled $image from $source"
      exit 0
    fi
    if [ "$try" -lt "$attempts" ]; then
      wait=$((try * 10))
      echo "::warning::Pulling $source failed (attempt $try of $attempts); retrying in ${wait}s"
      sleep "$wait"
    fi
  done
  echo "::warning::Giving up on $source"
done

echo "::error::Could not pull $image from mirror.gcr.io or Docker Hub"
exit 1
