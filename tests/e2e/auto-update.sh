#!/bin/bash
# =============================================================================
# The automatic update, on a real stack
# =============================================================================
# Called by run.sh, on its throwaway clone. GitHub is played by a bare
# repository on this machine, the next two versions of auth-service by two
# images made from the one in service: the same one, and one that stops as soon
# as it starts.
# =============================================================================
set -euo pipefail
cd "$(dirname "$0")/../.."
export GIT_AUTHOR_NAME=e2e GIT_AUTHOR_EMAIL=e2e@example.org
export GIT_COMMITTER_NAME=e2e GIT_COMMITTER_EMAIL=e2e@example.org

image=$(docker compose config --images | grep '/orthanc-auth-service:')
name=${image%:*}
docker tag "$image" "$name:e2e-works"
stopped=$(docker create "$image")
docker commit --change 'ENTRYPOINT ["false"]' "$stopped" "$name:e2e-stops" >/dev/null
docker rm "$stopped" >/dev/null

# A history of its own: GitHub's checkout only brings the last commit.
github=$(mktemp -d)
developer=$(mktemp -d)
output=$(mktemp)
git init -q --bare -b master "$github"
git checkout -q --orphan e2e
git commit -q -m "the version installed"
git branch -M master
git remote set-url origin "$github"
git push -q origin master
git clone -q "$github" "$developer"

publish() { # auth-service version
    (
        cd "$developer"
        sed -i "s#$name:[^ ]*#$name:$1#; s#IMAGE_VERSION=.*#IMAGE_VERSION=$1#" docker-compose.yml.example
        git commit -q -a -m "auth-service $1"
        git push -q origin master
        sh .github/mark-tested.sh
    )
}
in_service() { # auth-service version
    [ "$(docker inspect -f '{{.Config.Image}}' orthanc-auth-service)" = "$name:$1" ]
    [ "$(docker exec orthanc-auth-service printenv IMAGE_VERSION)" = "$1" ]
}

echo "--- a version that works is installed"
publish e2e-works
sh scripts/auto-update.sh
in_service e2e-works

echo "--- a version that does not start is taken back"
publish e2e-stops
if sh scripts/auto-update.sh > "$output"; then
    cat "$output"
    echo "auto-update.sh accepted a version that does not start." >&2
    exit 1
fi
cat "$output"
grep -q "which answers" "$output"
in_service e2e-works

echo "--- and is not tried again the next night"
sh scripts/auto-update.sh > "$output"
cat "$output"
grep -q "set aside" "$output"
in_service e2e-works
