---
name: next-task
description: Execute the next (or a specified) task from RepoLens's TASKS.md end to end following the AGENTS.md protocol — pick the first task not completed whose dependencies are done, load only its context files and the matching project skills, implement the target files, run the task's verification plus repo-wide checks, mark it complete, report, and propose a commit for approval. Use when the user says "next task", "continue the plan", "do task 5", or otherwise asks to make progress on TASKS.md.
argument-hint: "[task number — optional]"
---

# Execute a TASKS.md Task

TASKS.md is an ordered plan. Each task is sized to be done and verified in one sitting, and later tasks assume earlier ones are finished as written. So the job is to finish **one** task fully and stop. Don't drift into the next task, and don't hand back a half-verified one.

## 1. Pick the task

- If `$ARGUMENTS` names a task number, use it. Otherwise pick the first task in document order whose status is not completed.
- The status line directly under a task heading is the only completion marker. Use exactly these forms so the next run can find them:
  ```
  - **Status:** ⏳ Pending
  - **Status:** ✅ Completed (YYYY-MM-DD)
  ```
- If TASKS.md has **Open Decisions** that the chosen task depends on, stop and ask the user to resolve them first. Record the answers in TASKS.md (and SPEC.md if they change behaviour).
- A decision that comes up during the task and isn't listed (what a rule covers, how a value is defined, a schema change) goes to the user the same way. Record the answer as a new resolved Open Decision with its reason, naming the invariant it protects, and update SPEC.md when behaviour changes, so later tasks see why.
- When a decision depends on prices, quotas or rate limits, fetch the provider's current pricing and limit pages at decision time and cite them. Don't rely on memory or on a summary page, which can be stale against the provider's own docs.
- Check the "Dependency Graph & Critical Path" section. If a prerequisite of the chosen task isn't completed, stop and tell the user which one is missing.
- Work on a new branch from an up-to-date `main`, as in "One pull request per task" in `docs/recipes.md`. If the previous task's pull request isn't merged yet, say so and wait: a branch on top of an unmerged one can't be squash-merged cleanly.

## 2. Load context, deliberately small

- Read the task's **Read-Only Context Files**, plus the parts of SPEC.md its rules point to. AGENTS.md is already in context; reread its **Known Pitfalls**.
- Load the project skills in `.claude/skills/` whose description matches the task's domain. They hold the rules the task text only implies.
- If a file the task needs to read doesn't exist, check whether its producing task is really complete before inventing its contents.

## 3. Boundary check before writing code

Write a short plan: the files you'll touch and the invariants at risk. Confirm the plan stays inside the task's **Target Files**. If the task genuinely needs a file outside that list (a shared type, a test helper), touch it minimally and name it in the report.

When the docs conflict or the plan can't run as written, prefer SPEC.md over TASKS.md for behaviour and AGENTS.md for guardrails, and mention the conflict in the report. Never resolve one by weakening a guardrail, and never route around a deny rule in `.claude/settings.json` (shell redirection, another tool): ask the user instead.

A new third-party GitHub Action needs the owner: `.dev-kit.json` is read-only for agents, so name the action in the report and give the exact `project.actions` change, then `bash scripts/apply-github-settings.sh` once the script lists the action (see `docs/github-settings.md`).

Dependency installs are denied. Write a new dependency into the manifest by hand at an exact version (`npm view <pkg> version`, `cargo search <crate>`), then install from it. Pick a version published at least a day ago (`npm view <pkg> time`): a package manager with a minimum release age rejects newer ones in CI, even when a cached local install accepted them.

When the design relies on how a library, database or API behaves (how a parser splits a token, what an endpoint returns on an edge case), probe the real thing with a small query or script first. Don't design from memory; a two-line probe is cheaper than a migration.

## 4. Implement

Write clean, minimal code: no dead code, no speculative abstractions. Write tests for the rules the task names. A task whose verification is "run the tests" but which adds no tests hasn't been verified.

Tests that cover every member of a shared list (supported formats, locales, roles) loop over the exported constant itself, not a hand-written copy, so a new member is tested without anyone remembering to add it.

Scratch work (probes, copies, downloads) goes into a fresh temporary directory (`mktemp -d`), never into the repository; `rm -rf` is denied, so make a new directory instead of clearing an old one. Fetch a single file from GitHub with `gh api` rather than cloning.

## 5. Verify

Run, from the repo root:

1. The task's own **Verification** command(s), exactly as written.
2. The repo-wide checks listed under "Deterministic CLI Commands" in AGENTS.md, once the tooling exists.
3. If the task lists **Entry Points**, check that each one reaches the feature (a test, or a request against the running app). A capability that no entry point uses isn't done.

If something fails, fix the cause and rerun. The bar is zero errors and zero new warnings.

When the task changes what a page shows, check it in a headless browser as in "Checking a page in a browser" in `docs/recipes.md`, and put its lines (page errors, horizontal scroll, focus, CSP) in the report.

