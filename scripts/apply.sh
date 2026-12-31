#!/bin/sh
# =============================================================================
# Applies a change to the stack, with nothing to remember.
# =============================================================================
# Rationale: on this installation, three distinct outages had the same
# cause -- a change written but never put into service, or only half put
# into service.
#
#   1. Authelia had been running for 5 days on a configuration 3 days old:
#      it only re-reads configuration.yml at startup. Result: everything
#      answered 401, login page included, for 3 days.
#
#   2. nginx.ssl.conf is a TEMPLATE, rendered when the container starts.
#      Editing it changes nothing until nginx has restarted.
#
#   3. nginx resolves its upstreams ONCE, at startup. Recreating a
#      container gives it a new address; nginx keeps hitting the old one.
#      On 2026-08-25, authelia and auth-service swapped theirs and nginx
#      sent authentication to the admin panel. No more menu, no more
#      session, no error visible on the user side.
#
# This script wraps the only correct sequence. Use it instead of calling
# docker-compose by hand.
#
# Usage:
#   scripts/apply.sh                 recreates what changed, then refreshes nginx
#   scripts/apply.sh authelia        same, limited to one service
#   scripts/apply.sh ohif orthanc    same, several services
#   scripts/apply.sh --check         only the checks, touches nothing
#
# --no-build is always passed: auth-service carries `pull_policy: build` and
# would otherwise be rebuilt from the local sources, replacing the image in
# service with a never-tested version. To rebuild on purpose, use an explicit
# `docker build`, not this script.
# =============================================================================
set -eu
PATH=/usr/local/bin:$PATH
cd "$(dirname "$0")/.."

# Git Bash, on Windows, turns /config/... into C:/Program Files/Git/config/...
# before docker sees it: Authelia's configuration was declared invalid, and
# nothing was ever applied.
WINDOWS=''
case $(uname -s) in MINGW* | MSYS*) WINDOWS=1; export MSYS_NO_PATHCONV=1 ;; esac

# ---------------------------------------------------------------------------
# Safeguard: never (re)start Authelia on an invalid configuration
# ---------------------------------------------------------------------------
# Authelia only checks configuration.yml AT STARTUP. On 2026-09-13, the
# configuration in service no longer passed its own validation -- asset_path
# pointed to /config/assets, a directory gone since -- while Authelia had
# been running unperturbed for two weeks. The next restart, through this
# script or a NAS reboot, would have cut every connection to the PACS.
#
# So validation happens BEFORE touching anything, on every run: one second, and
# the file read is the one on disk (mounted directory), not the one Authelia
# loaded at startup.
if docker ps --format '{{.Names}}' | grep -qx orthanc-authelia; then
    echo "== Validating the Authelia configuration =="
    if ! validation=$(docker exec orthanc-authelia authelia validate-config --config /config/configuration.yml 2>&1); then
        # The only error lines: Authelia mixes its usage help in, in an order
        # that varies (standard output and error interleaved).
        echo "$validation" | grep -E '^[[:space:]]+- ' | sed 's/^[[:space:]]*/   /'
        echo "FAILED: invalid Authelia configuration -- nothing was applied."
        exit 1
    fi
    echo "   configuration valid"
fi

if [ "${1:-}" != --check ]; then

# `docker compose` (v2, a docker plugin) on current installs; the standalone
# `docker-compose` where only that exists (older DSM). The script used to call
# docker-compose only, which a recent Docker Desktop or WSL does not ship.
if docker compose version >/dev/null 2>&1; then
    compose() { docker compose "$@"; }
else
    compose() { docker-compose "$@"; }
fi

