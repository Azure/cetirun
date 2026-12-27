# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

ARG VERSION=dev
ARG GIT_SHA=unknown
ARG BASE_IMAGE=mcr.microsoft.com/aks/ai-runtime/cetirun/cetirun-base:latest
ARG OPENCLAW_VERSION=2026.9.6

# Resolve and fetch OpenClaw from npm in a base-derived stage so registry
# configuration matches runtime. Verify the exact published tarball by SRI;
# npm pack would needlessly unpack and repack this large package under QEMU.
FROM ${BASE_IMAGE} AS openclaw-source
ARG OPENCLAW_VERSION
ARG OPENCLAW_TARBALL_INTEGRITY=sha512-Ie0kyQSCVfFqixsgVg39vevUDq01Ch5u3+7Yu5Y3qARczmdAe+lzp8bVnO9925rHiW/+CFp70zfORCyPmCH31g==
# Override NPM_REGISTRY to use a different package mirror.
ARG NPM_REGISTRY=https://registry.npmjs.org/
COPY --chown=vibe:vibe .npmrc /home/vibe/.npmrc
RUN npm config set registry "${NPM_REGISTRY}" && \
    npm config set replace-registry-host npmjs && \
    mkdir -p /home/vibe/openclaw-pack && \
    metadata=$(npm --min-release-age=0 view "openclaw@${OPENCLAW_VERSION}" dist.tarball dist.integrity --json) && \
    tarball_url=$(printf '%s' "$metadata" | jq -er '(if type == "array" then .[0] else . end)["dist.tarball"]') && \
    registry_integrity=$(printf '%s' "$metadata" | jq -er '(if type == "array" then .[0] else . end)["dist.integrity"]') && \
    test "$registry_integrity" = "$OPENCLAW_TARBALL_INTEGRITY" && \
    curl -fsSL --retry 5 --retry-all-errors --connect-timeout 30 \
      "$tarball_url" -o /home/vibe/openclaw-pack/openclaw.tgz && \
    node -e 'const crypto=require("crypto"),fs=require("fs"); const actual="sha512-"+crypto.createHash("sha512").update(fs.readFileSync(process.argv[1])).digest("base64"); if(actual!==process.argv[2]) throw new Error("OpenClaw tarball integrity mismatch")' \
      /home/vibe/openclaw-pack/openclaw.tgz "$OPENCLAW_TARBALL_INTEGRITY"

FROM ${BASE_IMAGE}
ARG VERSION
ARG GIT_SHA

LABEL org.opencontainers.image.source="https://github.com/Azure/CetiRun"
LABEL org.opencontainers.image.description="CetiRun OpenClaw gateway image"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.revision="${GIT_SHA}"
LABEL org.opencontainers.image.licenses="MIT"

ARG OPENCLAW_VERSION
ARG CLAWHUB_VERSION=0.23.3
ARG NPM_REGISTRY=https://registry.npmjs.org/

ENV CLAWHUB_WORKDIR=/home/vibe/.openclaw/
ENV OPENCLAW_SERVICE_VERSION=$OPENCLAW_VERSION

COPY --from=openclaw-source /home/vibe/openclaw-pack/openclaw.tgz /tmp/openclaw.tgz

