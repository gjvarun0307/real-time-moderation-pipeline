#!/usr/bin/env bash
# Set retention on the four pipeline topics, then print their configuration.
#
# retention.bytes applies to each partition, not to the whole topic: a topic can
# hold up to retention.bytes times its partition count. Read the values now on
# the cluster with `rpk topic describe <topic> -c`, then pass them in:
#
#   ESCALATE_RETENTION_BYTES=... VERDICTS_RETENTION_BYTES=... \
#   DLQ_RETENTION_BYTES=... infra/redpanda/configure_topics.sh
set -euo pipefail

: "${ESCALATE_RETENTION_BYTES:?set it to the per-partition retention.bytes of moderation.escalate}"
: "${VERDICTS_RETENTION_BYTES:?set it to the per-partition retention.bytes of moderation.verdicts}"
: "${DLQ_RETENTION_BYTES:?set it to the per-partition retention.bytes of moderation.dlq}"

rpk_topic() {
  kubectl exec redpanda-0 -- rpk topic "$@"
}

configure() {
  rpk_topic alter-config "$1" --set retention.ms=86400000 --set "retention.bytes=$2"
}

configure posts.raw 536870912
configure moderation.escalate "$ESCALATE_RETENTION_BYTES"
configure moderation.verdicts "$VERDICTS_RETENTION_BYTES"
configure moderation.dlq "$DLQ_RETENTION_BYTES"

rpk_topic describe posts.raw moderation.escalate moderation.verdicts moderation.dlq -c
