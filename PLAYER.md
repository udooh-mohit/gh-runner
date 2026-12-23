# Runner for the player (udooh-mohit/udooh-channel-player)

A lite runner that serves this one private repository: no Docker inside jobs, not privileged, capped at 2 cores and
4 GB, and last in line when the server is busy. Everything it runs is native ARM64. It does not use QEMU.

| Check | On this runner |
| --- | --- |
| `test` (types, unit tests, web build) | Yes |
| `browser` (Playwright, Chromium) | Yes, with the Chromium baked in by `PLAYWRIGHT_VERSION` |
| `webos` (LG), `tizen` (Samsung) | Yes |
| `android` (Android TV, Fire TV) | No. Google's `aapt2` for Linux is x86 only. Switched off for now (Mohit, 23 Dec 2026) |

One runner takes one job at a time, so a pull request's checks run one after another.
Disk: allow about 10 GB for the image, the tool cache and the npm cache.

## Set up

1. GitHub, Settings, Developer settings, Fine-grained tokens, Generate new token
   (https://github.com/settings/personal-access-tokens/new). Resource owner `udooh-mohit`, Only select repositories:
   `udooh-channel-player`, Repository permissions: Administration, Read and write. Nothing else.
   This token can change that repository's settings, so it goes only into Dokploy, never into a chat, a file or an issue.
2. Dokploy: open a project, Create Service, Compose. Source: this repository, branch `main`, compose path
   `./runner/docker-compose.lite.yml`.
3. Environment tab: paste `runner/player.env.example`, put the token after `ACCESS_TOKEN=`, save, then Deploy.
4. https://github.com/udooh-mohit/udooh-channel-player/settings/actions/runners shows
   `udooh-channel-player-lite-arm64-1` as Idle.
5. https://github.com/udooh-mohit/udooh-channel-player/settings/variables/actions, Variables tab, two repository
   variables: `RUNNER` = `udooh-lite` and `PW_CHANNEL` = `chromium`.
   Set them only once step 4 shows Idle, or jobs wait for a runner that isn't there.
6. Once, on the server, if it is an Oracle machine: stop jobs from reading the cloud metadata address.
   `sudo iptables -I DOCKER-USER -d 169.254.169.254 -p tcp --dport 80 -j DROP`, then make it persistent.

## Go back to GitHub's runners

Delete the `RUNNER` variable. Nothing in the player's workflows changes either way.

## Android builds back on

They need an x86 Linux machine or GitHub's own runners. Leave `ANDROID_RUNNER` unset for GitHub's, or set it to an x86
runner's label. Then open the `android` workflow in the player's Actions tab and choose Enable workflow.
Run it before any Android TV or Fire TV release.

## When the player's Playwright version changes

Set `PLAYWRIGHT_VERSION` to the same version and redeploy. Otherwise the browser check can't find its Chromium.