RUN npm config set registry "${NPM_REGISTRY}" && \
    npm config set replace-registry-host npmjs && \
    cd /usr/local/share/npm-global/lib && \
    npm pkg set 'allowScripts.openclaw=true' --json && \
    npm --min-release-age=0 install /tmp/openclaw.tgz clawhub@${CLAWHUB_VERSION} && \
    for b in node_modules/.bin/*; do \
      [ -L "$b" ] && ln -sf "$(readlink -f "$b")" /usr/local/share/npm-global/bin/$(basename "$b"); \
    done && \
    npm cache clean --force && \
    rm -f /tmp/openclaw.tgz

# Project installs identify a local tarball by its trusted file: source, not by
# the package name. Let npm write that exact approval, run only OpenClaw's
# reviewed lifecycle, and prove that the package's pending marker was retired.
RUN cd /usr/local/share/npm-global/lib && \
    npm pkg delete allowScripts.openclaw && \
    npm install-scripts approve openclaw && \
    npm rebuild openclaw && \
    test ! -e node_modules/openclaw/.openclaw-lifecycle-pending && \
    set -- $(openclaw --version) && \
    test "$1" = OpenClaw && \
    test "$2" = "${OPENCLAW_VERSION}"

# ClawHub 0.23.3 and OpenAI 7.x still resolve undici 7.29.0
# (GHSA-3wwx-pv8p-q78v). Keep this one major-scoped override until their
# published manifests require the fixed 7.29.1 or later release.
ARG CLAWHUB_UNDICI_VERSION=7.29.1
RUN --mount=from=openclaw-source,source=/home/vibe/openclaw-pack/openclaw.tgz,target=/tmp/openclaw.tgz,ro \
    cd /usr/local/share/npm-global/lib && \
    npm pkg set "overrides[undici@7]=${CLAWHUB_UNDICI_VERSION}" && \
    npm install --omit=dev --no-audit --no-fund && \
    npm ls "undici@${CLAWHUB_UNDICI_VERSION}" --all >/dev/null && \
    ! npm ls undici@7.29.0 --all >/dev/null 2>&1

# Install every external plugin exposed by the CetiRun OpenClaw values, pinned
# to the OpenClaw version. Telegram is already included in the core package.
# After install, prune non-linux-x64 optional platform binaries that openclaw
# plugins install pulls for other architectures.
# The state directory of the installs is disposable, so that instances do not
# share a device key. The plugins move into the OpenClaw package, where
# OpenClaw's own image also puts selected plugins: OpenClaw runs them in place,
# but copies installed plugins into HOME several times during each start.
# Its postinstall script removes unknown files from the package, so the last
# npm install of the package comes before this step.
# Warm the npm cache before the managed installs. The managed installer has a
# five-minute work timeout with no CLI override; an ARM host building the
# required linux/amd64 image under QEMU can exceed it even while npm is healthy.
COPY --chown=vibe:vibe agents/openclaw/check-openat2.py agents/openclaw/bundle-plugins.py /tmp/
RUN python3 /tmp/check-openat2.py && rm /tmp/check-openat2.py
RUN export OPENCLAW_STATE_DIR=/tmp/openclaw-plugins && \
    npm --min-release-age=0 install \
      --prefix /tmp/openclaw-plugin-prefetch \
      --omit=dev \
      --omit=peer \
      --legacy-peer-deps \
      --ignore-scripts \
      --no-audit \
      --no-fund \
      --package-lock=false \
      --save=false \
      "@openclaw/brave-plugin@${OPENCLAW_VERSION}" \
      "@openclaw/discord@${OPENCLAW_VERSION}" \
      "@openclaw/feishu@${OPENCLAW_VERSION}" \
      "@openclaw/perplexity-plugin@${OPENCLAW_VERSION}" \
      "@openclaw/slack@${OPENCLAW_VERSION}" && \
    rm -rf /tmp/openclaw-plugin-prefetch && \
    openclaw plugins install "npm:@openclaw/brave-plugin@${OPENCLAW_VERSION}" && \
    openclaw plugins install "npm:@openclaw/discord@${OPENCLAW_VERSION}" && \
    openclaw plugins install "npm:@openclaw/feishu@${OPENCLAW_VERSION}" && \
    openclaw plugins install "npm:@openclaw/perplexity-plugin@${OPENCLAW_VERSION}" && \
    openclaw plugins install "npm:@openclaw/slack@${OPENCLAW_VERSION}" && \
    find /tmp/openclaw-plugins/npm -type d \( \
      -name "*-darwin-*" -o -name "*-win32-*" \
      -o -name "*-linux-arm64" -o -name "*-linux-arm64-musl" \
      -o -name "*-linux-x64-musl" \
    \) -prune -exec rm -rf {} + && \
    python3 /tmp/bundle-plugins.py /tmp/openclaw-plugins/npm/projects /usr/local/share/npm-global/lib/node_modules/openclaw && \
    rm -rf /tmp/openclaw-plugins /tmp/bundle-plugins.py && \
    npm cache clean --force

# OpenClaw must find each of them as its own plugin and load it.
RUN export OPENCLAW_STATE_DIR=/tmp/openclaw-check && \
    plugins='["brave","discord","feishu","perplexity","slack"]' && \
    mkdir "${OPENCLAW_STATE_DIR}" && \
    jq -n --argjson ids "$plugins" \
      '{plugins: {allow: $ids, entries: ($ids | map({(.): {enabled: true}}) | add)}}' \
      > "${OPENCLAW_STATE_DIR}/openclaw.json" && \
    openclaw plugins inspect --all --runtime --json | jq -ce --argjson ids "$plugins" \
      '[.[].plugin | select(.id | IN($ids[])) | {id, origin, status, error}] | ., (length == ($ids | length) and all(.origin == "bundled" and .status == "loaded"))' && \
    rm -r "${OPENCLAW_STATE_DIR}"

# Seed OpenClaw personality files into the workspace skeleton.
RUN install -d -m 700 /home/vibe/.openclaw
COPY --chown=vibe:vibe agents/openclaw/personality/ /home/vibe/.openclaw/workspace/
COPY --chown=vibe:vibe skills/connected-services/ /home/vibe/.openclaw/skills/connected-services/

COPY --chown=vibe:vibe agents/openclaw/bootstrap/entrypoint.sh /usr/local/bin/entrypoint.sh

USER root
COPY --chown=vibe:vibe configs/builtin-skill-sync.sh /usr/local/share/cetirun/builtin-skill-sync.sh
RUN tdnf install -y tini && tdnf clean all && \
    test -x /usr/bin/tini
RUN result=0; /usr/bin/tini -s -g -- /bin/sh -c 'exit 37' || result=$?; test "$result" -eq 37
RUN chmod 755 /usr/local/share/cetirun/builtin-skill-sync.sh \
    /usr/local/bin/entrypoint.sh
USER vibe

# CetiRun's changes to the pinned OpenClaw package, after its last install:
# workload authentication for the platform MCP, and the texts and the key
# cooldown for a spent AI Gateway budget, complete bundled-skill paths,
# authorized loading of explicitly selected skills, and the owner's switches for
# the plugins that this image adds. Each refuses an OpenClaw source it does not
# know.
COPY --chown=vibe:vibe agents/openclaw/compat/ /tmp/cetirun-openclaw-compat/
RUN node /tmp/cetirun-openclaw-compat/apply-workload-mcp.mjs /usr/local/share/npm-global/lib/node_modules/openclaw && \
    node /tmp/cetirun-openclaw-compat/apply-gateway-budget.mjs /usr/local/share/npm-global/lib/node_modules/openclaw && \
    node /tmp/cetirun-openclaw-compat/apply-skill-paths.mjs /usr/local/share/npm-global/lib/node_modules/openclaw && \
    node /tmp/cetirun-openclaw-compat/apply-skill-activation.mjs /usr/local/share/npm-global/lib/node_modules/openclaw && \
    node /tmp/cetirun-openclaw-compat/apply-plugin-switches.mjs /usr/local/share/npm-global/lib/node_modules/openclaw && \
    rm -r /tmp/cetirun-openclaw-compat
COPY --chown=vibe:vibe configs/apply-memory-skills.py /tmp/apply-memory-skills.py
RUN python3 /tmp/apply-memory-skills.py --runtime openclaw --root /usr/local/share/npm-global/lib/node_modules/openclaw && rm /tmp/apply-memory-skills.py
# The CetiRun session log plugin, owned by root: the Agent cannot change it.
COPY agents/openclaw/plugins/cetirun-session-log/ /usr/local/lib/cetirun/openclaw-plugins/cetirun-session-log/

EXPOSE 18789 7681

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
