#!/bin/sh
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

set -e

STATE_DIR=${OPENCLAW_STATE_DIR:-/home/vibe/.openclaw}
CONFIG_PATH=${OPENCLAW_CONFIG_PATH:-${STATE_DIR}/openclaw.json}
STAMP_PATH="${STATE_DIR}/.cetirun-doctor-stamp"
IMAGE_REF=${CETIRUN_INIT_IMAGE:-}

compute_fingerprint() {
  if [ -z "${IMAGE_REF}" ] || [ ! -f "${CONFIG_PATH}" ]; then
    return 1
  fi
  if command -v jq >/dev/null 2>&1; then
    canonical=$(jq -cS . "${CONFIG_PATH}" 2>/dev/null) || return 1
    [ -n "${canonical}" ] || return 1
    hash_out=$(printf '%s\n' "${canonical}" | sha256sum) || return 1
  else
    hash_out=$(sha256sum "${CONFIG_PATH}") || return 1
  fi
  config_sha=${hash_out%% *}
  [ -n "${config_sha}" ] || return 1
  ext_sig=""
  if [ -d "${STATE_DIR}/extensions" ]; then
    # Include hidden extensions, but not the parent that init-home updates on every start.
    listing=$(LC_ALL=C ls -lA "${STATE_DIR}/extensions/") || return 1
    ext_out=$(printf '%s\n' "${listing}" | sha256sum) || return 1
    ext_sig=${ext_out%% *}
  fi
  printf 'v1\nimage=%s\nconfig=%s\nextensions=%s\nskills=%s\n' \
    "${IMAGE_REF}" "${config_sha}" "${ext_sig}" "${CETIRUN_SKILLS_DIGEST:-}"
}

if [ "${CETIRUN_DOCTOR_ALWAYS:-false}" != "true" ] && [ -f "${STAMP_PATH}" ]; then
  if current_fp=$(compute_fingerprint); then
    saved_fp=$(cat "${STAMP_PATH}" 2>/dev/null || true)
    if [ "${current_fp}" = "${saved_fp}" ]; then
      exit 0
    fi
  fi
fi

# Clear any prior stamp before running doctor so an interrupted or failed run
# always triggers doctor again on the next startup.
rm -f "${STAMP_PATH}"
openclaw doctor --fix --non-interactive --yes

if post_fp=$(compute_fingerprint); then
  tmp_stamp=$(mktemp "${STAMP_PATH}.tmp.XXXXXX")
  trap 'rm -f "${tmp_stamp}"' 0
  printf '%s\n' "${post_fp}" > "${tmp_stamp}"
  chmod 600 "${tmp_stamp}"
  mv -f "${tmp_stamp}" "${STAMP_PATH}"
  trap - 0
fi