echo "== Applying changes =="
if [ $# -gt 0 ]; then
    echo "   target services: $*"
    compose up -d --no-deps --no-build "$@"
else
    echo "   all services"
    compose up -d --no-build
fi

# ---------------------------------------------------------------------------
# File mounts: detecting detachment
# ---------------------------------------------------------------------------
# Several files are mounted into containers as FILE mounts: .env into
# auth-service (not a directory: mounting the root would give a web-facing
# service write access to docker-compose.yml and to the scripts), the nginx
# template, OHIF's app-config.js, orthanc.json. A file mount follows the
# INODE, not the path.
#
# Consequence: any tool that writes by atomic replacement -- `sed -i`, git,
# most editors -- creates a new file and renames it over the old one. The
# inode changes, the container stays attached to the old one, now orphaned. It
# then reads a frozen version indefinitely, and its own writes go nowhere
# WHILE BELIEVING THEY SUCCEED.
#
# Found on 2026-08-27 for .env: after the secrets rotation (done with
# `sed -i`), the panel was still reading the old values, the ones that had
# leaked. Found again on 2026-09-14 for app-config.js and the nginx template:
# OHIF had been serving its 29 August configuration for two weeks, and a
# restarted nginx would have rendered a stale template. Only .env was checked.
#
# `sed -i` cannot be forbidden to everyone. It can be detected -- on every
# file mount of every running container of the stack.
#
# Prints "container service destination host-inode container-inode" per
# detached mount. The prefix is a parameter so the check can be tested on a
# throwaway container. Nothing to look for on Windows: Docker Desktop follows
# the path, and the numbers never match there.
detached_mounts() {
    [ -z "$WINDOWS" ] || return 0
    prefix=$1
    for c in $(docker ps --format '{{.Names}}' | grep "^$prefix"); do
        service=$(docker inspect "$c" --format '{{index .Config.Labels "com.docker.compose.service"}}' 2>/dev/null)
        docker inspect "$c" --format '{{range .Mounts}}{{if eq .Type "bind"}}{{.Source}}|{{.Destination}}{{println}}{{end}}{{end}}' 2>/dev/null |
        while IFS='|' read -r source dest; do
            [ -f "$source" ] || continue
            host_inode=$(stat -c %i "$source" 2>/dev/null || echo "?")
            cont_inode=$(docker exec "$c" stat -c %i "$dest" 2>/dev/null || echo "?")
            if [ "$host_inode" != "?" ] && [ "$cont_inode" != "?" ] && [ "$host_inode" != "$cont_inode" ]; then
                echo "$c ${service:-?} $dest $host_inode $cont_inode"
            fi
        done
    done
}

DETACHED=$(detached_mounts orthanc-)
if [ -n "$DETACHED" ]; then
    echo "== File mount(s) detached from their container =="
    echo "$DETACHED" | while read -r c service dest host_inode cont_inode; do
        echo "   $c: $dest (inode $cont_inode, file on disk is now $host_inode)"
    done
    echo "   The container was reading a ghost file. Recreating:"
    for service in $(echo "$DETACHED" | awk '$2 != "?" {print $2}' | sort -u); do
        echo "   - $service"
        compose up -d --force-recreate --no-deps --no-build "$service" >/dev/null
    done
    sleep 4
    STILL=$(detached_mounts orthanc-)
    if [ -n "$STILL" ]; then
        echo "   STILL DETACHED after recreation:"
        echo "$STILL" | sed 's/^/     /'
        MOUNT_FAILURES=1
    fi
fi

# Authelia reads configuration.yml only when it starts. If the file changed
# since -- public address or session durations changed from the panel -- it is
# restarted here; the file was validated above, so it will start. Compared
# inside the container: the configuration directory is not readable by the
# NAS user.
if docker ps --format '{{.Names}}' | grep -qx orthanc-authelia \
   && [ -n "$(docker exec orthanc-authelia sh -c 'find /config/configuration.yml -newer /proc/1' 2>/dev/null)" ]; then
    echo "== Authelia configuration changed since Authelia started: restarting it =="
    docker restart orthanc-authelia >/dev/null
    for _ in $(seq 30); do
        [ "$(docker inspect -f '{{.State.Health.Status}}' orthanc-authelia 2>/dev/null)" = healthy ] && break
        sleep 2
    done
fi

# OHIF hands out a compressed copy of app-config.js, made when it starts. An edit
# in place, or any change on Windows, detaches nothing and leaves the old copy.
if docker exec orthanc-ohif sh -c 'cd /usr/share/nginx/html/ohif && [ -f app-config.js.gz ] &&
       ! zcat app-config.js.gz | cmp -s - app-config.js' 2>/dev/null; then
    echo "== OHIF configuration changed since OHIF started: restarting it =="
    docker restart orthanc-ohif >/dev/null
fi

# nginx asks auth-service about every share link and every admin page: it comes
# back once auth-service answers, a few seconds after it was recreated.
for _ in $(seq 30); do
    docker exec orthanc-auth-service python -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)" \
        >/dev/null 2>&1 && break
    sleep 2
done

# Always, unconditionally. Restarting nginx costs two seconds, forgetting to do
# it costs a silent authentication outage.
echo "== Refreshing the addresses seen by nginx =="
SINCE=$(date +%s)    # what it logged until now is about the previous containers
docker restart orthanc-nginx >/dev/null
sleep 6

else    # the last minute, or since nginx started if that is more recent
    SINCE=$(docker ps --filter name=orthanc-nginx --format '{{.Status}}' |
            sed -n 's/^Up \([0-9]*\) seconds (healthy)$/\1s/p')
    SINCE=${SINCE:-60s}
fi

echo "== Verification =="
docker ps --filter name=orthanc- --format '   {{.Names}} | {{.Status}}'

# The domain is read from .env, never hard-coded. nginx rewrites Host to DOMAIN
# and Authelia refuses anything that does not match its cookie domain: testing
# with a stale domain returns 403s that look like an outage, or worse,
# reassuring 200s on the wrong target. The panel can change the domain (Session
# tab, it covers .env and configuration.yml), so this value moves without
# warning.
DOMAINE=$(grep -E '^DOMAIN=' .env 2>/dev/null | cut -d= -f2- | tr -d '\r')
ECHECS=${MOUNT_FAILURES:-0}
# The port the stack publishes (HTTPS_PORT in .env, 30443 when absent).
PORT_HTTPS=$(grep -E '^HTTPS_PORT=' .env 2>/dev/null | cut -d= -f2- | tr -d ' \t\r')
PORT_HTTPS=${PORT_HTTPS:-30443}

