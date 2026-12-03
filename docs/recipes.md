# Recipes

Procedures for recurring Git, CI and Dependabot situations in RepoLens. The `next-task` skill points here; read the recipe you need, not the whole file. Commands that change GitHub state (merging, commenting, tagging) are the owner's to run.

## What the permissions cover

`.claude/settings.json` keeps the agent away from secrets: it may not read `.env`, `.env.*` (except `.env.example`), `*.pem` and `*.key` files at any depth, or `~/.ssh` and `~/.aws`. A read deny also blocks editing and creating those files, and Claude Code applies it to the shell commands it recognizes (`cat`, `head`, `tail`, `sed`, redirections).

It is not a hard boundary. A command that reads files without naming them (`grep -r … .`) or a script that opens them itself still can. So:

- Keep real secrets out of the repository's tree where you can (a password manager, the CI's secret store); `.env` holds only what local runs need.
- Never ask the agent to inspect `.env`; describe the variable instead, and keep `.env.example` complete with placeholders.
- A new secret file type (a `.p12`, a service-account `.json`) gets its own `Read(...)` deny in `.dev-kit.json` under `project.permissions.deny`.

It also denies commands that destroy work which can't be recovered: recursive `rm` in its common spellings, `find` with `-delete` or `-exec rm`, `git clean`, discarding changes (`git checkout -- …`, `git checkout .`, `git restore`, `git checkout -f`, `git switch -f` or `--discard-changes`), dropping stashes, `git reset --hard`, and force pushes (`--force`, `-f`, a `+` refspec). Claude Code checks every part of a chained command (`&&`, `;`, pipes, `$(…)`), so `cd build && rm -rf .` is denied too. What to do instead:

- Scratch work goes into a fresh `mktemp -d` directory, never one that is cleared and reused.
- To unstage a file, `git reset -- <file>`; to put a file back as it was, the owner runs `git restore <file>` after looking at `git diff`.
- A clean tree before a task is the owner's call: ask, and name the untracked files.

These rules match the command as written, so they are a guard against mistakes, not a boundary: another spelling (`bash -c '…'`, a script, flags after the paths) can get through. A command guard that parses what a command does is the next layer.

## CC Safety Net

