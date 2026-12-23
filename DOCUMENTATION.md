# Self-hosted GitHub Actions runners: full documentation

Status as of 2026-12-14: written and syntax-checked, not yet deployed.
The runner image has not been built. The switcher's unit tests pass against a fake GitHub only.

## 1. Why this exists

GitHub-hosted Actions minutes have run out in all three orgs: `udooh-com`, `udooh-org` and `udoofy`.
All three are on the free plan. Self-hosted runners use no GitHub minutes, so jobs run on our own server instead.

Goals:

1. Every kind of job the team runs today keeps working: Node, Java, Docker builds, service containers, browser tests.
2. Workflows need one small change, once. After that, moving between our runners and GitHub's is a variable change.
3. Heavy and light jobs can use differently sized runners.
4. The same files work on an ARM64 server (Oracle Ampere) and on an x86 server.
5. When GitHub minutes come back, a script can use them as a backup without anyone editing workflows.

## 2. What was built

| Part | Files | What it does |
| --- | --- | --- |
| Runner image | `runner/Dockerfile` | Ubuntu 24.04 image with the GitHub runner and the tools jobs need. Add-ons can be switched off. |
| Runner start script | `runner/entrypoint.sh` | Cleans up, registers one runner, runs one job, exits. |
| Full runner stack | `runner/docker-compose.yml` | Runner plus a private Docker daemon (Docker-in-Docker). For heavy jobs. |
| Lite runner stack | `runner/docker-compose.lite.yml` | Runner only, no Docker, not privileged. For light jobs. |
| Runner settings | `runner/.env.example` | Every runner setting, with comments. |
| Acceptance workflow | `runner/runner-acceptance.yml` | Proves a new runner can do everything listed in section 6. |
| Switcher | `switcher/` | Small service that sets each repo's `RUNNER` variable from a strategy. |
| Quick reference | `README.md`, `switcher/README.md` | Short setup and usage notes. |

## 3. Requirements

### 3.1 Server

| Item | Current Ampere box | Notes |
| --- | --- | --- |
| CPU | 4 cores, ARM64 | x86 also supported, see section 9 |
| Memory | 24 GB | Defaults fit three full stacks in 21 GB |
| Free disk | About 100 to 150 GB of 200 GB | Docker images and caches are the main users |
| Software | Docker and Dokploy | Dokploy deploys the compose files |

A 1 core, 1 GB x86 machine is not suitable for the full runner. At most it can run a lite runner for very small
jobs, with the CPU and memory limits lowered and swap added.

### 3.2 GitHub

1. One credential per org that can manage self-hosted runners. Preferred: a GitHub App with the organization
   permission "Self-hosted runners: Read and write", installed on that org. Fallback: a fine-grained token
   with the same permission.
2. For the switcher: a GitHub App installed on every managed org with "All repositories". Permissions:
   organization "Self-hosted runners: Read"; repository "Variables: Read and write" and "Metadata: Read".
   Optional: organization "Administration: Read", only for the Actions minutes line. One switcher container
   serves every org the App is installed on. Fallback: one fine-grained token per org with the same permissions.
3. Current choice: one App for the runners and the switcher, in all orgs. Its permissions are the union:
   organization "Self-hosted runners: Read and write" and "Administration: Read", repository
   "Variables: Read and write". Trade-off: one leaked key can register runners and change repo variables in
   every org. Splitting it into two Apps later only needs new environment values, no code change.
4. Org setting: workflows from fork pull requests must not run on these runners.
5. Credentials go only into Dokploy's environment. Never into a repo, an issue or a chat.

### 3.3 Free plan limits that shape the design

1. A self-hosted runner registers to one org. Sharing one runner across orgs needs GitHub Enterprise.
   So each org gets its own runner, all on the same server.
2. Free orgs only have the Default runner group. Custom groups are not available.
3. Org-level Actions variables may not be available to private repos on the free plan. Not confirmed.
   The design therefore sets the `RUNNER` variable on each repo.

## 4. Architecture

