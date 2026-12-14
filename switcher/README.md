# Runner switcher

Sets the `RUNNER` variable on every repo, so workflows that use
`runs-on: ${{ vars.RUNNER || 'ubuntu-latest' }}` land on the right runner.
It touches that one variable and nothing else.

## Strategies

Set `RUNNER_STRATEGY` for all orgs, or `RUNNER_STRATEGY_<ORG>` for one.

| Strategy | Normal | Switches when |
| --- | --- | --- |
| `self-hosted-only` | Your runner | Never. Jobs wait if the runner is down. |
| `github-only` | GitHub | Never. |
| `self-hosted-first` | Your runner | Runner offline for `FLIP_AFTER_CHECKS` checks in a row: GitHub. Back when it returns. |
| `github-first` | GitHub | Minutes used up: your runner. |

Rules that hold for every strategy:

1. A repo in `EXCLUDE_REPOS` is never read or written. Archived repos are skipped too.
2. `REPO_KINDS` decides full or lite per repo. The strategy only decides your runner or GitHub.
3. Full and lite switch independently. If only the lite runner is down, only lite repos move.
4. If the runner is down and GitHub is known to be out of minutes, repos stay on your runner and jobs wait.
5. A job that is already queued does not move. Switching affects new jobs only.
6. A hand edit on a repo that is not excluded is put back within `RECONCILE_EVERY_CYCLES` checks.

## Run it

Credentials: a GitHub App of its own (preferred) or a token per org. See `.env.example` for both and the
permissions they need. With the App, the log's first lines say `credential GitHub App <id>` per org, and an org
the App is not installed on is skipped with `the GitHub App <id> is not installed on <org>`.

1. Dry run first. With a token in the environment:
   `ORGS=udooh-org GITHUB_TOKEN_UDOOH_ORG=... python3 runner_switch.py --once`
   It prints every change it would make and writes nothing.
2. Deploy `docker-compose.yml` in Dokploy with the values from `.env.example`. It starts in dry-run mode.
3. Read the log. When the plan looks right, set `DRY_RUN=false` and redeploy.

## What the log shows

1. At start: the settings for each org, then the Actions minutes used out of those included, or why they could not be read.
2. Until `FLIP_AFTER_CHECKS` checks agree: progress lines, and every repo marked as waiting.
3. When a decision is made or changes, and every `RECONCILE_EVERY_CYCLES` checks: every repo with its kind, value and
   result (`created`, `updated from ...`, `unchanged`, or `would ...` in a dry run).
4. Otherwise: only changes, plus one summary line per org per check. A restart always lists everything again.

## Tests

`python3 -m unittest -v` from this folder. No network, no real clock.

## Not verified against real GitHub yet

1. Reading Actions minutes uses the billing usage API. It is unconfirmed whether a free org exposes it and which
   token permission it needs; organization "Administration: Read" is the likely one. If the call fails, the log
   names the HTTP status and the script treats minutes as available, so `github-first` never switches.
   `self-hosted-first` does not depend on it for its main path.
2. The usage figure is a sum of billed Actions minutes for the month. Treat it as an estimate.
