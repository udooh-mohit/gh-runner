# Runner for the player (udooh-mohit/udooh-channel-player)

One lite runner that, on an x86 server, runs every check of this one private repository: unit tests, browser tests, and the
Android TV, Fire TV, LG and Samsung builds. No Docker inside jobs, not privileged. One job at a time.

Server: Ubuntu 24.04, 2 cores, 6 GB, 40 GB of free disk. `uname -m` must print `x86_64` for the Android builds. On
`aarch64` (ARM) everything else runs, and Android stays switched off.

Add swap once, because Android builds come close to 6 GB:

```bash
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

Skip it if `swapon --show` already lists some.

## 1. Token

https://github.com/settings/personal-access-tokens/new: resource owner `udooh-mohit`, only the repository
`udooh-channel-player`, repository permission Administration, Read and write. Nothing else.

## 2a. Server with Dokploy

Create a Compose service from this repository, branch `main`, compose path `./runner/docker-compose.lite.yml`.
Paste `runner/player.env.example` into Environment, put the token after `ACCESS_TOKEN=`, save and deploy.

## 2b. Plain Ubuntu server

```bash
curl -fsSL https://get.docker.com | sudo sh
git clone https://github.com/udooh-mohit/gh-runner.git
cd gh-runner/runner
cp player.env.example .env && chmod 600 .env
nano .env        # put the token after ACCESS_TOKEN=
sudo docker compose -f docker-compose.lite.yml up -d --build
sudo docker compose -f docker-compose.lite.yml logs -f
```

The log ends with "registered, waiting for one job" and then "Listening for Jobs".

## 3. GitHub

1. https://github.com/udooh-mohit/udooh-channel-player/settings/actions/runners shows
   `udooh-channel-player-lite-x64-1` (`arm64` on ARM) as Idle.
2. https://github.com/udooh-mohit/udooh-channel-player/settings/variables/actions has `RUNNER` = `udooh-full`,
   `PW_CHANNEL` = `chromium` and, on x86 only, `ANDROID_RUNNER` = `udooh-full`.
3. On x86 only: Actions tab, `android` workflow, Enable workflow.

## Later

- To use GitHub's own machines again: delete `RUNNER` and `ANDROID_RUNNER`. That needs working billing.
- When the player's Playwright version changes, change `PLAYWRIGHT_VERSION` and rebuild.
- An Oracle Cloud server also needs the metadata rule in README.md, under "Full or lite".
