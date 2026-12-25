#!/bin/sh
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

set -eu
/usr/local/bin/hermes-python /etc/cetirun/hermes-runtime.py check
if [ -f /etc/cetirun/model-config-sync.py ] && ! grep -q '^\[program:model-config-sync\]' /tmp/supervisord.conf 2>/dev/null; then
  /usr/local/bin/hermes-python /etc/cetirun/model-config-sync.py \
    --agent-type hermes \
    --source /etc/cetirun/hermes-config.yaml \
    --target "${HERMES_HOME:-/home/vibe/.hermes}/config.yaml" &
fi
exec hermes gateway run --replace --accept-hooks --external-supervisor
