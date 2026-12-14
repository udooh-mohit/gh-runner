#!/usr/bin/env python3
"""Keeps the RUNNER variable of every repo pointing at the right runner.

Per org it reads a strategy, checks whether the self-hosted runners are online,
and creates or updates one Actions variable per repo. It only ever touches that
one variable, and never on a repo listed in EXCLUDE_REPOS.

Standard library, plus PyJWT and cryptography (requirements.txt) for GitHub App sign-in.
Configuration comes from environment variables, see .env.example.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import datetime as dt
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

STRATEGIES = ("self-hosted-only", "github-only", "self-hosted-first", "github-first")
KINDS = ("full", "lite")
ORG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
VARIABLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$")


class ConfigError(ValueError):
    pass


class ApiError(Exception):
    def __init__(self, status: int, method: str, path: str):
        super().__init__(f"GitHub API {method} {path} returned {status}")
        self.status = status


class NetworkError(ApiError):
    """The connection failed before GitHub answered: dropped, reset, timed out, or no DNS."""

    def __init__(self, method: str, path: str, reason: str):
        Exception.__init__(self, f"network error on {method} {path}: {reason}")
        self.status = 0


class AuthError(Exception):
    """GitHub App sign-in failed. The message never contains the key, a JWT or a token."""


class AppNotInstalled(AuthError):
    pass


@dataclass
class AppSettings:
    app_id: str
    key: rsa.RSAPrivateKey = field(repr=False)   # kept out of repr, so it cannot reach a log or a traceback
    installations: dict = field(default_factory=dict)   # org -> installation id, or None to look it up


@dataclass
class Config:
    orgs: list
    strategies: dict          # org -> strategy
    tokens: dict              # org -> token, or None when the org signs in with the GitHub App
    repo_kinds: dict          # lowercased "org/repo" -> "full" | "lite"
    default_kind: str
    exclude: set              # lowercased "org/repo"
    labels: dict              # "full" | "lite" -> runner label
    github_label: str
    variable: str
    flip_after: int
    reconcile_every: int
    dry_run: bool
    included_minutes: float
    minutes_reserve: float
    state_file: str
    interval: int
    api: str
    app: AppSettings | None = None


def env_key(org: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", org.upper())


def _split(value: str) -> list:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def _positive_int(env: dict, name: str, default: int) -> int:
    raw = env.get(name, "") or str(default)
    if not raw.isdigit() or int(raw) < 1:
        raise ConfigError(f"{name} must be a whole number of 1 or more")
    return int(raw)


def _number(env: dict, name: str, default: float) -> float:
    raw = env.get(name, "") or str(default)
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if value < 0:
        raise ConfigError(f"{name} must not be negative")
    return value


def _slug(value: str, name: str) -> str:
    if not SLUG_RE.match(value):
        raise ConfigError(f"{name}: '{value}' is not an org/repo slug")
    return value.lower()


def load_config(env: dict) -> Config:
    orgs = _split(env.get("ORGS", ""))
    if not orgs:
        raise ConfigError("ORGS is required, for example ORGS=udooh-org,udooh-com")
    for org in orgs:
        if not ORG_RE.match(org):
            raise ConfigError(f"ORGS: '{org}' is not a valid org name")

    app = _load_app(env, orgs)
    default_strategy = env.get("RUNNER_STRATEGY", "") or "self-hosted-first"
    strategies, tokens = {}, {}
    for org in orgs:
        strategy = env.get(f"RUNNER_STRATEGY_{env_key(org)}", "") or default_strategy
        if strategy not in STRATEGIES:
            raise ConfigError(f"strategy '{strategy}' for {org} must be one of: {', '.join(STRATEGIES)}")
        strategies[org] = strategy
        # An org's own token wins, then the GitHub App, then the shared token.
        token = env.get(f"GITHUB_TOKEN_{env_key(org)}", "") or ("" if app else env.get("GITHUB_TOKEN", ""))
        if not token and not app:
            raise ConfigError(f"no credential for {org}: set GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_B64, "
                              f"or GITHUB_TOKEN_{env_key(org)}, or GITHUB_TOKEN")
        tokens[org] = token or None

    default_kind = env.get("DEFAULT_KIND", "") or "full"
    if default_kind not in KINDS:
        raise ConfigError("DEFAULT_KIND must be full or lite")
    repo_kinds = {}
    for item in _split(env.get("REPO_KINDS", "")):
        slug, sep, kind = item.partition("=")
        if not sep or kind.strip() not in KINDS:
            raise ConfigError(f"REPO_KINDS: '{item}' must look like org/repo=full or org/repo=lite")
        repo_kinds[_slug(slug.strip(), "REPO_KINDS")] = kind.strip()
    exclude = {_slug(item, "EXCLUDE_REPOS") for item in _split(env.get("EXCLUDE_REPOS", ""))}

    labels = {"full": env.get("LABEL_FULL", "") or "udooh-full", "lite": env.get("LABEL_LITE", "") or "udooh-lite"}
    github_label = env.get("GITHUB_LABEL", "") or "ubuntu-latest"
    for label in (*labels.values(), github_label):
        if not LABEL_RE.match(label):
            raise ConfigError(f"label '{label}' may only contain letters, digits, dot, dash and underscore")
    variable = env.get("VARIABLE_NAME", "") or "RUNNER"
    if not VARIABLE_RE.match(variable):
        raise ConfigError("VARIABLE_NAME is not a valid Actions variable name")

    return Config(
        orgs=orgs, strategies=strategies, tokens=tokens, repo_kinds=repo_kinds,
        default_kind=default_kind, exclude=exclude, labels=labels, github_label=github_label,
        variable=variable,
        flip_after=_positive_int(env, "FLIP_AFTER_CHECKS", 3),
        reconcile_every=_positive_int(env, "RECONCILE_EVERY_CYCLES", 30),
        dry_run=(env.get("DRY_RUN", "") or "true").lower() != "false",
        included_minutes=_number(env, "GITHUB_INCLUDED_MINUTES", 2000),
        minutes_reserve=_number(env, "GITHUB_MINUTES_RESERVE", 100),
        state_file=env.get("STATE_FILE", "") or "/state/state.json",
        interval=_positive_int(env, "INTERVAL_SECONDS", 120),
        api=(env.get("GITHUB_API_URL", "") or "https://api.github.com").rstrip("/"),
        app=app,
    )


def _load_app(env: dict, orgs: list):
    app_id = env.get("GITHUB_APP_ID", "").strip()
    key_b64 = "".join(env.get("GITHUB_APP_PRIVATE_KEY_B64", "").split())   # base64 wrapped over lines is fine
    key_file = env.get("GITHUB_APP_PRIVATE_KEY_FILE", "").strip()
    if not (app_id or key_b64 or key_file):
        return None
    if key_b64 and key_file:
        raise ConfigError("set GITHUB_APP_PRIVATE_KEY_B64 or GITHUB_APP_PRIVATE_KEY_FILE, not both")
    if not app_id:
        raise ConfigError("a GitHub App private key is set but GITHUB_APP_ID is empty")
    if not app_id.isdigit():
        raise ConfigError("GITHUB_APP_ID must be the App's numeric ID, shown on the App's settings page")
    if not (key_b64 or key_file):
        raise ConfigError("GITHUB_APP_ID is set but there is no key: "
                          "set GITHUB_APP_PRIVATE_KEY_B64 or GITHUB_APP_PRIVATE_KEY_FILE")
    if key_file:
        source = "GITHUB_APP_PRIVATE_KEY_FILE"
        try:
            with open(key_file, "rb") as handle:
                pem = handle.read()
        except OSError:
            raise ConfigError(f"GITHUB_APP_PRIVATE_KEY_FILE: cannot read {key_file}") from None
    else:
        source = "GITHUB_APP_PRIVATE_KEY_B64"
        if key_b64.startswith("-----BEGIN"):
            raise ConfigError("GITHUB_APP_PRIVATE_KEY_B64 is not valid base64: it holds the PEM itself. "
                              "Encode the .pem file on one line: base64 -w0 app.pem")
        try:
            pem = base64.b64decode(key_b64, validate=True)
        except (binascii.Error, ValueError):
            raise ConfigError("GITHUB_APP_PRIVATE_KEY_B64 is not valid base64. "
                              "Encode the .pem file on one line: base64 -w0 app.pem") from None
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise ConfigError(f"{source} is not a PEM private key") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ConfigError(f"{source} is not an RSA private key; GitHub App keys are RSA")
    installations = {}
    for org in orgs:
        value = env.get(f"GITHUB_APP_INSTALLATION_ID_{env_key(org)}", "").strip()
        if value and not value.isdigit():
            raise ConfigError(f"GITHUB_APP_INSTALLATION_ID_{env_key(org)} must be a number")
        installations[org] = value or None
    return AppSettings(app_id=app_id, key=key, installations=installations)


def urllib_transport(method: str, url: str, headers: dict, body):
    """Returns (status, data) for any answer from GitHub. Raises NetworkError when there is none."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    parts = urllib.parse.urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        return error.code, None
    except urllib.error.URLError as error:
        raise NetworkError(method, path, f"{type(error.reason).__name__}: {error.reason}") from None
    except (http.client.HTTPException, OSError) as error:   # dropped, reset or timed out mid-request
        raise NetworkError(method, path, f"{type(error).__name__}: {error}") from None
    except ValueError:
        raise NetworkError(method, path, "the answer was not valid JSON") from None


