# x86 runner for Android builds

Google's Android build tools for Linux are x86 only, so the ARM server can't run them. This is a lite runner on a small
x86 server: no Docker inside jobs, not privileged, and it takes only jobs that ask for the label `udooh-android`.

Server: x86 (Intel or AMD), 4 cores, 8 GB, 40 GB of disk or more, Ubuntu 24.04, nothing else on it.
Not built yet: the first deploy and the first `android` run are the test.

1. Dokploy, Settings, SSH Keys: create a key and copy the public part.
2. Rent the server with Ubuntu 24.04 and that public key.
3. Dokploy, Settings, Remote Servers: add its IP address and user, then Setup Server.
4. In a Dokploy project, create a Compose service on that server from this repository, compose path
   `./runner/docker-compose.lite.yml`. Paste `runner/android.env.example` into Environment, fill in the credential, deploy.
5. https://github.com/organizations/udooh-com/settings/actions/runners shows `udooh-com-android-x64-1` as Idle.
6. In the player repository's Actions variables, set `ANDROID_RUNNER` = `udooh-android`.
7. In its Actions tab, open the `android` workflow and choose Enable workflow.

To go back: delete `ANDROID_RUNNER`, remove the stack, then delete the server at the provider so billing stops.
