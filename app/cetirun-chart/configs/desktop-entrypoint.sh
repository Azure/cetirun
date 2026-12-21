#!/bin/bash
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

set -e

DISPLAY_NUM=${DISPLAY_NUM:-99}
SCREEN_RES=${SCREEN_RESOLUTION:-1920x1080x24}
VNC_PORT=${VNC_PORT:-5900}
NOVNC_PORT=${NOVNC_PORT:-6080}
DESKTOP_LOGGING=${DESKTOP_LOGGING:-false}
VNC_BIND_ARGS=
CHROME_BIND_ARGS=
NOVNC_LISTEN=${NOVNC_PORT}
if [ "${CETIRUN_INGRESS_MTLS:-}" = "true" ]; then
  VNC_PORT=5900
  NOVNC_PORT=6080
  VNC_BIND_ARGS="-listen 127.0.0.1 -localhost"
  NOVNC_LISTEN="127.0.0.1:6080"
  CHROME_BIND_ARGS="--remote-debugging-address=127.0.0.1"
fi

# Resolve log destinations based on DESKTOP_LOGGING flag.
if [ "${DESKTOP_LOGGING}" = "true" ]; then
  VNC_LOG=/dev/stderr
  VNC_LOG_MAXBYTES=0
  NOVNC_LOG_FLAG="--log-file /dev/stderr"
else
  VNC_LOG=/dev/null
  VNC_LOG_MAXBYTES=0
  NOVNC_LOG_FLAG=""
fi

# Resolve Chrome profile location. On NFS HOME mounts, keep Chromium's SQLite WAL
# profile databases and SingletonLock off NFS by placing them in the container's
# local tmp-desktop emptyDir with a bounded disk cache, while preserving HOME
# persistence on non-NFS block storage.
DESKTOP_HOME_DIR=${DESKTOP_HOME_DIR:-/home/vibe}
MOUNTINFO_PATH=${CETIRUN_MOUNTINFO_PATH:-/proc/self/mountinfo}
CHROME_USER_DATA_DIR="${DESKTOP_HOME_DIR%/}/.config/google-chrome/openclaw"
CHROME_CACHE_ARGS=
CHROME_ENV_LINE=

desktop_home_is_nfs() {
  if [ "${CETIRUN_DESKTOP_HOME_NFS:-}" = "true" ]; then
    return 0
  fi
  if [ "${CETIRUN_DESKTOP_HOME_NFS:-}" = "false" ]; then
    return 1
  fi
  [ -r "${MOUNTINFO_PATH}" ] || return 1
  local target="${CHROME_USER_DATA_DIR}"
  if command -v realpath >/dev/null 2>&1; then
    target=$(realpath -m "${target}" 2>/dev/null || printf '%s' "${target}")
  fi
  target="${target%/}"
  [ -n "${target}" ] || target="/"
  local fs_type
  fs_type=$(
    set -f
    best_len=0
    best_fs=""
    while IFS= read -r line; do
      # mountinfo: id parent major:minor root mount_point opts [optional...] - fstype source superopts
      set -- $line
      [ "$#" -ge 9 ] || continue
      mp="$5"
      mp="${mp//\\040/ }"
      mp="${mp//\\011/$'\t'}"
      mp="${mp//\\012/$'\n'}"
      mp="${mp//\\134/\\}"
      shift 6
      fstype=""
      while [ "$#" -gt 1 ]; do
        if [ "$1" = "-" ]; then
          fstype="$2"
          break
        fi
        shift
      done
      [ -n "${fstype}" ] || continue
      if [ "${mp}" = "/" ] || [ "${target}" = "${mp}" ] || [ "${target#"${mp}/"}" != "${target}" ]; then
        if [ "${#mp}" -ge "${best_len}" ]; then
          best_len="${#mp}"
          best_fs="${fstype}"
        fi
      fi
    done < "${MOUNTINFO_PATH}"
    printf '%s' "${best_fs}"
  )
  case "${fs_type}" in
    nfs|nfs4) return 0 ;;
    *) return 1 ;;
  esac
}

if desktop_home_is_nfs; then
  CHROME_SCRATCH_DIR=${CETIRUN_CHROME_SCRATCH_DIR:-/tmp}
  CHROME_USER_DATA_DIR="${CHROME_SCRATCH_DIR%/}/chrome-user-data"
  CHROME_CACHE_DIR="${CHROME_SCRATCH_DIR%/}/chrome-cache"
  CHROME_CONFIG_DIR="${CHROME_SCRATCH_DIR%/}/chrome-config"
  CHROME_CACHE_ARGS="--disk-cache-dir=${CHROME_CACHE_DIR} --disk-cache-size=67108864"
  CHROME_ENV_LINE="environment=XDG_CACHE_HOME=\"${CHROME_CACHE_DIR}\",XDG_CONFIG_HOME=\"${CHROME_CONFIG_DIR}\""
  rm -rf "${CHROME_USER_DATA_DIR}" "${CHROME_CACHE_DIR}" "${CHROME_CONFIG_DIR}"
  mkdir -p "${CHROME_USER_DATA_DIR}" "${CHROME_CACHE_DIR}" "${CHROME_CONFIG_DIR}"
  chmod 700 "${CHROME_USER_DATA_DIR}" "${CHROME_CACHE_DIR}" "${CHROME_CONFIG_DIR}"
