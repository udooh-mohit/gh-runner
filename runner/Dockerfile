# Self-hosted GitHub Actions runner image. Builds natively on ARM64 (Ampere) and on x86.
# Browsers: system Chromium + chromedriver, Firefox + geckodriver, Playwright system libraries.
FROM ubuntu:24.04

ARG NODE_MAJOR=24
ARG JAVA_MAJOR=21
# "latest" resolves the newest actions/runner release at build time. Pin a version if you prefer.
ARG RUNNER_VERSION=latest
# Add-ons. Set to false for a lite image.
ARG INSTALL_JAVA=true
ARG INSTALL_BROWSERS=true
# Google Chrome stable. x86 only: Google publishes no Linux ARM64 build.
ARG INSTALL_CHROME=false
# Playwright's own Chromium at this @playwright/test version, for example 1.63.0. Empty: not installed. Works on
# ARM64 and x86, and needs none of the INSTALL_BROWSERS packages.
ARG PLAYWRIGHT_VERSION=
# Android's SDK for Gradle builds. x86 only: Google's Linux build tools have no ARM64 version. Needs INSTALL_JAVA.
# true fails the build on ARM64; auto installs it on x86 and skips it on ARM64.
ARG INSTALL_ANDROID=false
# The number in Google's download name: https://developer.android.com/studio#command-line-tools-only
ARG ANDROID_TOOLS_BUILD=15859902
ARG ANDROID_PACKAGES="platform-tools platforms;android-36 build-tools;36.0.0"

ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