```
                     Oracle Ampere server (Dokploy)
 ┌──────────────────────────────────────────────────────────────────┐
 │  udooh-org stack          udooh-com stack        udoofy stack    │
 │  ┌────────┐ ┌──────┐      ┌────────┐ ┌──────┐   ┌────────┐ ...   │
 │  │ runner │─│ dind │      │ runner │─│ dind │   │ runner │       │
 │  └────────┘ └──────┘      └────────┘ └──────┘   └────────┘       │
 │       optional lite runner per org (no dind)                     │
 │                                                                  │
 │  switcher (one container for all orgs)                           │
 └──────────────────────────────────────────────────────────────────┘
          │ registers, takes jobs              │ reads runner status,
          ▼                                    ▼ writes repo variables
                         GitHub (three orgs)
```

1. Each org has its own stack. Stacks share only the host, never credentials, volumes or Docker daemons.
2. A full stack is two containers: the runner and its own Docker daemon (`dind`). Jobs never touch the host's
   Docker, so they cannot see or stop Dokploy's containers.
3. A lite stack is one container with no Docker at all.
4. The switcher is one small container that manages all three orgs.

## 5. Features

### 5.1 Runners

1. Ephemeral runners. Each runner takes exactly one job, exits, and comes back clean.
2. Clean state per job. Workspace, home folder, temp files, leftover containers, networks and volumes are wiped
   before every job.
3. Caches kept between jobs: pulled Docker images, the tool cache used by `setup-node` and `setup-java`,
   and the Maven, Gradle, npm and Playwright download caches.
4. Full Docker support inside jobs: `docker build`, `docker run -p`, `docker compose`, `container:` jobs and
   `services:` containers. The workspace is mounted at the same path in the Docker daemon, which is why bind
   mounts and container jobs see real files.
5. Cross-builds. QEMU through `docker/setup-qemu-action` builds images for the other CPU type.
6. Browsers. Playwright with Chromium, Firefox and WebKit; Puppeteer on system Chromium; Selenium with
   chromedriver and geckodriver; Xvfb for headed runs.
7. Two browser options per repo. Use the baked-in browsers, or pin a version with
   `container: mcr.microsoft.com/playwright:vX.Y.Z-noble`.
8. Add-on switches: `INSTALL_JAVA`, `INSTALL_BROWSERS`, `INSTALL_CHROME`. Turning them off makes a smaller image.
9. Resource limits per stack: `RUNNER_CPUS`, `RUNNER_MEMORY`, `DIND_CPUS`, `DIND_MEMORY`. They are ceilings,
   not reservations.
10. Full and lite variants with labels `udooh-full` and `udooh-lite`. You choose per repo which one it uses.
11. ARM64 and x86 from the same files. The build detects the CPU and downloads matching binaries.
12. Automatic disk control. When the host disk passes `PRUNE_AT_PERCENT` (75 by default), the stack prunes
    its own images and build cache before the next job.
13. Self-updating runner. The GitHub runner updates itself unless `DISABLE_AUTO_UPDATE=true`.
14. Two credential types: GitHub App (preferred, short-lived tokens) or a fine-grained token.

### 5.2 Switcher

1. Four strategies, set per org: `self-hosted-only`, `github-only`, `self-hosted-first`, `github-first`.
2. Full or lite per repo through `REPO_KINDS`, with `DEFAULT_KIND` for unlisted repos.
3. Exclude list. Repos in `EXCLUDE_REPOS` get no API requests at all. Archived and disabled repos are skipped.
4. Dry run by default. It prints what it would change and writes nothing until `DRY_RUN=false`.
5. Debounce. A switch happens only after `FLIP_AFTER_CHECKS` checks in a row agree (3 by default), so a
   runner restarting between jobs does not trigger a switch.
6. Full and lite switch independently. If only the lite runner is down, only lite repos move.
7. Drift correction. Every `RECONCILE_EVERY_CYCLES` checks it re-reads every repo and puts back any wrong value.
8. Touches one variable only. Other repo variables are never read or changed.
9. GitHub App sign-in, preferred: one App and one container for every org it is installed on. Installation
   tokens are cached per org and renewed 5 minutes before they expire; a 401 gets one new token and one retry.
   Per-org tokens remain as a fallback, and an org's own token wins over the App.