if [ -z "$DOMAINE" ]; then
    echo "   DOMAIN not found in .env -- route check skipped."
    ECHECS=$((ECHECS + 1))
else
    echo "   --- routes (domain: $DOMAINE) ---"
    # Each route carries the code EXPECTED from it, and the two are compared.
    #
    # The script used to merely print the codes and then an "expected: ..."
    # line, without ever comparing the two, and always exited successfully. An
    # /auth/ at 502 was shown next to "expected 200" and the deployment looked
    # successful -- you had to read it yourself, every time.
    #
    # The first four are answered by Authelia. The last two go further: OHIF's
    # own file, and a false share link, which auth-service has to refuse.
    for paire in "/auth/:200" "/api/state:200" "/ui/app/:302" "/ohif/:302" \
                 "/ohif/app-config.js:200" "/dicom-web/studies?token=check:403"; do
        route=${paire%:*}
        attendu=${paire##*:}
        code=$(curl -sk -o /dev/null -w '%{http_code}' -H "Host: $DOMAINE" \
               "https://localhost:${PORT_HTTPS}$route" 2>/dev/null || true)
        if [ "$code" = "$attendu" ]; then
            printf '   %-30s %s\n' "$route" "$code"
        else
            printf '   %-30s %s   <-- EXPECTED %s\n' "$route" "$code" "$attendu"
            ECHECS=$((ECHECS + 1))
        fi
    done
fi

echo "   --- secrets ---"
# Authelia does NO interpolation in its YAML: its configuration literally
# carries `secret: ${AUTHELIA_SESSION_SECRET}`, and it is the AUTHELIA_*
# environment variables that override it. If one disappears from .env, Authelia
# does not complain -- it takes the string "${AUTHELIA_SESSION_SECRET}" as is,
# as its session secret. And that string is published in the repository: every
# session would become forgeable, without the slightest message.
MANQUANTS=0
for v in AUTHELIA_SESSION_SECRET AUTHELIA_STORAGE_ENCRYPTION_KEY AUTHELIA_JWT_SECRET AUTH_PASSWORD; do
    val=$(grep -E "^${v}=" .env 2>/dev/null | cut -d= -f2- | tr -d '\r')
    if [ -z "$val" ]; then
        echo "   $v: MISSING from .env"
        MANQUANTS=$((MANQUANTS + 1))
    elif [ "${val#*\$\{}" != "$val" ]; then
        echo "   $v: contains an unsubstituted placeholder -- $val"
        MANQUANTS=$((MANQUANTS + 1))
    elif [ ${#val} -lt 16 ]; then
        echo "   $v: suspiciously short (${#val} characters)"
        MANQUANTS=$((MANQUANTS + 1))
    fi
done
if [ "$MANQUANTS" -eq 0 ]; then
    echo "   4 secrets present and substituted"
else
    ECHECS=$((ECHECS + MANQUANTS))
fi

echo "   --- nginx errors since it restarted (--check: over the last minute) ---"
# The pattern only looked for "Connection refused". Yet the outage met on
# 2026-08-29 -- Authelia refusing to start -- made nginx write "host not found
# in upstream", which this filter did not see: it showed 0 and announced
# well-resolved upstreams while the stack was down.
MOTIFS='Connection refused|host not found in upstream|no live upstreams|upstream timed out|\[emerg\]|\[alert\]'
ERREURS=$(docker logs --since "$SINCE" orthanc-nginx 2>&1 | grep -cE "$MOTIFS" || true)
echo "   $ERREURS"
if [ "$ERREURS" -gt 0 ]; then
    echo "   ^ unreachable upstream or rejected configuration -- excerpt:"
    docker logs --since "$SINCE" orthanc-nginx 2>&1 | grep -E "$MOTIFS" | tail -3 | sed 's/^/     /'
    ECHECS=$((ECHECS + 1))
else
    echo "   (0 = no unreachable upstream, no configuration error)"
fi

# nginx looks its upstreams up when it starts. With one of them stopped since,
# OHIF for instance, it still runs, and would not come back.
if ! essai=$(docker exec orthanc-nginx nginx -t 2>&1); then
    echo "   nginx would not start again: $(echo "$essai" | grep -m 1 emerg || echo "$essai" | tail -n 1)"
    ECHECS=$((ECHECS + 1))
fi

echo
if [ "$ECHECS" -eq 0 ]; then
    echo "== Deployment verified: everything as expected =="
    exit 0
fi
echo "== WARNING: $ECHECS check(s) failed, see above =="
echo "   The stack may be running anyway, but it does not respond as"
echo "   expected. Do not consider this deployment successful."
exit 1
