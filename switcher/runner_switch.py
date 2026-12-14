#!/usr/bin/env python3
"""Keeps the RUNNER variable of every repo pointing at the right runner.

Per org it reads a strategy, checks whether the self-hosted runners are online,
and creates or updates one Actions variable per repo. It only ever touches that
one variable, and never on a repo listed in EXCLUDE_REPOS.

Standard library only. Configuration comes from environment variables, see .env.example.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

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


@dataclass
class Config:
    orgs: list
    strategies: dict          # org -> strategy
    tokens: dict              # org -> token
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

    default_strategy = env.get("RUNNER_STRATEGY", "") or "self-hosted-first"
    strategies, tokens = {}, {}
    for org in orgs:
        strategy = env.get(f"RUNNER_STRATEGY_{env_key(org)}", "") or default_strategy
        if strategy not in STRATEGIES:
            raise ConfigError(f"strategy '{strategy}' for {org} must be one of: {', '.join(STRATEGIES)}")
        strategies[org] = strategy
        token = env.get(f"GITHUB_TOKEN_{env_key(org)}", "") or env.get("GITHUB_TOKEN", "")
        if not token:
            raise ConfigError(f"no token for {org}: set GITHUB_TOKEN_{env_key(org)} or GITHUB_TOKEN")
        tokens[org] = token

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
    )


def urllib_transport(method: str, url: str, headers: dict, body):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as error:
        return error.code, None


class GitHub:
    def __init__(self, api: str, token: str, transport=urllib_transport):
        self.api, self._token, self._transport = api, token, transport

    def call(self, method: str, path: str, body=None):
        """Returns (status, data). Raises ApiError on anything but 2xx, and 404 on a read.
        A 404 on a write means the token cannot see the repo, so it is an error, never a success."""
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "udooh-runner-switch",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, data = self._transport(method, f"{self.api}{path}", headers, body)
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
        return f"{org}: could not read Actions minutes, {reason}{hint}; treating them as available"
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
            f"{org}: strategy {cfg.strategies[org]}; default kind {cfg.default_kind}; "
            f"full repos get {cfg.labels['full']}, lite repos get {cfg.labels['lite']}, GitHub means {cfg.github_label}; "
            f"listed lite: {', '.join(lite) or 'none'}; listed full: {', '.join(full) or 'none'}")
    lines.append(f"switch after {cfg.flip_after} checks in a row agree, every {cfg.interval}s; "
                 f"every repo is re-checked and listed every {cfg.reconcile_every} checks")
    return lines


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
            log(f"{slug}: could not set {cfg.variable}={value}, {error}{hint}")
            continue
        counts["unchanged" if result == "unchanged" else "changed"] += 1
        if result != "unchanged" or list_all:
            log(f"{slug}: {kind} repo, {cfg.variable}={value} ({result})")
        # In a dry run the state lives only in memory, so this just stops the plan repeating every check.
        state["repos"][slug] = value
    total = sum(counts.values())
    log(f"{org}: strategy {strategy}, full online={online['full']}, lite online={online['lite']}; "
        f"{total} repos: {counts['changed']} {'to change' if cfg.dry_run else 'changed'}, "
        f"{counts['unchanged']} already right, {counts['waiting']} waiting, {counts['skipped']} skipped, "
        f"{counts['failed']} failed")


def run_cycle(cfg: Config, state: dict, make_client, today: dt.date, log) -> None:
    state.setdefault("targets", {})
    state.setdefault("repos", {})
    cycle = state.get("cycle", 0)
    full_check = cycle % cfg.reconcile_every == 0
    for org in cfg.orgs:
        try:
            run_org(cfg, org, make_client(org), state, today, log, full_check)
        except ApiError as error:
            log(f"{org}: skipped this cycle, {error}")
    state["cycle"] = cycle + 1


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
    state = {} if cfg.dry_run else load_state(cfg.state_file)
    # A restart is the moment someone reads the log, so its first check lists every repo and the minutes.
    state["cycle"] = 0
    while True:
        today = dt.datetime.now(dt.timezone.utc).date()
        run_cycle(cfg, state, lambda org: GitHub(cfg.api, cfg.tokens[org]), today, log)
        if not cfg.dry_run:
            save_state(cfg.state_file, state)
        if args.once:
            return 0
        time.sleep(cfg.interval)


if __name__ == "__main__":
    sys.exit(main())