def github_headers(bearer: str) -> dict:
    return {"Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "udooh-runner-switch"}


class AppAuth:
    """Turns the GitHub App's key into an installation token per org, and renews it before it expires."""

    RENEW_BEFORE = 300   # seconds before expires_at

    def __init__(self, api: str, app: AppSettings, transport=urllib_transport, now=time.time):
        self._api, self._app, self._transport, self._now = api, app, transport, now
        self._installations = dict(app.installations)
        self._from_env = {org for org, installation in app.installations.items() if installation}
        self._cache = {}   # org -> (token, expires at in epoch seconds); memory only, never saved

    def _jwt(self) -> str:
        issued = int(self._now())
        claims = {"iat": issued - 60, "exp": issued + 540, "iss": self._app.app_id}
        return jwt.encode(claims, self._app.key, algorithm="RS256")

    def _call(self, method: str, path: str, app_jwt: str):
        return self._transport(method, f"{self._api}{path}", github_headers(app_jwt), None)

    def token(self, org: str, refresh: bool = False) -> str:
        """The org's installation token: the cached one, or a new one when refresh is set or it has
        under RENEW_BEFORE seconds left."""
        cached = self._cache.get(org)
        if cached and not refresh and cached[1] - self._now() > self.RENEW_BEFORE:
            return cached[0]
        self._cache.pop(org, None)
        app_jwt = self._jwt()
        installation = self._installations.get(org)
        if not installation:
            status, data = self._call("GET", f"/orgs/{org}/installation", app_jwt)
            if status == 404:
                raise AppNotInstalled(f"GitHub App {self._app.app_id} is not installed on {org}")
            if status == 401:
                raise AuthError("GitHub rejected the App's sign-in (401): check GITHUB_APP_ID, "
                                "the private key and the server clock")
            if status != 200 or not isinstance(data, dict) or not data.get("id"):
                raise AuthError(f"could not find the App's installation on {org} (GitHub returned {status})")
            installation = str(data["id"])
            self._installations[org] = installation
        status, data = self._call("POST", f"/app/installations/{installation}/access_tokens", app_jwt)
        if status != 201 or not isinstance(data, dict) or not data.get("token"):
            if org not in self._from_env:
                self._installations.pop(org, None)   # the App may have been reinstalled: look it up again
            raise AuthError(f"could not get an installation token for {org} (GitHub returned {status})")
        try:
            expires = dt.datetime.fromisoformat(str(data.get("expires_at")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires = self._now() + 3600
        self._cache[org] = (data["token"], expires)
        return data["token"]


class GitHub:
    RETRY_PAUSE = 2                                  # seconds before the one retry after a network error
    REPEATABLE = ("GET", "PATCH", "PUT", "DELETE")   # safe to send twice; a POST that may have landed is not

    def __init__(self, api: str, token, transport=urllib_transport, sleep=time.sleep):
        """token is a string, or a function token(refresh) that returns a GitHub App installation token
        and mints a new one when refresh is True."""
        self.api, self._token, self._transport, self._sleep = api, token, transport, sleep

    def _send(self, method: str, path: str, body, refresh: bool):
        headers = github_headers(self._token(refresh) if callable(self._token) else self._token)
        if body is not None:
            headers["Content-Type"] = "application/json"
        return self._transport(method, f"{self.api}{path}", headers, body)

    def _attempt(self, method: str, path: str, body, refresh: bool):
        """One send, and one more after a network error when the request is safe to repeat."""
        try:
            return self._send(method, path, body, refresh)
        except NetworkError:
            if method not in self.REPEATABLE:
                raise
            self._sleep(self.RETRY_PAUSE)
            return self._send(method, path, body, refresh=False)

    def call(self, method: str, path: str, body=None):
        """Returns (status, data). Raises ApiError on anything but 2xx, and 404 on a read.
        A 404 on a write means the token cannot see the repo, so it is an error, never a success.
        With a GitHub App, a 401 mints a new installation token once and retries once.
        A network error is retried once for requests that are safe to repeat, then raises NetworkError."""
        status, data = self._attempt(method, path, body, refresh=False)
        if status == 401 and callable(self._token):
            status, data = self._attempt(method, path, body, refresh=True)
        if 200 <= status < 300 or (status == 404 and method == "GET"):
            return status, data
        raise ApiError(status, method, path)

    def paged(self, path: str, key=None) -> list:
        items, page = [], 1
        joiner = "&" if "?" in path else "?"
        while True:
            status, data = self.call("GET", f"{path}{joiner}per_page=100&page={page}")
            if status == 404:
                raise ApiError(404, "GET", path)
            batch = (data or {}).get(key, []) if key else (data or [])
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1


def runner_online(runners: list, label: str) -> bool:
    for runner in runners:
        names = {item.get("name") for item in runner.get("labels", [])}
        if runner.get("status") == "online" and label in names:
            return True
    return False


def minutes_used(gh: GitHub, org: str, today: dt.date):
    """Returns (minutes, None) for Actions minutes billed to the org this month,
    or (None, reason) when GitHub will not say."""
    try:
        status, data = gh.call("GET", f"/organizations/{org}/settings/billing/usage?year={today.year}&month={today.month}")
    except ApiError as error:
        return None, f"GitHub returned {error.status}"
    if status != 200 or not isinstance(data, dict):
        return None, f"GitHub returned {status}"
    total = 0.0
    for item in data.get("usageItems", []):
        if str(item.get("product", "")).lower() == "actions" and "minute" in str(item.get("unitType", "")).lower():
            total += float(item.get("quantity", 0) or 0)
    return total, None


def minutes_message(cfg: Config, org: str, used, reason) -> str:
    switch_at = cfg.included_minutes - cfg.minutes_reserve
    if used is None:
        hint = " (the token may need the organization permission 'Administration: Read')" \
            if reason in ("GitHub returned 403", "GitHub returned 404") else ""
        return f"WARNING: {org}: could not read Actions minutes, {reason}{hint}; treating them as available"
    if used < switch_at:
        return (f"{org}: Actions minutes {used:g} of {cfg.included_minutes:g} used this month, "
                f"{switch_at - used:g} left before the switch point ({switch_at:g})")
    return (f"{org}: Actions minutes {used:g} of {cfg.included_minutes:g} used this month, "
            f"past the switch point ({switch_at:g}): GitHub counts as out of minutes")


def describe_config(cfg: Config) -> list:
    """Startup lines: what each org will do, so the log shows the settings in force."""
    lines = []
    for org in cfg.orgs:
        lite = sorted(slug for slug, kind in cfg.repo_kinds.items() if kind == "lite" and slug.startswith(f"{org.lower()}/"))
        full = sorted(slug for slug, kind in cfg.repo_kinds.items() if kind == "full" and slug.startswith(f"{org.lower()}/"))
        lines.append(
            f"{org}: credential {credential(cfg, org)}; strategy {cfg.strategies[org]}; default kind {cfg.default_kind}; "
            f"full repos get {cfg.labels['full']}, lite repos get {cfg.labels['lite']}, GitHub means {cfg.github_label}; "
            f"listed lite: {', '.join(lite) or 'none'}; listed full: {', '.join(full) or 'none'}")
    lines.append(f"switch after {cfg.flip_after} checks in a row agree, every {cfg.interval}s; "
                 f"every repo is re-checked and listed every {cfg.reconcile_every} checks")
    return lines


def credential(cfg: Config, org: str) -> str:
    if cfg.tokens[org] is not None:
        return "token"
    installation = cfg.app.installations.get(org)
    return f"GitHub App {cfg.app.app_id}" + (f" (installation {installation})" if installation else "")


def where(target) -> str:
    return "the self-hosted runner" if target == "self" else "GitHub runners"


def decide(strategy: str, online: bool, has_minutes) -> str:
    """Returns 'self' or 'github'. has_minutes is True, False, or None when unknown."""
    if strategy == "self-hosted-only":
        return "self"
    if strategy == "github-only":
        return "github"
    if strategy == "self-hosted-first":
        # Fall back to GitHub only when the runner is down and GitHub is not known to be out of minutes.
        return "self" if online or has_minutes is False else "github"
    # github-first: stay on GitHub unless its minutes are known to be used up.
    return "self" if has_minutes is False else "github"


def settle(entry: dict, observed: str, flip_after: int):
    """Applies an observation. A new target is committed only after flip_after checks in a row agree."""
    if entry.get("committed") == observed:
        entry["pending"], entry["count"] = observed, 0
        return observed
    if entry.get("pending") == observed:
        entry["count"] = entry.get("count", 0) + 1
    else:
        entry["pending"], entry["count"] = observed, 1
    if entry["count"] >= flip_after:
        entry["committed"], entry["count"] = observed, 0
    return entry.get("committed")


def upsert_variable(gh: GitHub, slug: str, name: str, value: str, dry_run: bool) -> str:
    status, data = gh.call("GET", f"/repos/{slug}/actions/variables/{name}")
    if status == 404:
        if dry_run:
            return "would create"
        gh.call("POST", f"/repos/{slug}/actions/variables", {"name": name, "value": value})
        return "created"
    current = (data or {}).get("value")
    if current == value:
        return "unchanged"
    if dry_run:
        return f"would update from {current}"
    gh.call("PATCH", f"/repos/{slug}/actions/variables/{name}", {"name": name, "value": value})
    return f"updated from {current}"


def run_org(cfg: Config, org: str, gh: GitHub, state: dict, today: dt.date, log, full_check: bool) -> None:
    strategy = cfg.strategies[org]
    runners = gh.paged(f"/orgs/{org}/actions/runners", key="runners") if "first" in strategy else []
    online = {kind: runner_online(runners, cfg.labels[kind]) for kind in KINDS}

    # Minutes are read whenever the decision needs them, and on every full check (the first check
    # after a start is one) so the log shows usage. They are logged on full checks and on any change.
    has_minutes = None
    needs_minutes = strategy == "github-first" or (strategy == "self-hosted-first" and not all(online.values()))
    if needs_minutes or full_check:
        used, reason = minutes_used(gh, org, today)
        if used is not None:
            has_minutes = used < cfg.included_minutes - cfg.minutes_reserve
        status = "unknown" if used is None else ("available" if has_minutes else "spent")
        minutes_state = state.setdefault("minutes", {})
        if full_check or minutes_state.get(org) != status:
            log(minutes_message(cfg, org, used, reason))
        minutes_state[org] = status

    targets, decided_now = {}, False
    for kind in KINDS:
        entry = state["targets"].setdefault(f"{org}/{kind}", {})
        before = entry.get("committed")
        after = settle(entry, decide(strategy, online[kind], has_minutes), cfg.flip_after)
        targets[kind] = after
        if after != before:
            decided_now = True
            log(f"{org}: {kind} repos now use {where(after)}")
        elif entry.get("count", 0) and entry.get("pending") != after:
            waiting = "repos are left alone until then" if after is None else f"they stay on {where(after)} until then"
            log(f"{org}: {kind} repos: {entry['count']} of {cfg.flip_after} checks in a row say {where(entry['pending'])}, "
                f"{waiting}")

    # List every repo when a decision was just made or changed, and on full checks.
    list_all = full_check or decided_now
    counts = {"changed": 0, "unchanged": 0, "waiting": 0, "skipped": 0, "failed": 0}
    for repo in gh.paged(f"/orgs/{org}/repos?type=all"):
        slug = str(repo.get("full_name", "")).lower()
        if not SLUG_RE.match(slug):
            continue
        if slug in cfg.exclude or repo.get("archived") or repo.get("disabled"):
            counts["skipped"] += 1
            if list_all:
                log(f"{slug}: skipped ({'excluded' if slug in cfg.exclude else 'archived or disabled'})")
            continue
        kind = cfg.repo_kinds.get(slug, cfg.default_kind)
        target = targets[kind]
        if target is None:
            counts["waiting"] += 1
            if list_all:
                log(f"{slug}: {kind} repo, waiting until {cfg.flip_after} checks agree")
            continue
        value = cfg.labels[kind] if target == "self" else cfg.github_label
        if not list_all and state["repos"].get(slug) == value:
            counts["unchanged"] += 1
            continue
        try:
            result = upsert_variable(gh, slug, cfg.variable, value, cfg.dry_run)
        except ApiError as error:
            counts["failed"] += 1
            hint = " (the token cannot see this repo, or lacks 'Variables: Read and write' on it)" \
                if error.status in (403, 404) else ""
            log(f"ERROR: {slug}: could not set {cfg.variable}={value}, {error}{hint}")
            continue
        counts["unchanged" if result == "unchanged" else "changed"] += 1
        if result != "unchanged" or list_all:
            log(f"{slug}: {kind} repo, {cfg.variable}={value} ({result})")
        # In a dry run the state lives only in memory, so this just stops the plan repeating every check.
        state["repos"][slug] = value
    total = sum(counts.values())
    log(f"{org}: strategy {strategy}, full online={online['full']}, lite online={online['lite']}; "
        f"{total} repos: {counts['changed']} {'to change' if cfg.dry_run else 'changed'}, "
        f"{counts['unchanged']} already right, {counts['waiting']} waiting, {counts['skipped']} skipped"
        # Only name failures when there are some: log viewers colour any line with "failed" in it as an error.
        + (f", {counts['failed']} failed" if counts["failed"] else ""))


def run_cycle(cfg: Config, state: dict, make_client, today: dt.date, log) -> None:
    state.setdefault("targets", {})
    state.setdefault("repos", {})
    cycle = state.get("cycle", 0)
    full_check = cycle % cfg.reconcile_every == 0
    for org in cfg.orgs:
        try:
            run_org(cfg, org, make_client(org), state, today, log, full_check)
        except AppNotInstalled:
            log(f"ERROR: {org}: GitHub App not installed on this org")
        except (ApiError, AuthError) as error:
            log(f"ERROR: {org}: skipped this cycle, {error}")
    state["cycle"] = cycle + 1


def safe_cycle(cfg: Config, state: dict, make_client, today: dt.date, log) -> None:
    """run_cycle, but nothing it raises can stop the loop: the next check simply runs."""
    try:
        run_cycle(cfg, state, make_client, today, log)
    except Exception as error:   # the last line of defence, by design
        log(f"ERROR: this check stopped early, {type(error).__name__}: {error}; "
            f"the next check runs in {cfg.interval}s")


def client_factory(cfg: Config, transport=urllib_transport, now=time.time):
    """Returns make_client(org). Orgs with a token use it; the others share one AppAuth, so
    installation ids and tokens are cached across cycles."""
    auth = AppAuth(cfg.api, cfg.app, transport, now) if cfg.app else None

    def make_client(org: str) -> GitHub:
        token = cfg.tokens[org]
        if token is not None:
            return GitHub(cfg.api, token, transport)
        return GitHub(cfg.api, lambda refresh=False: auth.token(org, refresh), transport)

    return make_client


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    temp = f"{path}.tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    os.replace(temp, path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = parser.parse_args(argv)

    def log(message: str) -> None:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"{stamp} {message}", flush=True)

    try:
        cfg = load_config(dict(os.environ))
    except ConfigError as error:
        print(f"config error: {error}", file=sys.stderr)
        return 2
    if args.once and cfg.dry_run:
        cfg.flip_after = 1  # a one-off dry run shows the plan for what it sees right now

    log(f"mode: {'DRY RUN, nothing is written' if cfg.dry_run else 'LIVE'}; orgs: {', '.join(cfg.orgs)}; "
        f"excluded: {', '.join(sorted(cfg.exclude)) or 'none'}")
    for line in describe_config(cfg):
        log(line)
    make_client = client_factory(cfg)
    state = {} if cfg.dry_run else load_state(cfg.state_file)
    # A restart is the moment someone reads the log, so its first check lists every repo and the minutes.
    state["cycle"] = 0
    while True:
        today = dt.datetime.now(dt.timezone.utc).date()
        safe_cycle(cfg, state, make_client, today, log)
        if not cfg.dry_run:
            save_state(cfg.state_file, state)
        if args.once:
            return 0
        time.sleep(cfg.interval)


if __name__ == "__main__":
    sys.exit(main())
