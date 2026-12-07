#!/usr/bin/env bash
# Deploy the interface onto the satellite.
#
# The dashboard's UI lives in a separate repository, cubesat-groundstation, and
# arrives here as a **built artefact** rather than as source: building React on
# a Pi 4 costs minutes and a node_modules tree on the SD card to produce a few
# megabytes of static files. So it is built on a laptop and only `dist/` travels.
#
# Two ways to get that artefact, chosen by the first argument:
#
#   ./scripts/deploy-dashboard.sh v1.2.0 mik@cubesat      # a groundstation release
#   ./scripts/deploy-dashboard.sh latest mik@cubesat      # the newest release
#   ./scripts/deploy-dashboard.sh ../cubesat-groundstation mik@cubesat   # build here
#
# A release is the ordinary way since 2026-12-06: groundstation's CI builds it
# with PUBLIC_SOURCE=live and attaches dashboard-live.tar.gz, so deploying
# needs curl and nothing else — no Node, no checkout, no particular laptop, and
# the version on the satellite is a tag rather than whatever was in a working
# tree. Building from a checkout stays for trying out something unreleased.
#
# PUBLIC_SOURCE=live is what makes the bundle talk to this satellite: the source
# is swapped by a bundler alias, and the other half of that swap is the recorded
# mission the public demo replays.
set -euo pipefail

SOURCE="${1:?usage: $0 <vX.Y.Z|latest|path-to-cubesat-groundstation> [user@host]}"
TARGET="${2:-mik@cubesat}"
RELEASES="https://github.com/miksrv/cubesat-groundstation/releases"
ASSET="dashboard-live.tar.gz"

# Must match CUBESAT_DASHBOARD_ROOT in src/cubesat/common/config.py, which
# defaults to CUBESAT_DATA_DIR/dashboard. systemd-tmpfiles creates it at boot
# from config/tmpfiles.d/cubesat.conf — deliberately not from a unit's
# StateDirectory, which would re-chown the tree to whichever unit restarted
# last; this script only fills it.
REMOTE_ROOT="/var/lib/cubesat/dashboard"

if [[ "${SOURCE}" == latest || "${SOURCE}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    if [[ "${SOURCE}" == latest ]]; then
        URL="${RELEASES}/latest/download/${ASSET}"
    else
        URL="${RELEASES}/download/${SOURCE}/${ASSET}"
    fi
    DIST="$(mktemp -d)"
    trap 'rm -rf "${DIST}"' EXIT
    echo "==> Downloading ${URL}"
    curl --fail --location --silent --show-error "${URL}" | tar -xz -C "${DIST}"
    [ -f "${DIST}/index.html" ] || { echo "${ASSET} has no index.html at its root" >&2; exit 1; }
else
    CLIENT="${SOURCE%/}/client"
    [ -d "${CLIENT}" ] || { echo "no client/ under ${SOURCE}" >&2; exit 1; }
    echo "==> Building the interface (PUBLIC_SOURCE=live)"
    ( cd "${CLIENT}" && PUBLIC_SOURCE=live yarn build )
    DIST="${CLIENT}/dist"
fi

echo "==> Copying to ${TARGET}:${REMOTE_ROOT}"
# --delete so a rebuild does not leave the previous build's content-hashed
# assets behind for ever; index.html is what points at the new hashes, and the
# old files are unreachable the moment it is replaced.
#
# --no-perms and --omit-dir-times, because the tree is not the operator's: the
# directories are cubesat:cubesat with the setgid bit (tmpfiles.d), and the
# operator writes into them only through the group. -a alone would try to stamp
# dist/'s 755 onto the root (dropping the setgid bit that makes the next deploy
# possible) and to touch directory mtimes it does not own, and rsync then exits
# 23 with every file delivered — a failure that is not one (2026-09-01).
rsync -rl --no-perms --omit-dir-times --delete "${DIST}/" "${TARGET}:${REMOTE_ROOT}/"

echo
echo "Deployed. The service picks it up with no restart — it reads from disk per"
echo "request. It runs in profiles whose 'dashboard' is true: GROUND."
