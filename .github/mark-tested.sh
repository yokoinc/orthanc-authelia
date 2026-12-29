#!/bin/sh
# Marks the current commit as tested: its hash goes in the file `commit` of the
# branch `tested`, where scripts/auto-update.sh reads it on each installation.
#
# That branch holds this one file and nothing else. A branch following master
# would say the same, but GitHub refuses commits that change .github/workflows
# from the token it gives to a workflow.
set -eu

on_master() { git merge-base --is-ancestor "$1" origin/master; }

version() { # commit, image
    git show "$1:docker-compose.yml.example" |
        grep -o "ghcr\.io/yokoinc/orthanc-$2:[^[:space:]]*" | head -n 1
}

# A version is built once. Code that changes under the same version is in no
# published image, and nginx's files, which come with git, may need it.
published() { # image, the files it is built from
    image=$1
    shift
    if [ "$(version "$marked" "$image")" = "$(version HEAD "$image")" ] &&
        ! git diff --quiet "$marked" HEAD -- "$@"; then
        echo "::error::New code in $image, under a version already published: give it a new one in docker-compose.yml.example."
        exit 1
    fi
}

# As they are now: another run may have ended, or master may have been rewritten
# while the tests were running.
git fetch -q origin '+refs/heads/*:refs/remotes/origin/*'
if ! on_master HEAD; then
    echo "This commit is no longer on master."
    exit 0
fi
if previous=$(git rev-parse -q --verify refs/remotes/origin/tested); then
    marked=$(git show "$previous:commit")
    if on_master "$marked" && git merge-base --is-ancestor HEAD "$marked"; then
        echo "This commit, or a later one, is already marked."
        exit 0
    fi
    code=services/auth-service/sources
    published auth-service $code ":(exclude)$code/tests" ":(exclude)$code/requirements-dev.txt"
    published nginx services/nginx \
        ':(exclude)services/nginx/nginx.ssl.conf' ':(exclude)services/nginx/conf.d'
    published ohif services/ohif/docker
fi
blob=$(git rev-parse HEAD | git hash-object -w --stdin)
tree=$(printf '100644 blob %s\tcommit\n' "$blob" | git mktree)
mark=$(git -c user.name="github-actions[bot]" \
           -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
           commit-tree "$tree" ${previous:+-p "$previous"} -m "$(git log -1 --format='%h %s')")
git push -q origin "$mark:refs/heads/tested"
echo "Marked as tested: $(git log -1 --format='%h %s')"
