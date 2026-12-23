# Self-hosted GitHub Actions runners on Dokploy (ARM64 or x86)

One runner pair per GitHub org: a runner container plus its own Docker-in-Docker sidecar.
Deploy the same compose file three times, once for each org. The stacks share nothing but the host.

Full documentation: `DOCUMENTATION.md`.

A repository under a personal account cannot use an org's runner. Set `GITHUB_REPO=owner/name` instead of `GITHUB_ORG`
to register a runner for that one repository. For the player, follow `PLAYER.md`.

## Files

| File | Purpose |
| --- | --- |
| `runner/Dockerfile` | Runner image: Ubuntu 24.04, Docker CLI, Node, JDK, Maven, Chromium, Firefox, drivers, Playwright libraries |
| `runner/entrypoint.sh` | Cleans up, registers one ephemeral runner, runs one job, exits |
| `runner/docker-compose.yml` | The full runner pair |
| `runner/docker-compose.lite.yml` | The lite runner, no Docker |
| `ANDROID.md`, `runner/android.env.example` | Setup for an x86 runner for Android builds |
| `PLAYER.md`, `runner/player.env.example` | Setup for the runner that serves only `udooh-mohit/udooh-channel-player` |
| `runner/.env.example` | Every setting, with comments |
| `runner/runner-acceptance.yml` | Workflow that proves the runner can do everything |

## Full or lite

| | Full (`runner/docker-compose.yml`) | Lite (`runner/docker-compose.lite.yml`) |
| --- | --- | --- |
| For | Docker builds, service containers, browser tests, Java | Node builds, lint, Pages deploys |
| Containers | Runner plus privileged Docker sidecar | Runner only, not privileged |
| Default label | `udooh-full` | `udooh-lite` |
| Default cap | 3 CPU, 4 GB + 3 GB | 2 CPU, 2 GB |
| Add-ons | JDK, Maven, browsers on | Off |

Caps are ceilings, not reservations. An idle runner holds very little memory.
Resources and add-ons are set in the stack's environment: `RUNNER_CPUS`, `RUNNER_MEMORY`, `DIND_CPUS`, `DIND_MEMORY`, `INSTALL_JAVA`, `INSTALL_BROWSERS`.
A workflow picks a runner by label. Lite jobs can also run on the full runner.

The lite runner has no sidecar, so it cannot apply the metadata block itself. Add the rule once on the host:
`sudo iptables -I DOCKER-USER -d 169.254.169.254 -p tcp --dport 80 -j DROP`, and make it persistent.

## ARM64 or x86

The same files work on both. The image build detects the CPU and downloads the matching runner, geckodriver and packages. Nothing needs editing.

| | ARM64 (Ampere) | x86 (Intel or AMD) |
| --- | --- | --- |
| x86 Docker images | Slow, through QEMU | Native |
| ARM64 Docker images | Native | Slow, through QEMU |
| Google Chrome (`INSTALL_CHROME=true`) | Not available | Available |
| Selenium Manager driver download | Not available | Works |
| x86-only tools | Fail | Work |

Moving to another server:

1. Deploy the same stacks on the new server with the same environment values.
2. Run the acceptance workflow. The default runner name contains the CPU type, so the old and new runners can be online together.
3. Stop the stacks on the old server.

Workflows do not change, because the labels `udooh-full` and `udooh-lite` are the same on every server.
While both servers are online a job can land on either. To force one, add the CPU label: `runs-on: [udooh-full, X64]` or `[udooh-full, ARM64]`.
Set the resource limits in the environment to fit the new server's cores and memory.

## How a job runs

1. The runner starts, wipes the last job's workspace, home folder, temp files, containers, networks and volumes.
2. It registers with the org as an ephemeral runner and waits.
3. It runs one job, then exits. Docker restarts it and the cycle repeats.

Kept between jobs: pulled Docker images, the tool cache, and the Maven, Gradle, npm and Playwright download caches.
When the host disk passes `PRUNE_AT_PERCENT`, the stack prunes its own images and build cache before the next job.

## Setup, per org

1. In the org, open Settings, Actions, Runner groups. Free orgs only have the Default group. Make sure it does not allow public repositories.
2. In Settings, Actions, General, keep "Run workflows from fork pull requests" off.
3. Create the credential. Preferred: a GitHub App with the organization permission "Self-hosted runners: Read and write", installed on the org. Fallback: a fine-grained token with the same permission.
4. In Dokploy, create a Compose service from this repo with compose path `./runner/docker-compose.yml` (or `./runner/docker-compose.lite.yml`). Paste the values from `runner/.env.example` into its environment. Credentials go only there.
5. Deploy. The first build takes a while because it installs browsers. Later stacks reuse the built layers.
6. Check Settings, Actions, Runners. The runner should show as Idle with the label `udooh-full`.
7. Set the `RUNNER` variable on each repo. On a free org, org-level variables may not reach private repos, so use the switcher in `switcher/` or set it per repo by hand.
8. Copy `runner/runner-acceptance.yml` into `.github/workflows/` of a private repo and run it by hand. All five jobs must pass.

## Using it in workflows

```yaml
runs-on: ${{ vars.RUNNER || 'ubuntu-latest' }}
```

Clearing the `RUNNER` variable sends jobs back to GitHub-hosted runners.

## Differences from GitHub-hosted runners

1. On an ARM64 server, tools that only ship x86 binaries will not run. x86 Docker images build through QEMU (`docker/setup-qemu-action`) and are slow.
2. On ARM64 there is no Google Chrome or Edge for Linux. Use `chromium`. `PUPPETEER_EXECUTABLE_PATH` and `CHROME_BIN` already point at `/usr/bin/chromium`.
3. Chromium needs `--no-sandbox` when a test launches it directly (Puppeteer, Selenium). Playwright handles this itself.
4. On ARM64, Selenium Manager cannot download drivers. Use the installed `chromedriver` and `geckodriver`.
5. Bind mounts into Docker only work for paths under the workspace. `/tmp` and the home folder are not visible to the Docker daemon.
6. Packages a job installs with `sudo apt-get` can linger until the stack is redeployed. Do not rely on them, and do not rely on them being absent.

## Browsers

1. Baked in: Playwright, Puppeteer and Selenium run as they do on GitHub. Playwright still needs `npx playwright install` for its own browser builds, which are cached between jobs.
2. Pinned per repo: set `container: mcr.microsoft.com/playwright:vX.Y.Z-noble` on the job, matching the repo's Playwright version.

## Security notes

1. The sidecar is privileged. Any job can get root on the host through it. Only trusted private repositories may use these runners.
2. Jobs never see the registration credential. The entrypoint drops it before the job starts.
3. Jobs cannot reach the Oracle metadata endpoint. The acceptance workflow checks this.
4. Jobs can reach ports that other apps publish on the host. Keep admin ports off public bindings or behind auth.

## Upkeep

1. The runner updates itself. Rebuild the image about once a month for OS and browser patches: redeploy with "no cache".
2. To add a second runner for a busy org, deploy the stack again with a different `RUNNER_NAME`.
3. To remove a runner, stop the stack. GitHub drops an offline ephemeral runner by itself after about a day.

## Not verified yet

The image has not been built or run. The first deploy and the acceptance workflow are the test.
Points most likely to need a fix: the Chromium package source on ARM64 (xtradeb PPA), and the metadata block rule inside the sidecar.

## Switching repos between runners

`switcher/` holds a small service that sets the `RUNNER` variable per repo from a strategy. See `switcher/README.md`.
