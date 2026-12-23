#!/usr/bin/env bash
# Refuse to deploy over a stopped service unless told to start it.
#
# Reads the live replica count of ingest, classifier and adjudicator, and fails
# if any is 0 or has no deployment. Pass "true" as the first argument to start
# them anyway. Changes nothing.
set -euo pipefail

start_stopped="${1:-false}"
stopped=()

for service in classifier adjudicator ingest; do
  # Prints nothing when the deployment does not exist; other errors still fail.
  replicas=$(kubectl get "deployment/$service" --ignore-not-found -o jsonpath='{.spec.replicas}')
  if [ -z "$replicas" ] || [ "$replicas" = "0" ]; then
    stopped+=("$service")
  fi
done

if [ "${#stopped[@]}" -gt 0 ] && [ "$start_stopped" != "true" ]; then
  echo "Stopped or not created yet: ${stopped[*]}. Nothing was changed." >&2
  echo "To start them, run this workflow by hand with start_stopped ticked." >&2
  exit 1
fi