10. A failure in one org is logged and the other orgs carry on. An org the App is not installed on is skipped.
    A dropped connection or timeout is retried once for reads and updates, then logged; it never stops the service.
11. Logs every change with a UTC timestamp. The App key, JWTs and tokens never appear in logs or `state.json`.

## 6. How it works

### 6.1 Runner lifecycle

1. The container starts and copies the runner files onto a shared volume if the image changed.
2. It wipes the last job's workspace, home folder (except dependency caches) and `/tmp`.
3. Full runner only: it waits for its Docker daemon, removes leftover containers, networks and volumes,
   and prunes images if the disk is above the threshold.
4. It gets a short-lived registration token from GitHub using the App or the token.
5. It registers as an ephemeral runner with its name, label and the Default group.
6. It removes every credential from its environment before any job code runs.
7. It runs one job and exits. Docker's restart policy starts it again at step 1.

Default runner name: `<org>-<full|lite>-<arm64|x64>-1`, for example `udooh-org-full-arm64-1`.

### 6.2 How a job picks a runner

Workflows use:

```yaml
runs-on: ${{ vars.RUNNER || 'ubuntu-latest' }}
```

GitHub sends the job to any runner whose labels match. GitHub does not judge how heavy a job is.
The `RUNNER` variable on the repo decides: `udooh-full`, `udooh-lite`, or `ubuntu-latest` for GitHub's runners.
If the variable is empty, the job goes to GitHub. If two free runners match, whichever picks it up first wins.

### 6.3 Switcher cycle

Every `INTERVAL_SECONDS` (120 by default):

1. For each org, read the strategy.
2. For the `-first` strategies, list the org's self-hosted runners and note whether a `udooh-full` and a
   `udooh-lite` runner are online.
3. If needed, read this month's Actions minutes and compare with `GITHUB_INCLUDED_MINUTES` minus
   `GITHUB_MINUTES_RESERVE`.
4. Decide "self-hosted" or "GitHub" for full and for lite, using the table below.
5. Apply the debounce. The decision only takes effect after enough checks in a row agree.
6. List the org's repos. Skip excluded, archived and disabled ones.
7. For each other repo, work out the target value and create or update `RUNNER` only if it differs.
8. Save state to `/state/state.json` so a restart does not reset the debounce.

Decision table:

| Strategy | Runner online | Minutes left | Result |
| --- | --- | --- | --- |
| `self-hosted-only` | any | any | Self-hosted |
| `github-only` | any | any | GitHub |
| `self-hosted-first` | yes | any | Self-hosted |
| `self-hosted-first` | no | yes or unknown | GitHub |
| `self-hosted-first` | no | no | Self-hosted (jobs wait) |
| `github-first` | any | yes or unknown | GitHub |
| `github-first` | any | no | Self-hosted |

## 7. Configuration reference

### 7.1 Runner stacks (`runner/.env.example`)

