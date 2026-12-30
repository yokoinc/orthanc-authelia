#!/bin/sh
# =============================================================================
# Keeps an installation on the version GitHub has tested.
# =============================================================================
# For the machine's scheduler (DSM's Task Scheduler, cron), once a night, as
# the user who owns this directory. docs/EXPLOITATION.md, "Automatic updates".
#
# Once a commit of master has passed every test, on the published images, GitHub
# writes its hash in the branch `tested` (.github/workflows/tests.yml). This
# script brings the installation to that commit: files, image versions, restart,
# checks. When the checks fail, it goes back to the version that was running.
#
# It changes nothing, and says why, when a version has to be installed by hand:
#   - a change in a file that belongs to this installation (docker-compose.yml,
#     .env, orthanc.json, Authelia's configuration);
#   - another version of Orthanc, Authelia or a database: once they have
#     converted their data, going back is not always possible;
#   - VolView, whose image is built on this machine;
#   - a commit whose message has a line `Update-By-Hand: <what to do>`.
#
# Usage:
#   scripts/auto-update.sh           installs the tested version, if there is one
#   scripts/auto-update.sh --check   says what it would do, changes nothing
#
# Exit status: 1 when something needs attention, for the scheduler to send the
# output by e-mail; 0 otherwise. A version that cannot be installed is reported
# once, not every night.
#
# data/auto-update/ holds the history, and `skipped`: the version not to
# install. Remove that file to try the same version again.
# =============================================================================
set -u
umask 022
PATH=$PATH:/usr/local/bin    # DSM's scheduler starts with /usr/bin:/bin only
GIT_TERMINAL_PROMPT=0
export PATH GIT_TERMINAL_PROMPT

STATE=data/auto-update

say() { printf '%s\n' "$*"; }
short() { git rev-parse --short "$1"; }

# Every run ends here: one line in the history, and the status the scheduler
# looks at.
finish() { # status, sentence
    say "$2"
    [ -n "$CHECK" ] || printf '%s  %s\n' "$(date '+%Y-%m-%d %H:%M')" "$2" >> "$STATE/history"
    exit "$1"
}

changed() { ! git diff --quiet "$FROM" "$TO" -- "$@"; }
block() { BLOCKERS="$BLOCKERS  - $1
"; }
restart() { case " $SERVICES " in *" $1 "*) ;; *) SERVICES="$SERVICES $1" ;; esac; }

# The images of this repository that a version pins, one per line.
ours() { # commit
    git show "$1:docker-compose.yml.example" |
        sed -n 's|^ *image: *"\{0,1\}\(ghcr\.io/yokoinc/orthanc-[a-z-]*:[^" ]*\).*|\1|p'
}

