#!/usr/bin/env bash
set -euo pipefail

CHANGELOG="CHANGELOG.md"
VERSION="${1:-}"

usage() {
  echo "Usage: $0 <version-tag>"
  echo "Example: $0 v1.3.0"
  exit 1
}

[[ -n "$VERSION" ]] || usage
[[ -f "$CHANGELOG" ]] || { echo "Missing file: $CHANGELOG" >&2; exit 1; }

command -v git >/dev/null 2>&1 || { echo "Missing command: git" >&2; exit 1; }
command -v gh >/dev/null 2>&1 || { echo "Missing command: gh" >&2; exit 1; }
command -v awk >/dev/null 2>&1 || { echo "Missing command: awk" >&2; exit 1; }
command -v sed >/dev/null 2>&1 || { echo "Missing command: sed" >&2; exit 1; }
command -v mktemp >/dev/null 2>&1 || { echo "Missing command: mktemp" >&2; exit 1; }

git rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
  echo "Not inside a git repository." >&2
  exit 1
}

git check-ref-format "refs/tags/$VERSION" && [[ "$VERSION" == v* ]] || {
  echo "Invalid release tag: $VERSION" >&2
  exit 2
}
current_branch="$(git branch --show-current)"
[[ -n "$current_branch" ]] || { echo "Check out the release branch first." >&2; exit 1; }
head="$(git rev-parse HEAD)"
release_subject="chore(release): prepare $VERSION"

if ! git diff --quiet -- . ':(exclude)CHANGELOG.md' ||
   ! git diff --cached --quiet -- . ':(exclude)CHANGELOG.md'; then
  echo "Clear unrelated working tree and index changes before starting or resuming a release." >&2
  exit 1
fi

scratch="$(mktemp -d)"
pending_changelog=""
trap 'rm -rf -- "$scratch"; if [[ -n "$pending_changelog" ]]; then rm -f -- "$pending_changelog"; fi' EXIT
notes="$scratch/notes"
extract_notes() {
  awk -v tag="$VERSION" '
    $0 == "## " tag { in_section=1; next }
    in_section && /^## / { exit }
    in_section { print }
  ' "$1" > "$notes"
  grep -q '[^[:space:]]' "$notes"
}

has_tag=0
if git show-ref --verify --quiet "refs/tags/$VERSION"; then
  has_tag=1
  tag_commit="$(git rev-parse --verify "refs/tags/$VERSION^{commit}")"
  if [[ "$tag_commit" != "$head" ]]; then
    echo "Check out the release commit for $VERSION on its branch before resuming." >&2
    exit 1
  fi
fi

resume=0
if [[ "$has_tag" -eq 1 || "$(git log -1 --format=%s)" == "$release_subject" ]]; then
  if [[ "$(git log -1 --format=%s)" != "$release_subject" ]] ||
     ! git diff --quiet || ! git diff --cached --quiet || ! extract_notes "$CHANGELOG"; then
    echo "Cannot confirm a clean release commit and notes for $VERSION." >&2
    exit 1
  fi
  resume=1
  echo "Resume release $VERSION from the existing commit."
else
  git show "HEAD:$CHANGELOG" > "$scratch/old"
  if extract_notes "$scratch/old"; then
    echo "Changelog already contains notes for $VERSION outside its release commit." >&2
    exit 1
  fi
  LAST_TAG="$(git describe --tags --abbrev=0 2>/dev/null || true)"
  [[ -n "$LAST_TAG" ]] || { echo "No previous tag found." >&2; exit 1; }
  COMMITS="$(git log --pretty=format:'%s' "${LAST_TAG}..HEAD")"
  [[ -n "$COMMITS" ]] || { echo "No commits found since $LAST_TAG." >&2; exit 1; }
  tmp_added="$scratch/added"
  tmp_changed="$scratch/changed"
  tmp_fixed="$scratch/fixed"
  tmp_other="$scratch/other"
  tmp_block="$scratch/block"
  tmp_changelog="$scratch/changelog"
  while IFS= read -r subject; do
    [[ -z "$subject" ]] && continue
    line="$subject"

    case "$subject" in
      feat:*|feat\(*\):*)
        printf -- "- %s\n" "${line#*: }" >> "$tmp_added"
        ;;
      fix:*|fix\(*\):*)
        printf -- "- %s\n" "${line#*: }" >> "$tmp_fixed"
        ;;
      refactor:*|refactor\(*\):*)
        printf -- "- %s\n" "${line#*: }" >> "$tmp_changed"
        ;;
      perf:*|perf\(*\):*)
        printf -- "- %s\n" "${line#*: }" >> "$tmp_changed"
        ;;
      docs:*|docs\(*\):*)
        ;;
      chore:*|chore\(*\):*)
        ;;
      install:*|trackrec-status:*|trackrec-enrich:*|spotify_apply_tags:*)
        printf -- "- %s\n" "${line#*: }" >> "$tmp_changed"
        ;;
      *)
        printf -- "- %s\n" "$line" >> "$tmp_other"
        ;;
    esac
  done <<< "$COMMITS"

  {
    echo "## $VERSION"
    echo

    if [[ -s "$tmp_added" ]]; then
      echo "### Added"
      cat "$tmp_added"
      echo
    fi

    if [[ -s "$tmp_changed" || -s "$tmp_other" ]]; then
      echo "### Changed"
      [[ -s "$tmp_changed" ]] && cat "$tmp_changed"
      [[ -s "$tmp_other" ]] && cat "$tmp_other"
      echo
    fi

    if [[ -s "$tmp_fixed" ]]; then
      echo "### Fixed"
      cat "$tmp_fixed"
      echo
    fi
  } > "$tmp_block"
  {
    echo '# Changelog'
    echo
    cat "$tmp_block"
    sed '1{/^# Changelog$/d;}' "$scratch/old" | sed '1{/^$/d;}'
  } > "$tmp_changelog"
  if ! extract_notes "$tmp_changelog"; then
    echo "No release notes generated for $VERSION." >&2
    exit 1
  fi
  if ! git diff --quiet -- "$CHANGELOG" || ! git diff --cached --quiet -- "$CHANGELOG"; then
    if ! cmp -s -- "$CHANGELOG" "$tmp_changelog" ||
       { ! git diff --cached --quiet -- "$CHANGELOG" &&
         ! git show ":$CHANGELOG" | cmp -s -- - "$tmp_changelog"; }; then
      echo "Changelog edits differ from the generated release notes." >&2
      exit 1
    fi
  fi
  echo "Last tag: $LAST_TAG"
  echo "Generated notes for $VERSION"
  cat "$notes"
fi

read -r -p "Publish release $VERSION from $current_branch? [y/N]: " confirm
case "${confirm:-N}" in
  y|Y) ;;
  *) echo "Aborted."; exit 0 ;;
esac

if [[ "$resume" -eq 0 ]]; then
  pending_changelog="$(mktemp -- .trackrec-changelog.XXXXXXXX)"
  cat "$tmp_changelog" > "$pending_changelog"
  chmod --reference="$CHANGELOG" "$pending_changelog"
  mv -fT -- "$pending_changelog" "$CHANGELOG"
  pending_changelog=""
  git add -- "$CHANGELOG"
  git commit -m "$release_subject"
fi
if [[ "$has_tag" -eq 0 ]]; then
  git tag "$VERSION"
fi

git push --atomic origin "refs/heads/$current_branch" "refs/tags/$VERSION"
if gh release view "$VERSION" >/dev/null 2>&1; then
  echo "GitHub release already exists: $VERSION"
else
  gh release create --verify-tag "$VERSION" --title "$VERSION" --notes-file "$notes"
fi