[CC Safety Net](https://github.com/kenryu42/cc-safety-net) is that next layer: a Claude Code plugin that parses every command and file access before it runs, through `bash -c`, interpreters and reordered flags, and blocks destructive ones and reads of secrets. It is installed once per person, by the dev-kit installer (`install.sh --safety-net`), from the commit the kit pins; without it, `.cc-safety-net/` does nothing.

`.cc-safety-net/policy.json` is the project's policy, read on every tool call by everyone who has the plugin: level `strict`. On top of the standard checks, strict blocks what it can't fully analyse, recursive deletes whose target is a variable (`rm -rf "$dir"`), uploads (`curl -T`), checks whether a secret file exists, and Python or other interpreters fed on stdin (`python3 - <<'EOF'`). When a command is blocked:

- Read the reason; it names the rule and usually the safer command (`git stash` before `git reset --hard`).
- Write a script to a file and run it (`python3 -I script.py`) instead of piping code into an interpreter.
- Never rephrase a command to get past the block. A block that looks wrong goes to the owner with the command and the rule, who decides whether the project policy changes (`npx -y cc-safety-net@<pinned version> policy check`, then `policy apply` in their own terminal; agents can't apply it).

Install and update it only through the kit: the plugin's own `install` and `update` commands fetch the unpinned upstream copy, so `.claude/settings.json` denies them.

## Watching CI after a push

`gh run list --commit` needs the full SHA; a short one returns nothing.

```bash
sha=$(git rev-parse HEAD)
gh run list --commit "$sha" --json databaseId,workflowName,status,conclusion
gh run watch <databaseId> --exit-status
```

- Runs take a few seconds to appear. If the list is empty, wait and ask again before concluding nothing ran.
- Watch every workflow the commit started: CI and CodeQL are separate workflows, and a release or tag should wait for both.
- CI cancels a running build when a newer commit arrives on the same branch (`cancel-in-progress`). Watch the newest commit; a `cancelled` run of a commit that was superseded is expected, not a failure.

## Workflow audit (zizmor)

CI's `workflows` job runs zizmor over `.github/` and fails on any finding. Run it locally with the command from `.github/workflows/ci.yml` (add `:z` to the volume on SELinux hosts).

- **Fix the cause** where you can: pass `${{ … }}` values to `run:` through `env:` instead of inlining them, keep `permissions` at job level and minimal, pin every action to a commit SHA, `persist-credentials: false` on checkout.
- **A finding you accept** gets an inline ignore on the flagged line, with the reason on the line above, and the report names it: `uses: ./x.yml # zizmor: ignore[self-repository]`. Never disable an audit for the whole repository.
- **A new zizmor release** can add audits, so a green workflow can fail after the kit's pin moves. Treat it like any other finding.

## Dependabot pull requests

- **Several PRs on one lockfile.** They conflict once the first is merged. Merge one, comment `@dependabot rebase` on each of the others, and merge each only after its CI is green again.
- **PRs opened while `main` was red** (for example before the first manifest existed) keep their failing run. After `main` is fixed, comment `@dependabot rebase` before merging.
- **Every PR red because of one advisory.** When the audit step fails on a transitive advisory, no Dependabot PR can pass. Open one PR yourself that takes the stuck updates together and fixes the advisory with an exact-pinned override in the package manager, explain the override in the PR body, and merge it once green. Dependabot closes the PRs it superseded by itself.
- **Grouped updates that are too big** (a new major of a runtime, a mainline release line): add an `ignore` rule in `.github/dependabot.yml` rather than closing the PR again and again. Dependabot closes the superseded PR when the config changes.

## Docker images

- **Pin base images by tag and index digest:** `FROM python:3.13.5-slim@sha256:…`. Take the digest from the top `Digest:` line of `docker buildx imagetools inspect <tag>`, which is the multi-arch index. A platform manifest digest stops matching the tag.
- **Dependabot `docker` PRs:** the `docker` CI job builds every image (each directory in `DOCKER_DIRS`, or everything through Compose), so a green PR has built the new base. A major (or a Python or nginx minor) is ignored in `.github/dependabot.yml`; move it by hand together with CI and the code.
- **Versions Dependabot never touches:** inputs such as `node-version` or a setup action's `version:` don't move with the images. When an image moves a tool (a new Node or uv in the base image), update the matching input in the workflows in the same PR; the comment next to each input names what it follows.
- **Image scan (Grype):** after the build, the `docker` job scans every image for known vulnerabilities, from the OS packages of the base image to the language dependencies copied in, and fails on high or critical ones that have a fixed version. Read the table in the job's log: the `FIXED IN` column names the version to reach. Usually a newer base image does it (or the Dependabot PR that brings one); otherwise upgrade the package in the Dockerfile (`apt-get install --only-upgrade <package>`), or drop it when the image doesn't need it. Vulnerabilities without a fix don't fail the job, since nothing can be done about them yet.
- **Accepting a finding:** only when it can't be fixed yet and doesn't apply, say why in `.grype.yaml`: one rule per finding, with the vulnerability ID and the package, and a reason that starts with `until YYYY-MM-DD:`, at most a few months ahead. CI fails on a rule without that date and once the date has passed, so every accepted finding is looked at again. Never accept a finding to make a failing PR green without saying so in the report.
- **Build context:** a `.dockerignore` that starts with `*` and lists what the image needs with `!` entries keeps `.env` and other local files out of the context, whatever is added to the directory later.

### Compose

CI's `docker` job validates `docker-compose.yml` with the variables of `.env.example`, fails on the first two rules below, builds every image through Compose and scans each one. Dependabot updates the file's `image:` lines (the `docker-compose` entry) and the Dockerfiles' `FROM` lines (the `docker` entry, for the directories in `DOCKER_DIRS`).

- **Ports on `127.0.0.1`:** `127.0.0.1:${API_PORT:-8000}:8000`, never `8000:8000`, which opens the service to the network; Docker writes its own firewall rules for published ports, and on many hosts they take effect before the host firewall's. A service that must be reachable from outside is a deliberate change to the CI step, named in the report.
- **Only the variables a service reads:** list them under `environment:` (`API_KEY: ${API_KEY:-}`), never `env_file: .env`, which hands every secret in the file to every service. A variable that must be set is `${NAME:?set NAME in .env}`, so a missing one stops `docker compose up` with a message.
- **Startup order:** a healthcheck on every service another one needs, and `depends_on: {db: {condition: service_healthy}}`; `docker compose up --wait` then returns once everything is healthy.
- **Least privilege:** `cap_drop: [ALL]` and `security_opt: [no-new-privileges:true]` on the services you build, and a non-root `USER` in their Dockerfiles. Add back a capability only when a service fails without it, and say which.
- **Data:** named volumes for databases. `docker compose down -v` deletes them, so agents never run it.
- **A Dockerfile built from the repository root** (`build: {context: ., dockerfile: backend/Dockerfile}`) uses the root `.dockerignore`; list the subdirectories it copies there.

## Checking a page in a browser

For tasks that change what a page shows. Tests don't see layout, themes, the CSP or the keyboard; a headless browser does. It runs from a temporary directory and never becomes a project dependency.

1. Start the app as AGENTS.md says (dev server or a local preview of the build) and note its URL.
2. In a fresh temporary directory, install `playwright-core` (no browser download) and write the script below as `check.mjs`. It uses the newest Chromium headless shell in Playwright's cache (`~/.cache/ms-playwright`), even when it is older than the one `playwright-core` expects. If there is none, ask the user to install one rather than downloading it yourself.
   ```bash
   tmp=$(mktemp -d) && cd "$tmp" && npm init -y >/dev/null && npm install --no-save playwright-core@<version>
   ```
3. Run `node check.mjs <url> <tmp>/shots` and look at every screenshot (the Read tool shows images).

```js
// Browser check: screenshots per width and theme, page errors, CSP violations, horizontal scroll, keyboard focus.
import { chromium } from 'playwright-core';
import { readdirSync } from 'node:fs';
import { join } from 'node:path';
import { homedir } from 'node:os';
const [url, out = 'shots'] = process.argv.slice(2);
const cache = join(homedir(), '.cache/ms-playwright');
const shell = readdirSync(cache).filter((d) => d.startsWith('chromium_headless_shell-')).sort().at(-1);
const browser = await chromium.launch({ executablePath: join(cache, shell, 'chrome-headless-shell-linux64/chrome-headless-shell') });
let failed = false;
for (const width of [375, 1280]) for (const colorScheme of ['light', 'dark']) {
  const page = await browser.newPage({ viewport: { width, height: 800 }, colorScheme });
  const errors = [];
  page.on('pageerror', (e) => errors.push(`page error: ${e.message}`));
  page.on('console', (m) => { if (m.type() === 'error') errors.push(`console: ${m.text()}`); });
  await page.addInitScript(() => document.addEventListener('securitypolicyviolation', (e) => console.error(`CSP: ${e.violatedDirective} ${e.blockedURI}`)));
  await page.goto(url, { waitUntil: 'networkidle' });
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
  if (overflow) errors.push('horizontal scroll');
  await page.keyboard.press('Tab');
  const focused = await page.evaluate(() => document.activeElement?.tagName ?? 'none');
  await page.screenshot({ path: `${out}/${String(width)}-${colorScheme}.png`, fullPage: true });
  console.log(`${String(width)} ${colorScheme}: focus ${focused}; ${errors.length ? errors.join('; ') : 'no page errors, no horizontal scroll'}`);
  failed ||= errors.length > 0;
  await page.close();
}
await browser.close();
process.exitCode = failed ? 1 : 0;
```

- Report the standard lines per width and theme: "no page errors, no horizontal scroll", which element the first Tab focuses, and any CSP violation (they appear as console errors; an inline `<style>` or `<script>` is the usual cause).
- Add the task's own states: open a dialog, submit a form, switch a setting, and screenshot each.
- When the page shows computed results, recompute a few of them independently from the API in the same script and compare, rather than trusting what the page renders.

## No force-push

Force-pushing is denied and the `main` ruleset blocks non-fast-forward pushes. When a branch must be rebased after its base changed:

1. Rebase locally onto the new base.
2. Push the result under a new branch name (`feat/x-2`) and open a new PR.
3. Close the old PR with a comment that links the new one.

## One pull request per task

`main` takes changes only through pull requests, merged with squash, after CI's checks pass (the `main` ruleset, `docs/github-settings.md`). Each task gets its own branch and PR, so `main` keeps one signed commit per task.

1. Before the task's first edit, branch from an up-to-date `main`: `git switch main && git pull --ff-only && git switch -c <type>/<short-name>` (`feat/`, `fix/`, `chore/`, `docs/`, `ci/`).
2. After the owner approves the commit message: commit, `git push -u origin <branch>`, then open the PR with the same text:
   ```bash
   gh pr create --base main --title "<commit subject>" --body "<commit body>"
   ```
3. Watch the PR's checks (`gh pr checks <N> --watch`) and report the result. A failure is fixed on the same branch with a new commit after approval; never force-push.
4. Give the owner the merge command with the subject and body written out, otherwise the squash message concatenates every commit message on the branch:
   ```bash
   gh pr merge <N> --squash --subject "<commit subject> (#<N>)" --body "<commit body>"
   ```
5. After the merge: `git switch main && git pull --ff-only`, then watch CI on `main` (see "Watching CI after a push"). GitHub deletes the merged branch; delete the local one as in "Cleaning up branches after squash merges".

The next task starts from the updated `main`. Never stack a task's branch on another task's unmerged branch.

## Releases

### Before a release

The pull request checks catch what is new in each change. Before a release, look at what has piled up:

- **Open alerts:** `gh api 'repos/o-kangal/RepoLens/dependabot/alerts?state=open' --jq length` and `gh api 'repos/o-kangal/RepoLens/code-scanning/alerts?state=open' --jq length` (code scanning answers only while the repository is public). Fix each one, or dismiss it on GitHub with the reason.
- **Accepted image findings:** a `.grype.yaml` rule whose `until` date falls before the next release is reviewed now: the fix may have shipped, or the reason may no longer hold.
- **Security audit:** run `/security-audit`. Its report stays in the git-ignored `docs/private/security/`; Critical and High findings it confirms are fixed through their tasks before the release, and the rest are recorded as tasks or as accepted, with the reason.

### The release

Tasks reach `main` through their own pull requests. The release is one more:

1. A `release/<version>` branch with the release commit only: the dated CHANGELOG section and the version files.
2. Its PR goes through the steps above; the subject is `chore: release <version>`.
3. Before the owner tags the merged commit, wait until CI and CodeQL are green on `main` (see "Watching CI after a push").

## Cleaning up branches after squash merges

`git branch -d` refuses squash-merged branches, because their commits never reached `main` as they are. Delete only branches whose tip is exactly what the PR merged:

```bash
git fetch --prune
git for-each-ref --format='%(refname:short) %(upstream:track)' refs/heads | grep '\[gone\]'
gh pr list --state all --head <branch> --json number,state,headRefOid
git rev-parse <branch>    # must equal headRefOid of a MERGED PR
git branch -D <branch>    # only then
```

Check `git worktree list` as well. A worktree whose directory is gone and whose lock names a process that no longer runs is left over from a dead session: `git worktree unlock <path>`, then `git worktree prune`.

## Moving to a new Node major

1. `node-version` in every workflow (CI, deploy, release); Dependabot doesn't change it.
2. `@types/node` to the same major. If `.github/dependabot.yml` ignores `@types/node` majors, comment `@dependabot unignore @types/node` on a Dependabot PR at the same time, or update it by hand.
3. `engines` in `package.json`, and any `.nvmrc` or `.node-version`.
4. Run the full checks locally on the new major before pushing. Known surprises: Node 25 and later warn when code probes the global `localStorage` without `--localstorage-file` (some libraries do at import time; `test: { execArgv: ['--no-experimental-webstorage'] }` in that package's `vitest.config.ts` silences it), and distribution Node packages built with small ICU fall back to `en-US` for every locale, so locale tests fail until the full-ICU package is installed.
