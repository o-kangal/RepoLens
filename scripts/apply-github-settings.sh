#!/usr/bin/env bash
# Applies the repository settings of docs/github-settings.md to o-kangal/RepoLens in one run, then reads
# them back. It changes the repository for everyone, so the owner runs it:
#   bash scripts/apply-github-settings.sh           apply, then check
#   bash scripts/apply-github-settings.sh --check   only read and report
# Rerunning is safe: rulesets that exist are updated, not added twice. The public-only settings
# are applied only while the repository is public; run it again after making it public.
set -euo pipefail

R=repos/o-kangal/RepoLens
cd "$(git rev-parse --show-toplevel)"

case "${1:-}" in
  '') apply=1 ;;
  --check) apply=0 ;;
  *) echo "usage: bash scripts/apply-github-settings.sh [--check]" >&2; exit 2 ;;
esac

visibility=$(gh api "$R" --jq .visibility)

ruleset() { # ruleset <name> <file>: update the ruleset with that name, or create it
  local id
  id=$(gh api "$R/rulesets" --jq ".[] | select(.name == \"$1\") | .id")
  if [ -n "$id" ]; then
    gh api -X PUT "$R/rulesets/$id" --input "$2" >/dev/null
  else
    gh api -X POST "$R/rulesets" --input "$2" >/dev/null
  fi
  echo "ruleset: $1"
}

if [ "$apply" = 1 ]; then
  echo "== Applying to o-kangal/RepoLens ($visibility)"
  gh api -X PUT "$R/actions/permissions/workflow" -f default_workflow_permissions=read -F can_approve_pull_request_reviews=false
  gh api -X PUT "$R/actions/permissions" -F enabled=true -f allowed_actions=selected -F sha_pinning_required=false
  gh api -X PUT "$R/actions/permissions/selected-actions" --input - <<'JSON'
{"github_owned_allowed":true,"verified_allowed":false,"patterns_allowed":["astral-sh/setup-uv@*","pnpm/action-setup@*"]}
JSON
  gh api -X PUT "$R/vulnerability-alerts"
  gh api -X PUT "$R/automated-security-fixes"
  gh api -X PATCH "$R" -F allow_merge_commit=false -F allow_rebase_merge=false -F allow_squash_merge=true -F delete_branch_on_merge=true >/dev/null
  if [ "$visibility" = public ]; then
    ruleset 'Protect main' .github/rulesets/main.json
    ruleset 'Protect release tags' .github/rulesets/release-tags.json
    gh api -X PUT "$R/private-vulnerability-reporting"
    gh api -X PATCH "$R" --input - >/dev/null <<'JSON'
{"security_and_analysis":{"secret_scanning":{"status":"enabled"},"secret_scanning_push_protection":{"status":"enabled"}}}
JSON
    gh api -X PUT "$R/actions/permissions/fork-pr-contributor-approval" -f approval_policy=all_external_contributors
  else
    echo "Private repository: rulesets, secret scanning, private vulnerability reporting and fork approval are skipped."
  fi
fi

echo "== Current settings of o-kangal/RepoLens ($visibility)"
show() { # show <label> <endpoint> <jq>: one line per setting; a read that fails doesn't stop the rest
  local value
  if value=$(gh api "$2" --jq "$3" 2>/dev/null); then echo "$1: $value"; else echo "$1: could not read"; fi
}
show 'workflow token' "$R/actions/permissions/workflow" '"\(.default_workflow_permissions), can approve PRs \(.can_approve_pull_request_reviews)"'
show 'allowed actions' "$R/actions/permissions" '"\(.allowed_actions), SHA pinning required \(.sha_pinning_required)"'
if [ "$(gh api "$R/actions/permissions" --jq .allowed_actions)" = selected ]; then
  show 'selected actions' "$R/actions/permissions/selected-actions" '"github-owned \(.github_owned_allowed), verified \(.verified_allowed), patterns \(.patterns_allowed)"'
fi
if gh api "$R/vulnerability-alerts" >/dev/null 2>&1; then echo "Dependabot alerts: on"; else echo "Dependabot alerts: off"; fi
show 'Dependabot security updates' "$R/automated-security-fixes" '.enabled'
show 'merge' "$R" '"squash \(.allow_squash_merge), merge commit \(.allow_merge_commit), rebase \(.allow_rebase_merge), delete merged branches \(.delete_branch_on_merge)"'
if [ "$visibility" = public ]; then
  show 'rulesets' "$R/rulesets" '[.[].name] | join(", ")'
  main_id=$(gh api "$R/rulesets" --jq '.[] | select(.name == "Protect main") | .id' 2>/dev/null || true)
  if [ -n "$main_id" ]; then
    show 'main ruleset' "$R/rulesets/$main_id" '"\([.rules[].type] | join(", ")); required checks: \([.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context] | join(", "))"'
  fi
  show 'secret scanning' "$R" '"\(.security_and_analysis.secret_scanning.status), push protection \(.security_and_analysis.secret_scanning_push_protection.status)"'
  show 'private vulnerability reporting' "$R/private-vulnerability-reporting" '.enabled'
  show 'fork PR approval' "$R/actions/permissions/fork-pr-contributor-approval" '.approval_policy'
fi
echo "Record what was applied, with the date, under \"Applied\" in docs/github-settings.md."