Test fixtures are small, so size rules and heuristics can look right on them and wrong on real input. When it is cheap, suggest running the feature once on real data after the tests pass, and name its cost (time, API calls, money) so the user can decide. If a failure is outside the task's control (missing system libraries, no network, a permission deny), stop and report it with the output. Don't mark the task done.

If the task hit a non-obvious problem worth remembering, propose a **Known Pitfalls** entry for AGENTS.md in the report, as a command the user runs (see "Files you may not edit").

## 6. Mark complete

If the task's **Human Step** is not `None`, tell the user what is needed and wait. Mark the task complete only after the user confirms the step in this conversation, however good the automated checks look.

Never touch the status line before every check in step 5 has passed. Then change it to `✅ Completed (<today>)`.

Change nothing else in TASKS.md, apart from recording Open Decisions (step 1) and changing a task's **Human Step** or steps when the user explicitly approves that change in this conversation. Name such a change in the report.

## 7. Report, then propose the commit

```
## Task <N>: <title> — Completed

**Changed files:** <list, with created/modified>
**Verification:**
- `<command>` → pass/fail (<one-line summary>)
**Changed expectations:** <each existing test assertion changed on purpose, and why, or "none">
**Decisions recorded:** <Open Decisions added or answered, Human Step changes the user approved, or "none">
**Deviations & conflicts:** <files outside Target Files, doc conflicts resolved and how, or "none">
**Proposed AGENTS.md pitfall:** <entry, or "none">
**Next:** Task <N+1>: <title>
```

A changed expected value (a count, an outline, a snapshot) looks like a weakened check unless the report says why it changed. List every one.

Then propose a conventional commit message (`feat:`, `fix:`, `chore:`, `docs:`, `ci:`, …; summary line under 72 characters, body explaining why) and **wait for the user's approval**. Once approved: check `git status` and `git add -n .` for files that must not be committed (secrets, `.env`, build output), commit, push the task's branch and open its pull request with the same subject and body. Watch the pull request's checks until they pass and report a failure instead of leaving it; then give the user the squash-merge command with the subject and body written out ("One pull request per task" in `docs/recipes.md`). The user merges. Don't commit before approval, and don't start the next task.

`docs/recipes.md` also covers Dependabot PRs, Docker images, browser checks, rebasing without force-push, one pull request per task, releases, and branch cleanup. Read the recipe before doing any of these.

## Facts in reports and docs

These hold in every step, for reports, docs, commit messages and pitfalls alike.

- Before stating how existing code behaves ("it doesn't retry", "it skips empty files"), read that code. A wrong claim in a report tends to end up in AGENTS.md or the docs.
- Before predicting what a released or deployed artifact will do, check that it was built from a commit that contains the change.
- Before writing that something doesn't exist or isn't supported, search everything that ships text (source, tests, README, docs), with spelling variants: hyphens, spaces, plurals (`auto.?reload` finds `autoreload`, `auto-reload` and `auto reload`).
- Before any command you hand the user to run with `!` (a GitHub setting, an AGENTS.md pitfall), say in 1–2 sentences what it changes and why.

## Files you may not edit

`AGENTS.md` and `.dev-kit.json` are denied in `.claude/settings.json`. Edits to `.claude/skills/**`, and sometimes `SPEC.md`, can be refused as well, depending on the permission mode. When a task needs a change to such a file:

1. Explain the change in 1–2 sentences: what it adds or replaces, and why.
2. Try the command on a copy first, then show the diff: `tmp=$(mktemp -d) && cp AGENTS.md "$tmp/" && (cd "$tmp" && <command>) && diff -u AGENTS.md "$tmp/AGENTS.md"`.
3. Hand the user that one command to run with `!`, with the new text written inside it: `perl -0pi -e 's/<old>/<new>/ or die "AGENTS.md: text not found\n"' AGENTS.md && git diff AGENTS.md`. `or die` leaves the file untouched when the old text has changed; pick old text that occurs once (`grep -c`). For a new block at the end, use a heredoc (`cat >> AGENTS.md <<'EOF'`). Don't write a script file for the user to run: the change must be readable in the command.
4. After the user has run it, read the file back and commit the edit together with the code it describes, not on its own.

Never route around the refusal with another tool or a shell redirection.

## Independent agent review

For data and content the user can't check item by item (a golden dataset, test fixtures, long docs), offer this review instead of writing that the user verified it:

1. Write the reviewer instructions into the repository (for example `docs/review/<name>.md`) and version them; every reviewer of a round gets the same text.
2. Each round, start two fresh reviewer agents that haven't seen the work being made. They report findings with the item, the problem and the evidence, each marked major or minor.
3. Verify every finding yourself against the code or source before acting on it. Fix the confirmed ones; the user decides only where reviewers disagree or a finding can't be confirmed.
4. After any major finding, run another round. Stop after two rounds in a row with only minor findings, and after four rounds at most.
5. Record each round in the report or the review file: findings, what was fixed, what was rejected and why. Never write that the user verified items they didn't.
