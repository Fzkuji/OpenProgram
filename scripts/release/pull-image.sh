#!/usr/bin/env bash
# Get an official image and print the name to run it by. Docker Hub now and then
# refuses a build machine; a public copy of the same image takes its place then.
#
# Usage: image="$(bash scripts/release/pull-image.sh ubuntu:22.04)"
set -euo pipefail

image="${1:?usage: pull-image.sh NAME:TAG}"
for source in "$image" "mirror.gcr.io/library/$image" "public.ecr.aws/docker/library/$image"; do
  if docker pull --quiet "$source" >&2; then
    printf '%s\n' "$source"
    exit 0
  fi
done
printf 'no registry gave the image %s\n' "$image" >&2
exit 1
