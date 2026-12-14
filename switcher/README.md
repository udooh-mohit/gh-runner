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

## Credentials

Preferred: a GitHub App. One switcher container serves every org the App is installed on.

1. App permissions: organization "Self-hosted runners: Read"; repository "Variables: Read and write" and
   "Metadata: Read". Optional: organization "Administration: Read", only for the Actions minutes line.
   If the runners share the App, it has "Self-hosted runners: Read and write" instead.
2. Install it on each org in `ORGS` with "All repositories".
3. Set `GITHUB_APP_ID` and the key, either `GITHUB_APP_PRIVATE_KEY_B64` (base64 of the .pem, the same name the
   runners use) or `GITHUB_APP_PRIVATE_KEY_FILE` (a path, for Docker secrets). Not both.
4. Optional: `GITHUB_APP_INSTALLATION_ID_<ORG>`. Otherwise the installation is looked up once per org.

How it signs in: it signs a short JWT (10 minutes) with the key, exchanges it for an installation token per org,
and reuses that token until 5 minutes before it expires. If GitHub answers 401, it gets a new token once and
retries once. The key, JWTs and tokens stay in memory; they are never logged or saved to `state.json`.

Fallback: tokens, `GITHUB_TOKEN_<ORG>` per org or `GITHUB_TOKEN` for all. Per org, the first that is set wins:
`GITHUB_TOKEN_<ORG>`, then the App, then `GITHUB_TOKEN`. That lets one org keep a token while the others use the App.

In the log: the first lines say `credential GitHub App <id>` or `credential token` per org. An org the App is
not installed on is skipped each check with `ERROR: <org>: GitHub App not installed on this org`; the others carry on.
A bad key setting stops the switcher at start with a `config error:` line that says what is wrong.

## Run it

1. Dry run first, locally if you like: `pip install -r requirements.txt`, then with the App
   `ORGS=udooh-org GITHUB_APP_ID=... GITHUB_APP_PRIVATE_KEY_FILE=app.pem python3 runner_switch.py --once`,
   or with a token `ORGS=udooh-org GITHUB_TOKEN_UDOOH_ORG=... python3 runner_switch.py --once`.
   It prints every change it would make and writes nothing.
2. Deploy `docker-compose.yml` in Dokploy with the values from `.env.example`. It starts in dry-run mode.
3. Read the log. When the plan looks right, set `DRY_RUN=false` and redeploy.

## What the log shows

1. At start: the settings for each org, then the Actions minutes used out of those included, or why they could not be read.
2. Until `FLIP_AFTER_CHECKS` checks agree: progress lines, and every repo marked as waiting.
3. When a decision is made or changes, and every `RECONCILE_EVERY_CYCLES` checks: every repo with its kind, value and
   result (`created`, `updated from ...`, `unchanged`, or `would ...` in a dry run).
4. Otherwise: only changes, plus one summary line per org per check. A restart always lists everything again.
5. Problems start with `ERROR:` (a repo it could not set, an org skipped this check) or `WARNING:` (minutes
   unreadable), so log viewers colour them and you can search for them. A run with no problems contains neither
   word, and the summary names failures only when there are some (`, 2 failed`).
6. Network trouble (GitHub dropping the connection, a timeout, no DNS) is an `ERROR: ... network error ...` line,
   never a crash. Reads and updates are retried once first; a create is not, as it may already have landed.
   A failed repo is tried again on the next check, and one org's trouble does not stop the others.

## Tests

`pip install -r requirements.txt`, then `python3 -m unittest -v` from this folder. No network, no real clock.
The App tests sign with a throwaway RSA key, and the fake GitHub verifies every signature.

## Not verified against real GitHub yet

1. Reading Actions minutes uses the billing usage API. It is unconfirmed whether a free org exposes it and which
   token permission it needs; organization "Administration: Read" is the likely one. If the call fails, the log
   names the HTTP status and the script treats minutes as available, so `github-first` never switches.
   `self-hosted-first` does not depend on it for its main path.
2. The usage figure is a sum of billed Actions minutes for the month. Treat it as an estimate.
