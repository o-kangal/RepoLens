---
name: security-audit
description: Audit this whole repository for exploitable vulnerabilities in four phases (reconnaissance and threat model, a hunt per area and attack class, adversarial validation of every candidate by a fresh agent, report), write the report to docs/private/security/, and turn confirmed findings into TASKS.md tasks with the user's approval. Never changes code. Run only when the user asks for a security audit, for example before a release.
argument-hint: "[area or path to limit the audit to — optional]"
disable-model-invocation: true
---

# Security Audit

A full audit of the repository, or of the area given as the argument. It finds, proves and reports; it never fixes. The method is the one large-scale vulnerability harnesses settled on: map the code before hunting, hunt in narrow tasks instead of "find bugs in this repo", and let a separate agent that may not file findings try to disprove every candidate. A single run finds the easier half of what repeated runs find, so the report records what was covered, and the next run starts from it.

The `owasp-security` skill next to this one is the reference throughout: its triage rubric ("Before Reporting a Finding"), its severity table and finding format, and `reference/review-checklist.md` for the attack classes.

## Rules for every phase

- **No changes to the repository.** No edits, no commits, no branches, no dependency installs. Proofs of concept live in a scratch directory outside the repository (`mktemp -d`) and run against the code as it is. An exploit that only works after editing the source is not a finding.
- **Local only.** Never run a proof against a deployed system, a URL, or anyone else's service, and never against real data or credentials. Never read `.env` or key files to prove a point; the permissions deny them, and a finding about them cites the code that leaks them.
- **Small contexts.** Every agent gets one narrow task and the architecture notes, never "read everything". An agent whose context fills up loses its earlier findings.
- **Write as you go.** Keep the run's working notes (architecture, threat model, candidates, verdicts) in the run directory under `docs/private/security/`, so an interrupted run resumes instead of starting over.

## 0. Preflight

1. Note the commit (`git rev-parse HEAD`) and whether the tree has uncommitted changes; the report names both.
2. Choose the report path, `docs/private/security/<YYYY-MM-DD>.md` (with `-2`, `-3` for a second run that day), and its run directory `docs/private/security/<YYYY-MM-DD>/`. Check that git ignores both: `git check-ignore -q docs/private/security/<YYYY-MM-DD>.md`. If it doesn't, stop: the report describes unfixed vulnerabilities and must never be committed. Ask the user to restore `docs/private/` in `.gitignore`.
3. Read the previous report in `docs/private/security/`, if any: its coverage table says which cells to hunt first, and its refuted list stops the same false positives from coming back.

## 1. Reconnaissance and threat model

Start one read-only agent (`Explore`) per major area of the repository (by top-level directory or subsystem), in parallel. Each writes notes for its area: how it is built and run, entry points (routes, handlers, CLI arguments, queue consumers, webhooks, file and archive inputs, anything a model reads or returns), where authentication and authorization are enforced, data stores, secrets handling, outbound calls, and the trust boundaries between them.

Merge the notes into `architecture.md` in the run directory, then write `threat-model.md`:

- **Attackers:** who can reach the system and from where (anonymous internet user, signed-in user, another tenant, a malicious dependency or pull request, content an LLM reads).
- **Assets:** what is worth taking or breaking.
- **Boundaries:** where data crosses from one trust level to another.
- **Attack classes:** the `review-checklist.md` categories that apply, plus any the code calls for (a custom parser, a sandbox, a signing scheme). Leave out classes the code has no surface for, and say so.
- **Cells:** the hunt plan, one cell per area and attack class that meet.

Also collect what the tools already know: open alerts from `gh api repos/{owner}/{repo}/code-scanning/alerts?state=open` and `gh api repos/{owner}/{repo}/dependabot/alerts?state=open` (skip quietly when they aren't available), and, when the current branch has changes against `main`, the findings of Claude Code's `/security-review` on that diff. They become candidates like any other.

## 2. Hunt

One agent (`general-purpose`) per cell, a few at a time. Its task names the attack class, the area, the files to start from, and the architecture and threat model notes. It is told to break the code, not to review it, and to file a candidate only with these fields, in this order:

1. The attacker and the trust boundary crossed (or the assumption broken). A candidate that needs the attacker to already hold what they would gain is not one.
2. The path: entry point -> intermediate steps -> sink, each with `file:line`.
3. The proof: a test or script in the scratch directory that demonstrates it against the unmodified code, its command and its output. When the proof can't run locally (needs a service, a cloud account), say why; the candidate is then at most "Needs verification".
4. Impact and the proposed severity, by exploitability, from the `owasp-security` table.
5. A suggested fix, as prose or a diff in the report only.

Hedged candidates ("could possibly", "in theory") are fine to file, marked as such: validation sorts them. Write each candidate to `candidates/` in the run directory as it is filed.

Then fill gaps: a cell that finished suspiciously fast or with nothing, or an area the hunters only touched, gets one more hunter with a sharper scope. A cell that yields nothing twice is recorded as covered.

## 3. Validate

Every candidate goes to a fresh agent that has not seen the hunt. Use a different model from the hunters when one is available: a different model doesn't share the hunter's blind spots. The validator gets the candidate, the repository and the architecture notes, and its only job is to **disprove** the candidate:

- Is the input really attacker-controlled, from an entry point in `architecture.md`?
- Is the sink reachable with it, or does a validation step, framework control, middleware or type already stop it?
- Can the attacker perform every step from their position?
- Does the proof run, unmodified, against unmodified code, and does it show what the candidate claims (not a tautology, not a test that passes either way)?

The validator may not file new findings and may not edit anything; anything new it notices goes back to step 2 as a cell. Its verdict is **confirmed**, **refuted** (with the reason), or **needs verification** (with what it couldn't see). Before accepting a verdict, check yourself that every cited file and line exists and says what the finding quotes.

Collapse confirmed findings with the same root cause into one, listing every location.

## 4. Report

Write `docs/private/security/<YYYY-MM-DD>.md`:

1. **Scope:** commit, uncommitted changes, the area if limited, date, models used for hunting and validation.
2. **Summary:** counts by severity, and the findings that matter most in one line each. If nothing exploitable was found, say so plainly.
3. **Findings:** confirmed and needs-verification ones, highest severity first, in the `owasp-security` format (severity and IDs, location, path, impact, fix, confidence), each with its proof command and output.
4. **Threat model:** a short version of `threat-model.md`.
5. **Coverage:** the cells, each marked hunted, covered (nothing twice) or skipped with the reason. The next run starts here.
6. **Refuted:** each refuted candidate in one line with the reason, so the next run doesn't chase it again.
7. **Limits:** what the audit couldn't see or run.

Then tell the user where the report is and summarize it. Don't paste exploit details into the chat beyond what the summary needs.

## 5. Tasks, with approval

Ask the user which confirmed findings to turn into tasks. For each one they choose, add a task to `TASKS.md` in its usual format, for `next-task` to execute: the fix as the steps, the proof turned into a regression test as the verification, and a reference to the finding in the private report. `TASKS.md` is committed, and on a public repository it is public: describe the fix, not the exploit, until the fix is released.

On a public repository, suggest a private draft security advisory (the repository's **Security** tab) for a Critical or High finding; the user creates it. Never open an issue or a pull request that describes an unfixed vulnerability.