| Setting | Default | Meaning |
| --- | --- | --- |
| `GITHUB_ORG` | this or `GITHUB_REPO` | Org this stack serves |
| `GITHUB_REPO` | empty | One repository to serve, as `owner/name`. The only way to serve a personal account's repository |
| `PLAYWRIGHT_VERSION` | empty | Bakes in Playwright's own Chromium for that version, ARM64 included |
| `RUNNER_CPU_SHARES` | 1024 | Lite only. Lower gives way to the server's other containers |
| `RUNNER_NAME` | `<org>-<kind>-<arch>-1` | Must be unique in the org |
| `RUNNER_LABELS` | `udooh-full` or `udooh-lite` | Label workflows target |
| `RUNNER_GROUP` | `Default` | Free orgs only have Default |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY_B64`, `GITHUB_APP_INSTALLATION_ID` | empty | GitHub App credential |
| `ACCESS_TOKEN` | empty | Fine-grained token, if no App |
| `RUNNER_CPUS`, `RUNNER_MEMORY` | full 2 / 4g, lite 2 / 2g | Runner container limits |
| `DIND_CPUS`, `DIND_MEMORY` | 2 / 3g | Docker daemon limits, full only |
| `PRUNE_AT_PERCENT` | 75 | Host disk level that triggers pruning |
| `INSTALL_JAVA`, `INSTALL_BROWSERS` | full true, lite false | Add-ons, need a rebuild |
| `INSTALL_CHROME` | false | Google Chrome, x86 only |
| `RUNNER_IMAGE` | `gh-runner:full` or `gh-runner:lite` | Image tag per variant |
| `DOCKERHUB_MIRROR` | empty | Optional pull-through mirror |
| `DIND_IMAGE` | `docker:dind` | Pin the Docker daemon version |
| `DISABLE_AUTO_UPDATE` | false | Pin the runner version |

### 7.2 Switcher (`switcher/.env.example`)

| Setting | Default | Meaning |
| --- | --- | --- |
| `ORGS` | required | Orgs to manage, comma separated |
| `GITHUB_APP_ID` | empty | GitHub App ID, digits. Preferred credential |
| `GITHUB_APP_PRIVATE_KEY_B64` | empty | App key: the .pem, base64 encoded. Same name the runners use |
| `GITHUB_APP_PRIVATE_KEY_FILE` | empty | App key as a file path, for Docker secrets. Set this or `_B64`, not both |
| `GITHUB_APP_INSTALLATION_ID_<ORG>` | looked up | Installation per org, optional |
| `GITHUB_TOKEN_<ORG>` | none | Token per org, for example `GITHUB_TOKEN_UDOOH_ORG`. Used before the App |
| `GITHUB_TOKEN` | none | Token for orgs without their own, only when no App is set |
| `RUNNER_STRATEGY` | `self-hosted-first` | Default strategy |
| `RUNNER_STRATEGY_<ORG>` | empty | Strategy for one org |
| `DEFAULT_KIND` | `full` | Size for repos not in `REPO_KINDS` |
| `REPO_KINDS` | empty | `org/repo=full` or `org/repo=lite`, comma separated |
| `EXCLUDE_REPOS` | empty | `org/repo` slugs to never touch |
| `DRY_RUN` | `true` | Only print changes |
| `INTERVAL_SECONDS` | 120 | Time between checks |
| `FLIP_AFTER_CHECKS` | 3 | Checks in a row needed to switch |
| `RECONCILE_EVERY_CYCLES` | 30 | Full re-check of every repo, about hourly |
| `VARIABLE_NAME` | `RUNNER` | Variable to manage |
| `LABEL_FULL`, `LABEL_LITE`, `GITHUB_LABEL` | `udooh-full`, `udooh-lite`, `ubuntu-latest` | Values written |
| `GITHUB_INCLUDED_MINUTES` | 2000 | Monthly minutes included |
| `GITHUB_MINUTES_RESERVE` | 100 | Treat minutes as used up this many early |

Org names in setting names are upper case with dashes as underscores: `udooh-org` becomes `UDOOH_ORG`.

## 8. Rollout plan

1. Pick a home in git for these files. Creating a new repo needs Abhishek's yes.
2. Add the host firewall rule that blocks the cloud metadata address for lite runners:
   `sudo iptables -I DOCKER-USER -d 169.254.169.254 -p tcp --dport 80 -j DROP`, made persistent.
3. In `udooh-org`: confirm the Default runner group does not allow public repos and fork PRs are off.
4. Create the `udooh-org` credential and deploy the full stack in Dokploy.
5. Check the runner shows as Idle under Settings, Actions, Runners.
6. Copy `runner/runner-acceptance.yml` into a private repo, set its `RUNNER` variable to `udooh-full`, run it by hand.
   All five jobs must pass.
7. Repeat for `udoofy`, then `udooh-com`. Add lite stacks where wanted.
8. Change `runs-on` in each repo's workflows to the line in section 6.2. One PR per repo, through normal review.
9. Deploy the switcher in dry-run mode. Read the log. Set `DRY_RUN=false` when the plan looks right.
10. Leave the old runners in place until the new ones pass. Removing them is a separate decision.

What the acceptance workflow checks: preinstalled tools, `setup-java` and `setup-node`, a Maven build,
a Node build, cache save and restore, Docker build and run with a published port, bind mounts, compose,
an x86 cross-build, the metadata block, a MySQL service container, a container job with a Redis service,
pinned Playwright in a container on three browsers, baked-in Playwright headless and headed, Puppeteer,
and Selenium on Chromium and Firefox.

## 9. Moving to another server

1. Deploy the same stacks on the new server with the same environment values. Adjust CPU and memory limits.
2. Run the acceptance workflow. The default name includes the CPU type, so old and new runners can be online together.
3. Stop the stacks on the old server.

Workflows and labels do not change. To force a CPU type while both are online, use
`runs-on: [udooh-full, X64]` or `[udooh-full, ARM64]`.

| | ARM64 | x86 |
| --- | --- | --- |
| x86 Docker images | Slow, through QEMU | Native |
| ARM64 Docker images | Native | Slow, through QEMU |
| Google Chrome | Not available | `INSTALL_CHROME=true` |
| Selenium Manager driver download | Not available | Works |
| x86-only tools | Fail | Work |

## 10. Security

1. The full runner's Docker daemon is privileged. Any job on it can get root on the host. Only trusted private
   repos may use these runners. This is the main reason to use lite runners for simple jobs.
2. Jobs never see the registration credential. It is removed before any job code runs.
3. Jobs cannot reach the cloud metadata address. Full stacks block it themselves; lite stacks need the host rule.
4. Jobs can reach ports other apps publish on the host. Keep admin ports off public bindings or behind auth.
5. Fork pull requests must not run on these runners.
6. Switcher tokens can write repo variables. Scope them to what section 3.2 lists and keep them in Dokploy only.

## 11. Known limits

1. One job at a time per runner. A second job in the same org waits. Add a runner by deploying the stack again
   with a different `RUNNER_NAME`.
2. Heavy builds compete with any apps on the same server for the 4 cores.
3. One server is a single point of failure for all three orgs.
4. A queued job never moves to another runner. Switching only affects new jobs.
5. GitHub's own runners have no "busy" signal, so "use our runner when GitHub is busy" is not possible.
6. Packages a job installs with `sudo apt-get` can linger until the stack is redeployed.
7. The switcher puts back hand edits on repos that are not excluded. Use `EXCLUDE_REPOS` for manual repos.

## 12. Verification status

| Item | Status |
| --- | --- |
| `runner/entrypoint.sh` | Bash syntax check passed. Not run. |
| Compose files | `docker compose config` passed. Not deployed. |
| Runner image | Not built on ARM64 or x86. |
| Acceptance workflow | YAML parses. Not run. |
| Switcher | 56 unit tests pass against a fake GitHub, including GitHub App sign-in checked with a real RSA signature. Token mode has run against `udooh-com`; App sign-in has not run against real GitHub yet. |

Most likely to need a fix on first deploy:

1. Chromium on ARM64 comes from the third-party xtradeb PPA, because Ubuntu's own package is a snap stub.
   Launchpad shows ARM64 builds for Ubuntu 24.04, but it has not been installed here.
2. The metadata block rule inside the Docker daemon container depends on the host kernel.
3. Reading Actions minutes uses GitHub's billing usage API. Whether a free org exposes it, and which permission
   it needs, is unconfirmed. If the call fails, the switcher treats minutes as available, so `github-first`
   will not switch until this is verified.

## 13. Open decisions

1. Which existing repo holds these files, or Abhishek's yes for a new one.
2. CTO sign-off to move `udooh-com` repos off `ubuntu-latest`, which the current team rules require.
3. Whether the monolith's production image is x86 or ARM64. That decides whether its Docker build runs native or through QEMU.
4. Which repos are full and which are lite, for `REPO_KINDS`.
5. Which repos to exclude from the switcher.
6. Strategy per org. The default is `self-hosted-first`.