fi

# noVNC ships without an index.html, so accessing the root URL returns a directory listing.
# /usr/share/novnc is owned by root and not writable at runtime, so we copy the files to
# /tmp/novnc/desktop/ (writable) and create a redirect index.html there.
# Placing files under /desktop/ lets websockify serve them at the /desktop path prefix
# that Istio routes to, so relative asset paths (./core/rfb.js) resolve correctly
# without any URI rewrite (same pattern as ttyd's --base-path /term).
# websockify is pointed at /tmp/novnc instead of /usr/share/novnc (see supervisord config below).
rm -rf /tmp/novnc
mkdir -p /tmp/novnc/desktop
cp -r /usr/share/novnc/* /tmp/novnc/desktop/
# Fix noVNC WebSocket path: default is 'websockify' → wss://host/websockify,
# which misses the /desktop/ VirtualService prefix route and hits the catch-all.
# We create a real index.html (not a symlink to vnc_auto.html) that redirects with
# the correct path param. Using a symlink would be dangerous: a redirected write
# (cat >) would follow the link and clobber vnc_auto.html. The URL ?path= overrides
# both the JS default and any stale localStorage value in the browser.
cat > /tmp/novnc/desktop/index.html << NOVNC_INDEX
<!DOCTYPE html>
<html>
<head><meta http-equiv="refresh" content="0;url=vnc_auto.html?autoconnect=true&amp;resize=scale&amp;path=${NOVNC_PATH_PREFIX}websockify"></head>
<body></body>
</html>
NOVNC_INDEX

cat > /tmp/supervisord.conf << EOF
[unix_http_server]
file=/tmp/supervisor.sock

[supervisorctl]
serverurl=unix:///tmp/supervisor.sock

[rpcinterface:supervisor]
supervisor.rpcinterface_factory=supervisor.rpcinterface:make_main_rpcinterface

[supervisord]
nodaemon=true
logfile=/dev/null
logfile_maxbytes=0
pidfile=/tmp/supervisord.pid
environment=DISPLAY=":${DISPLAY_NUM}",DBUS_SESSION_BUS_ADDRESS="unix:path=/tmp/dbus-session-bus",DBUS_SYSTEM_BUS_ADDRESS="unix:path=/tmp/dbus-session-bus"

[program:dbus]
command=dbus-daemon --session --nofork --address=unix:path=/tmp/dbus-session-bus
priority=5
autorestart=true
stdout_logfile=/dev/null
stderr_logfile=/dev/null

[program:xvfb]
command=Xvfb :${DISPLAY_NUM} -screen 0 ${SCREEN_RES} -ac +extension GLX +render -noreset
priority=10
autorestart=true
stdout_logfile=/dev/null
stderr_logfile=/dev/null

[program:fluxbox]
command=fluxbox
priority=20
autorestart=true
startretries=10
stdout_logfile=/dev/null
stderr_logfile=/dev/null

[program:x11vnc]
command=x11vnc -display :${DISPLAY_NUM} -forever -shared ${VNC_BIND_ARGS} -rfbport ${VNC_PORT} -nopw -xkb -noxrecord -noxfixes -threads
priority=20
autorestart=true
startretries=10
stdout_logfile=${VNC_LOG}
stdout_logfile_maxbytes=${VNC_LOG_MAXBYTES}
stderr_logfile=${VNC_LOG}
stderr_logfile_maxbytes=${VNC_LOG_MAXBYTES}

[program:novnc]
command=websockify ${NOVNC_LOG_FLAG} --web /tmp/novnc ${NOVNC_LISTEN} localhost:${VNC_PORT}
priority=30
autorestart=true
stdout_logfile=${VNC_LOG}
stdout_logfile_maxbytes=${VNC_LOG_MAXBYTES}
stderr_logfile=${VNC_LOG}
stderr_logfile_maxbytes=${VNC_LOG_MAXBYTES}

[program:chrome]
command=google-chrome --no-sandbox --disable-gpu --no-first-run --disable-dev-shm-usage --start-maximized --remote-debugging-port=18800 ${CHROME_BIND_ARGS} --no-zygote --disable-sync --user-data-dir=${CHROME_USER_DATA_DIR} ${CHROME_CACHE_ARGS}
${CHROME_ENV_LINE}
priority=35
autorestart=true
startretries=5
startsecs=3
stdout_logfile=/dev/null
stderr_logfile=/dev/stderr
stderr_logfile_maxbytes=0
EOF

exec supervisord -n -c /tmp/supervisord.conf