# Is this image written as it is in one of the compose files here?
written() { # image
    cat docker-compose.yml docker-compose.override.yml 2>/dev/null | awk -v ref="$1" '
        /^[ \t]*image:/ { gsub(/["\047]/, "", $2); if ($2 == ref) found = 1 }
        END { exit !found }'
}

# What a template asks of an installation: without comments, without the
# versions of our own images (installed below), without those of images this
# installation does not run.
template() { # commit, file
    git show "$1:$2" 2>/dev/null | awk -v used="$USED" '
        /^[ \t]*(#|\/\/|$)/ || /IMAGE_VERSION/ { next }
        /^[ \t]*image:/ {
            name = $2; gsub(/"/, "", name); sub(/:[^:\/]*$/, "", name)
            if (name ~ /^ghcr\.io\/yokoinc\// || !index(used, " " name " ")) $0 = "image: " name
        }
        { sub(/[ \t]+#.*$/, ""); print }'
}

# Fills MOVES ("old>new" images), SERVICES (to restart) and BLOCKERS.
plan() {
    MOVES='' SERVICES='' BLOCKERS=''
    USED=" $(say "$IMAGES" | sed 's/:[^:/]*$//' | tr '\n' ' ')"
    for f in $(git diff --name-only "$FROM" "$TO" -- '*.example' ':(exclude)tools'); do
        [ "$(template "$FROM" "$f")" = "$(template "$TO" "$f")" ] ||
            block "$f changed, this installation's own copy may need it too:
      git diff $(short "$FROM") $(short "$TO") -- $f"
    done
    for_a_person=$(git log --format=%B%n "$FROM..$TO" | sed -n '/^[Uu]pdate-[Bb]y-[Hh]and:/,/^$/p')
    [ -z "$for_a_person" ] || block "$for_a_person"
    ! changed services/volview ||
        block "VolView changed: its image is built here (docker compose build volview)."

    services=$(docker compose config --services 2>/dev/null </dev/null)
    for new in $(ours "$TO"); do
        name=${new%:*}
        service=${name##*/orthanc-}
        old=$(ours "$FROM" | grep "^$name:" | head -n 1)
        now=$(say "$IMAGES" | grep "^$name:" | head -n 1)
        if [ -z "$now" ]; then
            ! say "$services" | grep -qx "$service" || block "$service does not run the published image here."
        elif [ "$now" != "$old" ] && [ "$now" != "$new" ]; then
            block "$service is at ${now##*:} here, ${old##*:} was expected."
        elif [ "$new" = "$old" ]; then
            continue
        elif ! written "$now"; then
            block "the version of $service is not written in docker-compose.yml."
        else
            MOVES="$MOVES $old>$new"
            restart "$service"
        fi
    done
    ! changed services/nginx/nginx.ssl.conf services/nginx/conf.d || restart nginx
    case $USED in *" ghcr.io/yokoinc/orthanc-ohif "*) ! changed services/ohif/config || restart ohif ;; esac
}

# Replaces one image, and the version the panel shows, in this installation's
# compose files. Written into the existing file: same owner, same rights.
pin() { # old image, new image
    for f in docker-compose.yml docker-compose.override.yml; do
        [ -f "$f" ] || continue
        awk -v old="$1" -v new="$2" '
            function put(a, b,    i) { i = index($0, a); $0 = substr($0, 1, i - 1) b substr($0, i + length(a)) }
            BEGIN { oldv = old; sub(/^.*:/, "", oldv); newv = new; sub(/^.*:/, "", newv) }
            /^[ \t]*image:/ { ref = $2; gsub(/["\047]/, "", ref); if (ref == old) put(old, new) }
            old ~ /auth-service:/ && /IMAGE_VERSION/ {
                v = $0; sub(/^.*IMAGE_VERSION[ \t]*[=:]/, "", v); sub(/[ \t]#.*/, "", v); gsub(/["\047 \t]/, "", v)
                if (v == oldv) put(oldv, newv)
            }
            { print }' "$f" > "$STATE/pinned" && cat "$STATE/pinned" > "$f" || return 1
        rm -f "$STATE/pinned"
    done
}

# With a limit, below too: a Docker that hangs must not leave the PACS half
# updated.
apply() { timeout 900 sh scripts/apply.sh "$@" </dev/null; }

# Puts the files now in place into service, and asks the stack for answers.
serve() { # commit before, commit now
    sync
    [ -n "$SERVICES" ] || return 0
    # nginx copies conf.d when its container is created: a file that has left
    # the repository would still be loaded.
    git diff --quiet --no-renames --diff-filter=D "$1" "$2" -- services/nginx/conf.d ||
        timeout 900 docker compose up -d --force-recreate --no-deps --no-build nginx </dev/null || return 1
    # shellcheck disable=SC2086  # one argument per service
    apply $SERVICES
}

install() {
    for m in $MOVES; do pin "${m%>*}" "${m#*>}" || return 1; done
    IMAGES=$(docker compose config --images </dev/null) || return 1
    for m in $MOVES; do say "$IMAGES" | grep -qxF "${m#*>}" || return 1; done
    serve "$FROM" "$TO"
}

restore() {
    for f in "$STATE"/before/*; do
        [ ! -f "$f" ] || cat "$f" > "${f##*/}" || return 1
    done
}

# Files first: a compose file must never name an image older than its nginx.
# They are put back once: whoever repairs them afterwards must not lose that.
go_back() {
    say "== Going back to $(short "$FROM") =="
    if [ -d "$STATE/before" ]; then
        restore && git reset -q --hard "$FROM" && rm -rf "$STATE/before" || return 1
    fi
    serve "$TO" "$FROM"
}

# Where this run is, for the next one if it is interrupted: written in one
# piece, and on the disk with all the rest before anything else moves.
note() { say "$*" > "$STATE/new" && mv "$STATE/new" "$STATE/installing" && sync; }
forget() { rm -f "$STATE/installing"; rm -rf "$STATE/before"; }

# In a function: the shell has read all of it before the first line runs, and
# this very file is among those an update replaces.
main() {
    CHECK=''
    case "${1:-}" in
        '') ;;
        --check) CHECK=yes ;;
        *) say "usage: scripts/auto-update.sh [--check]"; exit 2 ;;
    esac
    cd "$(dirname "$0")/.." || exit 2

    # First: what root would write here, the owner could not write any more.
    if [ ! -O .git ]; then
        say "NOT UPDATED: to be run by the user who owns $PWD, not by $(id -un)."; exit 1
    fi
    if [ -z "$CHECK" ]; then
        # chmod, not umask: on a Synology share, a new directory takes the
        # rights of its parent. The compose files are copied into this one.
        mkdir -p "$STATE" && chmod 700 "$STATE" 2>/dev/null
        if [ ! -w "$STATE" ]; then
            say "NOT UPDATED: $(id -un) cannot write in $PWD/$STATE."; exit 1
        fi
        if command -v flock >/dev/null 2>&1; then
            exec 9> "$STATE/lock"
            flock -n 9 || finish 1 "NOT UPDATED: another run is not over yet."
        fi
    fi

    [ "$(git symbolic-ref -q --short HEAD)" = master ] ||
        finish 1 "NOT UPDATED: this copy is not on the master branch."
    timeout 60 docker ps -q >/dev/null 2>&1 || finish 1 "NOT UPDATED: Docker does not answer $(id -un)."

    # A run that a power cut or a restart interrupted is finished first, unless
    # someone has been here since.
    RESUME='' PHASE=''
    if [ -f "$STATE/installing" ]; then
        read -r FROM TO PHASE < "$STATE/installing"
        here=$(git rev-parse HEAD)
        if [ "$here" = "$FROM" ] || { [ "$here" = "$TO" ] && [ -d "$STATE/before" ]; }; then
            RESUME=yes
        elif [ -z "$CHECK" ]; then
            forget
        fi
    fi
    if [ -n "$RESUME" ]; then
        [ -z "$CHECK" ] || finish 0 "The last update is not over: the next run finishes it."
        say "The last update is not over: finishing it."
        # git and the compose files too may have been cut short.
        find .git -name '*.lock' -exec rm -f {} +
        [ "$PHASE" = back ] || git reset -q --hard "$TO"
        docker compose config -q </dev/null 2>/dev/null || restore
    else
        [ -z "$(git status --porcelain --untracked-files=no)" ] ||
            finish 1 "NOT UPDATED: files that come from git were modified here (git status lists them)."
        FROM=$(git rev-parse HEAD)
        timeout 120 git fetch -q origin +refs/heads/master:refs/remotes/origin/master \
            +refs/heads/tested:refs/remotes/origin/tested </dev/null ||
            finish 1 "NOT UPDATED: GitHub does not answer, or has not marked any version as tested."
        TO=$(git show origin/tested:commit)
        git merge-base --is-ancestor "$TO" origin/master ||
            finish 1 "NOT UPDATED: the version marked as tested is not on GitHub's master branch."
        if git merge-base --is-ancestor "$TO" "$FROM"; then
            TO=$FROM    # nothing new, but are the images those of this version?
        elif ! git merge-base --is-ancestor "$FROM" "$TO"; then
            finish 1 "NOT UPDATED: this copy has commits that the tested version does not have."
        fi
    fi

    IMAGES=$(docker compose config --images 2>/dev/null </dev/null)
    [ -n "$IMAGES" ] || finish 1 "NOT UPDATED: docker compose refuses the configuration (docker compose config -q)."
    plan

    if [ -z "$RESUME" ]; then
        if [ "$FROM" != "$TO" ]; then
            say "== $(short "$FROM") -> $(short "$TO") =="
            git --no-pager log --format='  %s' "$FROM..$TO"
        elif [ -z "$BLOCKERS" ]; then
            finish 0 "Up to date ($(short "$TO"))."
        fi
        # `skipped`: that version, then why. The same reason is reported once.
        skipped=$(cat "$STATE/skipped" 2>/dev/null)
        if [ -n "$BLOCKERS" ]; then
            why="$TO
To be installed by hand:
${BLOCKERS%?}"
            say "$why" | tail -n +2
            [ "$why" != "$skipped" ] || finish 0 "Nothing done: $(short "$TO") is set aside."
            [ -n "$CHECK" ] || say "$why" > "$STATE/skipped"
            finish 1 "NOT UPDATED: $(short "$TO") has to be installed by hand."
        fi
        case $skipped in
            "$TO
It did not work"*)
                say "$skipped" | tail -n +2
                finish 0 "Nothing done: $(short "$TO") is set aside." ;;
        esac
        if [ -n "$CHECK" ]; then
            say "Would restart:${SERVICES:- nothing}"
            exit 0
        fi
    fi

    [ "$PHASE" = back ] || for m in $MOVES; do
        docker image inspect "${m#*>}" >/dev/null 2>&1 ||
            timeout 1800 docker pull -q "${m#*>}" >/dev/null </dev/null ||
            finish 1 "NOT UPDATED: ${m#*>} cannot be downloaded."
    done

    if [ -z "$RESUME" ]; then
        # A problem that was there before must not be blamed on the new version.
        if [ -n "$SERVICES" ] && ! apply --check > "$STATE/checks" 2>&1; then
            cat "$STATE/checks"
            finish 1 "NOT UPDATED: the installation already has a problem, shown above."
        fi
        forget
        (umask 077; mkdir "$STATE/before") || finish 1 "NOT UPDATED: cannot write in $STATE."
        for f in docker-compose.yml docker-compose.override.yml; do
            [ ! -f "$f" ] || { [ -w "$f" ] && cat "$f" > "$STATE/before/$f"; } ||
                finish 1 "NOT UPDATED: $(id -un) cannot write $f."
        done
        note "$FROM $TO" || finish 1 "NOT UPDATED: cannot write in $STATE."
    fi

    if [ "$PHASE" != back ]; then
        if ! git merge -q --ff-only "$TO"; then
            git reset -q --hard "$FROM"
            forget
            finish 1 "NOT UPDATED: git cannot move to $(short "$TO")."
        fi
        if install; then
            forget
            rm -f "$STATE/skipped"
            [ -n "$SERVICES" ] || finish 0 "UPDATED to $(short "$TO"): nothing to restart."
            finish 0 "UPDATED to $(short "$TO"): everything answers."
        fi
        printf '%s\nIt did not work here on %s.\n' "$TO" "$(date '+%Y-%m-%d')" > "$STATE/skipped"
        note "$FROM $TO" back
    fi
    if go_back; then
        forget
        finish 1 "NOT UPDATED: $(short "$TO") does not work here. Back on $(short "$FROM"), which answers."
    fi
    finish 1 "WARNING: $(short "$TO") does not work here, and $(short "$FROM") does not answer as it should either."
}

main "$@"
exit