# Base tools and build chain.
RUN apt-get update; \
    apt-get install -y --no-install-recommends \
      ca-certificates curl wget gnupg software-properties-common sudo \
      git git-lfs jq zip unzip tar xz-utils zstd rsync openssh-client openssl \
      build-essential pkg-config python3 python3-pip python3-venv \
      tzdata locales iproute2 iputils-ping netcat-openbsd; \
    rm -rf /var/lib/apt/lists/*

# Add-on: JDK and Maven.
RUN if [ "${INSTALL_JAVA}" = "true" ]; then \
      apt-get update; \
      apt-get install -y --no-install-recommends "openjdk-${JAVA_MAJOR}-jdk-headless" maven; \
      rm -rf /var/lib/apt/lists/*; \
    fi

# Docker CLI, buildx and compose plugin. The daemon lives in the dind sidecar.
RUN install -m 0755 -d /etc/apt/keyrings; \
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" \
      > /etc/apt/sources.list.d/docker.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends docker-ce-cli docker-buildx-plugin docker-compose-plugin; \
    rm -rf /var/lib/apt/lists/*

# Node LTS plus yarn and pnpm. setup-node still works for other versions.
RUN curl -fsSL "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" | bash -; \
    apt-get install -y --no-install-recommends nodejs; \
    npm install -g yarn pnpm; \
    rm -rf /var/lib/apt/lists/* /root/.npm

# Add-on: browsers. Ubuntu's own chromium and firefox packages are snap stubs that do not run in containers,
# so Chromium comes from the xtradeb PPA (third party) and Firefox from Mozilla's own apt repo.
RUN if [ "${INSTALL_BROWSERS}" = "true" ]; then \
    add-apt-repository -y ppa:xtradeb/apps; \
    curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg -o /etc/apt/keyrings/packages.mozilla.org.asc; \
    echo "deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main" \
      > /etc/apt/sources.list.d/mozilla.list; \
    printf 'Package: *\nPin: origin packages.mozilla.org\nPin-Priority: 1000\n' > /etc/apt/preferences.d/mozilla; \
    apt-get update; \
    apt-get install -y --no-install-recommends chromium chromium-driver firefox \
      xvfb xauth fonts-liberation fonts-noto-color-emoji; \
    GECKO_TAG="$(curl -fsSL https://api.github.com/repos/mozilla/geckodriver/releases/latest | jq -r .tag_name)"; \
    case "$(dpkg --print-architecture)" in \
      arm64) GECKO_ARCH=linux-aarch64 ;; \
      amd64) GECKO_ARCH=linux64 ;; \
      *) echo "unsupported arch"; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/mozilla/geckodriver/releases/download/${GECKO_TAG}/geckodriver-${GECKO_TAG}-${GECKO_ARCH}.tar.gz" \
      | tar -xz -C /usr/local/bin; \
    npx -y playwright@latest install-deps; \
    rm -rf /var/lib/apt/lists/* /root/.npm; \
    chromium --version; chromedriver --version; firefox --version; geckodriver --version; \
    fi

# Add-on: Google Chrome, for tests that ask for channel "chrome". Fails the build on ARM64 on purpose.
RUN if [ "${INSTALL_CHROME}" = "true" ]; then \
      if [ "$(dpkg --print-architecture)" != "amd64" ]; then \
        echo "INSTALL_CHROME=true needs an x86 server. Set it to false on ARM64."; exit 1; \
      fi; \
      curl -fsSL https://dl.google.com/linux/linux_signing_key.pub -o /etc/apt/keyrings/google-chrome.asc; \
      echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.asc] https://dl.google.com/linux/chrome/deb/ stable main" \
        > /etc/apt/sources.list.d/google-chrome.list; \
      apt-get update; \
      apt-get install -y --no-install-recommends google-chrome-stable; \
      rm -rf /var/lib/apt/lists/*; \
      google-chrome --version; \
    fi

# Add-on: Playwright's Chromium, for suites that run with channel "chromium" and never download a browser themselves.
RUN if [ -n "${PLAYWRIGHT_VERSION}" ]; then \
      apt-get update; \
      PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
        npx -y "playwright@${PLAYWRIGHT_VERSION}" install --with-deps --no-shell chromium; \
      apt-get install -y --no-install-recommends fonts-liberation fonts-noto-color-emoji; \
      rm -rf /var/lib/apt/lists/* /root/.npm; \
    fi

# Add-on: Android SDK. Gradle downloads any other SDK package a project asks for, so the licences are accepted here.
RUN if [ "${INSTALL_ANDROID}" = "auto" ] && [ "$(dpkg --print-architecture)" != "amd64" ]; then \
      echo "ARM64: Android's SDK is skipped"; \
    elif [ "${INSTALL_ANDROID}" = "true" ] || [ "${INSTALL_ANDROID}" = "auto" ]; then \
      if [ "$(dpkg --print-architecture)" != "amd64" ]; then \
        echo "INSTALL_ANDROID=true needs an x86 server."; exit 1; \
      fi; \
      if [ "${INSTALL_JAVA}" != "true" ]; then echo "INSTALL_ANDROID needs INSTALL_JAVA=true."; exit 1; fi; \
      curl -fsSL "https://dl.google.com/android/repository/commandlinetools-linux-${ANDROID_TOOLS_BUILD}_latest.zip" -o /tmp/tools.zip; \
      mkdir -p /opt/android-sdk/cmdline-tools; \
      unzip -q /tmp/tools.zip -d /opt/android-sdk/cmdline-tools; \
      mv /opt/android-sdk/cmdline-tools/cmdline-tools /opt/android-sdk/cmdline-tools/latest; \
      rm /tmp/tools.zip; \
      (yes || true) | /opt/android-sdk/cmdline-tools/latest/bin/sdkmanager --licenses > /dev/null; \
      read -ra packages <<< "${ANDROID_PACKAGES}"; \
      /opt/android-sdk/cmdline-tools/latest/bin/sdkmanager "${packages[@]}" > /dev/null; \
      ls /opt/android-sdk; \
    fi

# runner user (uid 1001, same as GitHub-hosted) with passwordless sudo, plus the shared paths.
# /var/run/docker.sock points at the sidecar's socket, so tools that hardcode that path work.
RUN groupadd -g 1001 runner; \
    useradd -m -u 1001 -g 1001 -s /bin/bash runner; \
    echo 'runner ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/runner; \
    chmod 0440 /etc/sudoers.d/runner; \
    mkdir -p /runner /opt/hostedtoolcache /opt/runner-dist /dind-sock; \
    chown runner:runner /runner /opt/hostedtoolcache /opt/runner-dist; \
    for d in /opt/ms-playwright /opt/android-sdk; do if [ -d "$d" ]; then chown -R runner:runner "$d"; fi; done; \
    ln -sf /dind-sock/docker.sock /var/run/docker.sock

# GitHub runner, unpacked to a staging dir. The entrypoint copies it onto the shared /runner volume.
RUN V="${RUNNER_VERSION}"; \
    if [ "$V" = "latest" ]; then \
      V="$(curl -fsSL https://api.github.com/repos/actions/runner/releases/latest | jq -r .tag_name | sed 's/^v//')"; \
    fi; \
    case "$(dpkg --print-architecture)" in \
      arm64) RUNNER_ARCH=arm64 ;; \
      amd64) RUNNER_ARCH=x64 ;; \
      *) echo "unsupported arch"; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/actions/runner/releases/download/v${V}/actions-runner-linux-${RUNNER_ARCH}-${V}.tar.gz" \
      | tar -xz -C /opt/runner-dist; \
    /opt/runner-dist/bin/installdependencies.sh; \
    echo "${V}-$(date -u +%Y%m%d%H%M%S)" > /opt/runner-dist/.dist-version; \
    chown -R runner:runner /opt/runner-dist; \
    rm -rf /var/lib/apt/lists/*

# RUNNER_MANUALLY_TRAP_SIG makes run.sh forward SIGTERM to the runner, so a stop is graceful.
ENV RUNNER_TOOL_CACHE=/opt/hostedtoolcache \
    AGENT_TOOLSDIRECTORY=/opt/hostedtoolcache \
    PUPPETEER_SKIP_DOWNLOAD=true \
    PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium \
    CHROME_BIN=/usr/bin/chromium \
    RUNNER_MANUALLY_TRAP_SIG=1

COPY --chmod=0755 entrypoint.sh /usr/local/bin/entrypoint.sh

USER runner
WORKDIR /runner
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
