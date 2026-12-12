#!/bin/sh
# Check that TAG is a release tag, else exit with an error: only release tags
# are to be pushed, so the release workflow fails on any other instead of
# ignoring it. `make release` runs this on the tag it creates, before pushing.
#
# usage: .github/scripts/check-release-tag.sh TAG
#
# A release tag
#   - is named vX.Y.Z, for the version in pyproject.toml at the tag
#   - is annotated and signed with ssh by a key in .github/allowed_signers, as
#     of origin/main, so a key added on a branch can't sign a release
#   - points to a commit on origin/main
#   - is newer than every other release tag
#   - has a message, whose first line is the title of the release
#
# Needs origin/main and all the tags fetched, and uv. Prints version=X.Y.Z and
# title=TITLE, for $GITHUB_OUTPUT.

set -eu

tag=${1:?usage: $0 TAG}
fail() {
    echo "error: tag $tag: $*" >&2
    exit 1
}

release_re='v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
echo "$tag" | grep -Eqx "$release_re" || fail "not named vX.Y.Z, like release tags"
version=${tag#v}

# `uv run python`, because macOS's python3 may predate tomllib
pyproject_version=$(git show "$tag:pyproject.toml" |
    uv run --quiet --no-project --python '>=3.11' python -c \
        'import sys, tomllib; print(tomllib.load(sys.stdin.buffer)["project"]["version"])')
[ "$pyproject_version" = "$version" ] ||
    fail "the version in pyproject.toml at the tag is $pyproject_version"

[ "$(git cat-file -t "refs/tags/$tag")" = tag ] ||
    fail "a lightweight tag: release tags are annotated and signed (git tag -s)"
git cat-file tag "$tag" | grep -qx -- '-----BEGIN SSH SIGNATURE-----' ||
    fail "not signed with ssh"
signers=$(mktemp)
trap 'rm -f "$signers"' EXIT
git show origin/main:.github/allowed_signers > "$signers" ||
    fail "can't read .github/allowed_signers on origin/main"
git -c gpg.ssh.allowedSignersFile="$signers" verify-tag "$tag" ||
    fail "not signed by a key in .github/allowed_signers on origin/main"

git merge-base --is-ancestor "$tag^{commit}" origin/main ||
    fail "points to a commit that isn't on origin/main"

by_version() { sort -t. -k1,1n -k2,2n -k3,3n; }
latest=$(git tag -l | grep -Ex "$release_re" | grep -Fvx "$tag" | sed 's/^v//' | by_version | tail -n 1)
if [ -n "$latest" ]; then
    newest=$(printf '%s\n%s\n' "$latest" "$version" | by_version | tail -n 1)
    if [ "$latest" = "$version" ] || [ "$newest" != "$version" ]; then
        fail "not newer than the latest release, v$latest"
    fi
fi

title=$(git tag -l --format='%(contents:subject)' "$tag")
[ -n "$title" ] || fail "no message: its first line is the title of the release"
[ "$title" != "$tag" ] && [ "$title" != "$version" ] ||
    fail "the message is just the version: its first line is the title of the release"

echo "version=$version"
echo "title=$title"
