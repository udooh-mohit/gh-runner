"""Tests for runner_switch. Run: python3 -m unittest -v   (from this folder, with requirements.txt installed)

No network and no wall clock: GitHub is a fake, the date and the clock are pinned.
The GitHub App tests sign with a throwaway RSA key and the fake checks every JWT against its public half.
"""
import base64
import datetime as dt
import http.client
import os
import re
import socket
import tempfile
import unittest
import urllib.error
from unittest import mock

import jwt as pyjwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

import runner_switch as rs

TODAY = dt.date(2026, 12, 14)
BASE_ENV = {"ORGS": "acme", "GITHUB_TOKEN": "test-token", "DRY_RUN": "false", "FLIP_AFTER_CHECKS": "1"}


class FakeGitHub:
    """In-memory GitHub. Records every request so tests can assert what was touched."""

    def __init__(self):
        self.runners = {}      # org -> list of (label, status)
        self.repos = {}        # org -> list of repo dicts
        self.variables = {}    # "org/repo" -> {name: value}
        self.usage = {}        # org -> list of usage items, or an int status to fail with
        self.fail = {}         # path prefix -> status
        self.requests = []
        self.tokens_seen = set()
        self.app_installations = {}   # org -> installation id the fake App is installed with
        self.app_id = None            # set with the App's public key and clock to accept App JWTs
        self.app_public_key = None
        self.now = None
        self.jwts_seen = []
        self.tokens_issued = []
        self.rejected_tokens = set()  # installation tokens GitHub answers with 401
        self.drops = {}               # (method, path prefix) -> times to drop the connection with no answer
        self.reject_every_token = False

    def jwt_is_valid(self, token):
        """A real signature check with the public key, then the claims against the pinned clock."""
        try:
            claims = pyjwt.decode(token, self.app_public_key, algorithms=["RS256"],
                                  options={"verify_exp": False, "verify_iat": False, "verify_nbf": False,
                                           "require": ["iat", "exp", "iss"]})
        except pyjwt.InvalidTokenError:
            return False
        self.jwts_seen.append(token)
        now = int(self.now())
        return claims["iss"] == self.app_id and claims["iat"] == now - 60 and claims["exp"] == now + 540

    def add_repo(self, org, name, **extra):
        self.repos.setdefault(org, []).append({"full_name": f"{org}/{name}", **extra})

    def transport(self, method, url, headers, body):
        path = url.replace("https://api.github.com", "")
        self.requests.append((method, path))
        for (drop_method, prefix), times in self.drops.items():
            if method == drop_method and path.startswith(prefix) and times:
                self.drops[(drop_method, prefix)] = times - 1
                raise rs.NetworkError(method, path, "RemoteDisconnected: Remote end closed connection without response")
        self.tokens_seen.add(headers["Authorization"])
        for prefix, status in self.fail.items():
            if path.startswith(prefix):
                return status, None
        bearer = headers["Authorization"].removeprefix("Bearer ")
        app_endpoint = re.match(r"^/orgs/([^/]+)/installation$", path) or re.match(
            r"^/app/installations/(\d+)/access_tokens$", path)
        if app_endpoint and not self.jwt_is_valid(bearer):
            return 401, None
        if not app_endpoint and (bearer in self.rejected_tokens or
                                 (self.reject_every_token and bearer in self.tokens_issued)):
            return 401, None
        match = re.match(r"^/orgs/([^/]+)/installation$", path)
        if match:
            installation = self.app_installations.get(match[1])
            return (200, {"id": installation}) if installation else (404, None)
        match = re.match(r"^/app/installations/(\d+)/access_tokens$", path)
        if match and method == "POST":
            if int(match[1]) not in self.app_installations.values():
                return 404, None
            token = f"ghs_fake{len(self.tokens_issued) + 1:04d}"
            self.tokens_issued.append(token)
            expires = dt.datetime.fromtimestamp(int(self.now()) + 3600, dt.timezone.utc)
            return 201, {"token": token, "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ")}
        page = int((re.search(r"[?&]page=(\d+)", path) or [0, 1])[1])
        window = slice((page - 1) * 100, page * 100)

        match = re.match(r"^/orgs/([^/]+)/actions/runners", path)
        if match:
            items = [{"status": status, "labels": [{"name": "self-hosted"}, {"name": label}]}
                     for label, status in self.runners.get(match[1], [])]
            return 200, {"runners": items[window]}
        match = re.match(r"^/orgs/([^/]+)/repos", path)
        if match:
            return 200, self.repos.get(match[1], [])[window]
        match = re.match(r"^/organizations/([^/]+)/settings/billing/usage", path)
        if match:
            usage = self.usage.get(match[1], 404)
            return (usage, None) if isinstance(usage, int) else (200, {"usageItems": usage})
        match = re.match(r"^/repos/([^/]+/[^/]+)/actions/variables(?:/([^/?]+))?$", path)
        if match:
            store = self.variables.setdefault(match[1], {})
            if method == "GET":
                return (200, {"name": match[2], "value": store[match[2]]}) if match[2] in store else (404, None)
            store[body["name"]] = body["value"]
            return (201 if method == "POST" else 204), None
        return 500, None

    def writes(self):
        return [request for request in self.requests if request[0] != "GET"]


class Base(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.logs = []

    def cycle(self, env=None, state=None, today=TODAY, client=None):
        cfg = rs.load_config({**BASE_ENV, **(env or {})})
        state = {} if state is None else state
        client = client or (lambda cfg, org: rs.GitHub(cfg.api, cfg.tokens[org], self.gh.transport))
        rs.run_cycle(cfg, state, lambda org: client(cfg, org), today, self.logs.append)
        return state


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = rs.load_config({"ORGS": "acme", "GITHUB_TOKEN": "t"})
        self.assertEqual(cfg.strategies, {"acme": "self-hosted-first"})
        self.assertTrue(cfg.dry_run)
        self.assertEqual((cfg.labels["full"], cfg.labels["lite"], cfg.github_label), ("udooh-full", "udooh-lite", "ubuntu-latest"))

    def test_per_org_strategy_and_token(self):
        cfg = rs.load_config({"ORGS": "acme,udooh-org", "GITHUB_TOKEN": "shared", "GITHUB_TOKEN_UDOOH_ORG": "own",
                              "RUNNER_STRATEGY": "github-only", "RUNNER_STRATEGY_UDOOH_ORG": "self-hosted-only"})
        self.assertEqual(cfg.strategies, {"acme": "github-only", "udooh-org": "self-hosted-only"})
        self.assertEqual(cfg.tokens, {"acme": "shared", "udooh-org": "own"})

    def test_repo_lists_are_lowercased(self):
        cfg = rs.load_config({"ORGS": "acme", "GITHUB_TOKEN": "t", "REPO_KINDS": "Acme/Site=lite, acme/api=full",
                              "EXCLUDE_REPOS": "Acme/Manual"})
        self.assertEqual(cfg.repo_kinds, {"acme/site": "lite", "acme/api": "full"})
        self.assertEqual(cfg.exclude, {"acme/manual"})

    def test_rejects_bad_input(self):
        bad = [
            {},                                              # no orgs
            {"ORGS": ""},
            {"ORGS": "acme"},                                # no token
            {"ORGS": "ac me", "GITHUB_TOKEN": "t"},
            {"ORGS": "acme/../x", "GITHUB_TOKEN": "t"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "RUNNER_STRATEGY": "fastest"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "DEFAULT_KIND": "huge"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "REPO_KINDS": "acme/site"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "REPO_KINDS": "acme/site=huge"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "EXCLUDE_REPOS": "site"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "EXCLUDE_REPOS": "acme/si te"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "EXCLUDE_REPOS": "acme/s​ite"},   # hidden zero-width space
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "EXCLUDE_REPOS": "аcme/site"},    # Cyrillic look-alike "a"
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "LABEL_FULL": "a b"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "LABEL_FULL": "x" * 65},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "VARIABLE_NAME": "1BAD"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "FLIP_AFTER_CHECKS": "0"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "INTERVAL_SECONDS": "soon"},
            {"ORGS": "acme", "GITHUB_TOKEN": "t", "GITHUB_INCLUDED_MINUTES": "-5"},
        ]
        for env in bad:
            with self.subTest(env=env), self.assertRaises(rs.ConfigError):
                rs.load_config(env)


class DecideTests(unittest.TestCase):
    def test_table(self):
        cases = [
            ("self-hosted-only", False, None, "self"),
            ("github-only", True, None, "github"),
            ("self-hosted-first", True, None, "self"),
            ("self-hosted-first", False, None, "github"),
            ("self-hosted-first", False, True, "github"),
            ("self-hosted-first", False, False, "self"),     # runner down and no minutes: queue, do not fail
            ("github-first", True, None, "github"),
            ("github-first", True, True, "github"),
            ("github-first", True, False, "self"),
            ("github-first", False, False, "self"),
        ]
        for strategy, online, minutes, expected in cases:
            with self.subTest(strategy=strategy, online=online, minutes=minutes):
                self.assertEqual(rs.decide(strategy, online, minutes), expected)


class SettleTests(unittest.TestCase):
    def test_commits_only_after_checks_in_a_row(self):
        entry = {}
        self.assertIsNone(rs.settle(entry, "self", 3))
        self.assertIsNone(rs.settle(entry, "self", 3))
        self.assertEqual(rs.settle(entry, "self", 3), "self")

    def test_a_blip_does_not_flip(self):
        entry = {"committed": "self"}
        self.assertEqual(rs.settle(entry, "github", 3), "self")
        self.assertEqual(rs.settle(entry, "github", 3), "self")
        self.assertEqual(rs.settle(entry, "self", 3), "self")      # runner came back, counter resets
        self.assertEqual(rs.settle(entry, "github", 3), "self")
        self.assertEqual(rs.settle(entry, "github", 3), "self")
        self.assertEqual(rs.settle(entry, "github", 3), "github")


class CycleTests(Base):
    def test_creates_updates_and_leaves_alone(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        for name in ("new", "stale", "same", "small"):
            self.gh.add_repo("acme", name)
        self.gh.variables["acme/stale"] = {"RUNNER": "ubuntu-latest"}
        self.gh.variables["acme/same"] = {"RUNNER": "udooh-full"}
        self.cycle({"REPO_KINDS": "acme/small=lite"})
        self.assertEqual(self.gh.variables["acme/new"], {"RUNNER": "udooh-full"})
        self.assertEqual(self.gh.variables["acme/stale"], {"RUNNER": "udooh-full"})
        self.assertEqual(self.gh.variables["acme/small"], {"RUNNER": "udooh-lite"})
        self.assertEqual(sorted(self.gh.writes()), [
            ("PATCH", "/repos/acme/stale/actions/variables/RUNNER"),
            ("POST", "/repos/acme/new/actions/variables"),
            ("POST", "/repos/acme/small/actions/variables"),
        ])

    def test_other_variables_are_never_touched(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "site")
        self.gh.variables["acme/site"] = {"API_URL": "keep-me"}
        self.cycle()
        self.assertEqual(self.gh.variables["acme/site"], {"API_URL": "keep-me", "RUNNER": "udooh-full"})

    def test_excluded_and_archived_repos_get_no_requests(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "Manual")
        self.gh.add_repo("acme", "old", archived=True)
        self.gh.add_repo("acme", "site")
        self.cycle({"EXCLUDE_REPOS": "acme/manual"})
        touched = [path for _, path in self.gh.requests if path.startswith("/repos/")]
        self.assertTrue(touched)
        self.assertTrue(all(path.startswith("/repos/acme/site/") for path in touched), touched)
        self.assertIn("acme/manual: skipped (excluded)", self.logs)
        self.assertIn("acme/old: skipped (archived or disabled)", self.logs)

    def test_dry_run_writes_nothing(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "site")
        self.cycle({"DRY_RUN": "true"})
        self.assertEqual(self.gh.writes(), [])
        self.assertIn("acme/site: full repo, RUNNER=udooh-full (would create)", self.logs)

    def test_falls_back_to_github_when_runner_is_offline(self):
        self.gh.runners["acme"] = [("udooh-full", "offline"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("acme", "site")
        self.cycle({"REPO_KINDS": "acme/site=lite"})
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "ubuntu-latest")
        self.assertEqual(self.gh.variables["acme/site"]["RUNNER"], "udooh-lite")

    def test_offline_runner_and_spent_minutes_keeps_self_hosted(self):
        self.gh.runners["acme"] = []
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 1950}]
        self.gh.add_repo("acme", "api")
        self.cycle()
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "udooh-full")

    def test_no_flip_until_enough_checks_agree(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        env = {"FLIP_AFTER_CHECKS": "3"}
        state = self.cycle(env)
        state = self.cycle(env, state)
        self.assertEqual(self.gh.writes(), [])
        state = self.cycle(env, state)
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "udooh-full")
        self.gh.runners["acme"] = []                         # one missed check while the runner restarts
        state = self.cycle(env, state)
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.cycle(env, state)
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "udooh-full")
        self.assertEqual(len(self.gh.writes()), 1)

    def test_settled_repos_are_not_re_read_until_the_full_check(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        env = {"RECONCILE_EVERY_CYCLES": "3"}
        state = self.cycle(env)
        self.gh.variables["acme/api"]["RUNNER"] = "hand-edited"
        self.gh.requests.clear()
        state = self.cycle(env, state)
        state = self.cycle(env, state)
        self.assertFalse([path for _, path in self.gh.requests if path.startswith("/repos/")])
        self.cycle(env, state)                               # cycle 3 is a full check
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "udooh-full")

    def test_github_first_switches_when_minutes_run_out(self):
        self.gh.add_repo("acme", "api")
        env = {"RUNNER_STRATEGY": "github-first"}
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 500},
                                 {"product": "Actions", "unitType": "GigabyteHours", "quantity": 99999},
                                 {"product": "Packages", "unitType": "Minutes", "quantity": 99999}]
        state = self.cycle(env)
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "ubuntu-latest")
        self.gh.usage["acme"] = [{"product": "actions", "unitType": "minutes", "quantity": 1900}]
        self.cycle(env, state)
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "udooh-full")

    def test_unreadable_minutes_count_as_available(self):
        self.gh.add_repo("acme", "api")
        self.gh.usage["acme"] = 403
        self.cycle({"RUNNER_STRATEGY": "github-first"})
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "ubuntu-latest")
        self.assertIn("WARNING: acme: could not read Actions minutes, GitHub returned 403 (the token may need the organization "
                      "permission 'Administration: Read'); treating them as available", self.logs)

    def test_billing_month_comes_from_the_given_date(self):
        self.gh.add_repo("acme", "api")
        self.cycle({"RUNNER_STRATEGY": "github-first"}, today=dt.date(2028, 2, 29))
        self.assertIn(("GET", "/organizations/acme/settings/billing/usage?year=2028&month=2"), self.gh.requests)

    def test_one_failing_org_does_not_stop_the_next(self):
        self.gh.fail["/orgs/broken/"] = 403
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.cycle({"ORGS": "broken,acme"})
        self.assertEqual(self.gh.variables["acme/api"]["RUNNER"], "udooh-full")
        self.assertTrue(any(line.startswith("ERROR: broken: skipped this cycle") for line in self.logs))

    def test_each_org_uses_its_own_token_and_tokens_are_not_logged(self):
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("udooh-org", "site")
        self.cycle({"ORGS": "acme,udooh-org", "GITHUB_TOKEN": "tok-shared", "GITHUB_TOKEN_UDOOH_ORG": "tok-own",
                    "RUNNER_STRATEGY": "self-hosted-only"})
        self.assertEqual(self.gh.tokens_seen, {"Bearer tok-shared", "Bearer tok-own"})
        self.assertFalse([line for line in self.logs if "tok-" in line])

    def test_reads_every_page_of_repos(self):
        for index in range(205):
            self.gh.add_repo("acme", f"r{index}")
        self.cycle({"RUNNER_STRATEGY": "github-only"})
        self.assertEqual(len(self.gh.variables), 205)


class LogTests(Base):
    BOTH_ONLINE = [("udooh-full", "online"), ("udooh-lite", "online")]

    def test_first_check_logs_minutes_even_when_the_decision_does_not_need_them(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 1234}]
        self.cycle()
        self.assertIn("acme: Actions minutes 1234 of 2000 used this month, 666 left before the switch point (1900)",
                      self.logs)

    def test_spent_minutes_are_named(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 1950.5}]
        self.cycle()
        self.assertIn("acme: Actions minutes 1950.5 of 2000 used this month, past the switch point (1900): "
                      "GitHub counts as out of minutes", self.logs)

    def test_minutes_are_logged_on_full_checks_and_changes_only(self):
        self.gh.runners["acme"] = [("udooh-full", "online")]   # lite offline, so minutes are read every check
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 100}]
        env = {"RECONCILE_EVERY_CYCLES": "10"}
        state = self.cycle(env)
        state = self.cycle(env, state)
        state = self.cycle(env, state)
        self.assertEqual(len([line for line in self.logs if "Actions minutes" in line]), 1)
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 1999}]
        self.cycle(env, state)
        self.assertEqual(len([line for line in self.logs if "Actions minutes" in line]), 2)

    def test_waiting_checks_and_repos_are_logged_then_every_repo_is_listed(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("acme", "same")
        self.gh.variables["acme/same"] = {"RUNNER": "udooh-full"}
        env = {"FLIP_AFTER_CHECKS": "3"}
        state = self.cycle(env)
        self.assertIn("acme: full repos: 1 of 3 checks in a row say the self-hosted runner, repos are left alone until then",
                      self.logs)
        self.assertIn("acme/api: full repo, waiting until 3 checks agree", self.logs)
        state = self.cycle(env, state)
        self.assertIn("acme: full repos: 2 of 3 checks in a row say the self-hosted runner, repos are left alone until then",
                      self.logs)
        self.cycle(env, state)
        self.assertIn("acme: full repos now use the self-hosted runner", self.logs)
        self.assertIn("acme/api: full repo, RUNNER=udooh-full (created)", self.logs)
        self.assertIn("acme/same: full repo, RUNNER=udooh-full (unchanged)", self.logs)
        self.assertIn("acme: strategy self-hosted-first, full online=True, lite online=True; "
                      "2 repos: 1 changed, 1 already right, 0 waiting, 0 skipped", self.logs)

    def test_a_pending_switch_away_from_the_runner_is_logged(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "api")
        env = {"FLIP_AFTER_CHECKS": "3"}
        state = {"targets": {"acme/full": {"committed": "self"}, "acme/lite": {"committed": "self"}}, "cycle": 1}
        self.gh.runners["acme"] = [("udooh-lite", "online")]
        self.cycle(env, state)
        self.assertIn("acme: full repos: 1 of 3 checks in a row say GitHub runners, "
                      "they stay on the self-hosted runner until then", self.logs)

    def test_dry_run_plan_is_not_repeated_every_check(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "site")
        env = {"DRY_RUN": "true", "RECONCILE_EVERY_CYCLES": "10"}
        state = self.cycle(env)
        self.cycle(env, state)
        self.assertEqual(self.logs.count("acme/site: full repo, RUNNER=udooh-full (would create)"), 1)
        self.assertTrue(self.logs[-1].endswith("0 to change, 1 already right, 0 waiting, 0 skipped"), self.logs[-1])

    def test_a_write_the_token_cannot_make_is_reported_not_claimed(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "hidden")
        self.gh.add_repo("acme", "site")
        self.gh.fail["/repos/acme/hidden/actions/variables"] = 404   # what GitHub answers when the token cannot see it
        state = self.cycle()
        self.assertNotIn("acme/hidden: full repo, RUNNER=udooh-full (created)", self.logs)
        self.assertIn("ERROR: acme/hidden: could not set RUNNER=udooh-full, GitHub API POST /repos/acme/hidden/actions/variables "
                      "returned 404 (the token cannot see this repo, or lacks 'Variables: Read and write' on it)", self.logs)
        self.assertEqual(self.gh.variables["acme/site"], {"RUNNER": "udooh-full"})   # the next repo still gets done
        self.assertNotIn("acme/hidden", state["repos"])                              # and the failed one is retried
        self.assertTrue(self.logs[-1].endswith("1 changed, 0 already right, 0 waiting, 0 skipped, 1 failed"), self.logs[-1])

    def test_a_clean_run_has_no_words_log_viewers_flag_as_problems(self):
        # Dokploy and similar viewers colour a line red or orange when it contains words like these,
        # so a run where nothing went wrong must not contain them anywhere.
        flagged = re.compile(r"\b(error|err|fail\w*|exception|fatal|critical|panic|warn\w*)\b", re.IGNORECASE)
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.usage["acme"] = [{"product": "Actions", "unitType": "Minutes", "quantity": 1999}]
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("acme", "same")
        self.gh.add_repo("acme", "manual")
        self.gh.add_repo("acme", "old", archived=True)
        self.gh.variables["acme/same"] = {"RUNNER": "udooh-full"}
        env = {"FLIP_AFTER_CHECKS": "3", "EXCLUDE_REPOS": "acme/manual", "REPO_KINDS": "acme/api=lite"}
        cfg = rs.load_config({**BASE_ENV, **env})
        lines = list(rs.describe_config(cfg))
        state = self.cycle(env)
        for _ in range(3):
            state = self.cycle(env, state)
        lines += self.logs
        self.assertTrue(any("now use" in line for line in lines))           # the run did reach a decision
        self.assertEqual([line for line in lines if flagged.search(line)], [])

    def test_problems_start_with_error(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "hidden")
        self.gh.fail["/repos/acme/hidden/actions/variables"] = 404
        self.gh.fail["/orgs/broken/"] = 403
        self.cycle({"ORGS": "broken,acme"})
        problems = [line for line in self.logs if "could not set" in line or "skipped this cycle" in line]
        self.assertEqual(len(problems), 2, self.logs)
        self.assertTrue(all(line.startswith("ERROR: ") for line in problems), problems)
        self.assertTrue(self.logs[-1].endswith(", 1 failed"), self.logs[-1])

    def test_startup_lines_show_the_settings(self):
        cfg = rs.load_config({**BASE_ENV, "ORGS": "acme,udooh-org", "REPO_KINDS": "acme/site=lite,udooh-org/api=full"})
        lines = rs.describe_config(cfg)
        self.assertEqual(lines[0], "acme: credential token; strategy self-hosted-first; default kind full; full repos get udooh-full, "
                                   "lite repos get udooh-lite, GitHub means ubuntu-latest; "
                                   "listed lite: acme/site; listed full: none")
        self.assertIn("listed full: udooh-org/api", lines[1])
        self.assertEqual(lines[2], "switch after 1 checks in a row agree, every 120s; "
                                   "every repo is re-checked and listed every 30 checks")


NOON = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.timezone.utc).timestamp()


def new_rsa_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption())
    return pem, key.public_key()


class AppBase(unittest.TestCase):
    """A throwaway App key per test, a fake GitHub that verifies its JWTs, and a pinned clock."""

    def setUp(self):
        self.pem, public_key = new_rsa_pem()
        self.key_b64 = base64.b64encode(self.pem).decode()
        self.clock = NOON
        self.gh = FakeGitHub()
        self.gh.app_id, self.gh.app_public_key, self.gh.now = "12345", public_key, lambda: self.clock
        self.gh.app_installations["acme"] = 42
        self.logs = []
        self.env = {"ORGS": "acme", "GITHUB_APP_ID": "12345", "GITHUB_APP_PRIVATE_KEY_B64": self.key_b64,
                    "DRY_RUN": "false", "FLIP_AFTER_CHECKS": "1"}

    def clients(self, **env):
        cfg = rs.load_config({**self.env, **env})
        return cfg, rs.client_factory(cfg, self.gh.transport, lambda: self.clock)

    def cycles(self, count=1, state=None, **env):
        cfg, make_client = self.clients(**env)
        state = {} if state is None else state
        for _ in range(count):
            rs.run_cycle(cfg, state, make_client, TODAY, self.logs.append)
        return cfg, state

    def secrets(self):
        body = [line for line in self.pem.decode().splitlines() if "-----" not in line]
        return [self.key_b64, *body, *self.gh.jwts_seen, *self.gh.tokens_issued]


class AppConfigTests(AppBase):
    def test_app_is_used_when_set(self):
        cfg = rs.load_config(self.env)
        self.assertEqual(cfg.tokens, {"acme": None})
        self.assertEqual((cfg.app.app_id, cfg.app.installations), ("12345", {"acme": None}))
        self.assertEqual(rs.credential(cfg, "acme"), "GitHub App 12345")

    def test_key_can_come_from_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "app.pem")
            with open(path, "wb") as handle:
                handle.write(self.pem)
            env = {**self.env, "GITHUB_APP_PRIVATE_KEY_FILE": path}
            del env["GITHUB_APP_PRIVATE_KEY_B64"]
            cfg = rs.load_config(env)
        self.assertEqual(cfg.app.app_id, "12345")

    def test_wrapped_base64_is_accepted(self):
        wrapped = "\n".join(self.key_b64[i:i + 76] for i in range(0, len(self.key_b64), 76))
        self.assertEqual(rs.load_config({**self.env, "GITHUB_APP_PRIVATE_KEY_B64": wrapped}).app.app_id, "12345")

    def test_org_token_beats_app_and_app_beats_shared_token(self):
        cfg = rs.load_config({**self.env, "ORGS": "acme,udooh-org", "GITHUB_TOKEN": "shared",
                              "GITHUB_TOKEN_UDOOH_ORG": "own"})
        self.assertEqual(cfg.tokens, {"acme": None, "udooh-org": "own"})

    def test_installation_id_per_org(self):
        cfg = rs.load_config({**self.env, "GITHUB_APP_INSTALLATION_ID_ACME": "777"})
        self.assertEqual(cfg.app.installations, {"acme": "777"})
        self.assertEqual(rs.credential(cfg, "acme"), "GitHub App 12345 (installation 777)")

    def test_no_credential_names_the_org(self):
        with self.assertRaises(rs.ConfigError) as caught:
            rs.load_config({"ORGS": "acme,udooh-org", "GITHUB_TOKEN_ACME": "t"})
        self.assertIn("udooh-org", str(caught.exception))

    def test_config_errors_say_what_is_wrong_without_echoing_the_key(self):
        ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        junk_pem = b"-----BEGIN RSA PRIVATE KEY-----\nTUlJRXBRSUJBQUtDQVFFQXNlY3JldA==\n-----END RSA PRIVATE KEY-----\n"
        missing = os.path.join(tempfile.gettempdir(), "no-such-dir-switcher-test", "app.pem")
        cases = [
            ({"GITHUB_APP_ID": "my-app"}, "GITHUB_APP_ID"),
            ({"GITHUB_APP_ID": ""}, "GITHUB_APP_ID"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": ""}, "GITHUB_APP_PRIVATE_KEY"),
            ({"GITHUB_APP_PRIVATE_KEY_FILE": "/run/secrets/app.pem"}, "both"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": "not*base64!" + self.key_b64[:40]}, "not valid base64"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": self.pem.decode()}, "not valid base64"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": base64.b64encode(b"hello there").decode()}, "not a PEM private key"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": base64.b64encode(junk_pem).decode()}, "not a PEM private key"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": base64.b64encode(ec_pem).decode()}, "not an RSA private key"),
            ({"GITHUB_APP_PRIVATE_KEY_B64": "", "GITHUB_APP_PRIVATE_KEY_FILE": missing}, "cannot read"),
            ({"GITHUB_APP_INSTALLATION_ID_ACME": "abc"}, "GITHUB_APP_INSTALLATION_ID_ACME"),
        ]
        for extra, expected in cases:
            with self.subTest(extra=sorted(extra)):
                with self.assertRaises(rs.ConfigError) as caught:
                    rs.load_config({**self.env, **extra})
                message = str(caught.exception)
                self.assertIn(expected, message)
                for secret in [*self.secrets(), "TUlJRXBRSUJBQUtDQVFFQXNlY3JldA", self.key_b64[:40]]:
                    self.assertNotIn(secret, message)

    def test_config_repr_holds_no_key(self):
        cfg = rs.load_config(self.env)
        for secret in self.secrets():
            self.assertNotIn(secret, repr(cfg))


class AppAuthTests(AppBase):
    def lookups(self):
        return sum(1 for request in self.gh.requests if request == ("GET", "/orgs/acme/installation"))

    def test_token_is_minted_once_and_reused_across_cycles(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.cycles(3)
        self.assertEqual(self.gh.tokens_issued, ["ghs_fake0001"])
        self.assertEqual(self.lookups(), 1)
        self.assertIn("Bearer ghs_fake0001", self.gh.tokens_seen)
        self.assertEqual(self.gh.variables["acme/api"], {"RUNNER": "udooh-full"})

    def test_refreshes_only_when_under_five_minutes_to_expiry(self):
        cfg, make_client = self.clients()
        client = make_client("acme")
        client.call("GET", "/orgs/acme/actions/runners")
        self.clock = NOON + 3600 - 301                       # 5 min 1 s left: keep it
        client.call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(len(self.gh.tokens_issued), 1)
        self.clock = NOON + 3600 - 299                       # under 5 min left: mint a new one
        client.call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(self.gh.tokens_issued, ["ghs_fake0001", "ghs_fake0002"])
        self.assertEqual(self.lookups(), 1)                  # the installation id is cached

    def test_a_401_refreshes_once_and_retries_once(self):
        cfg, make_client = self.clients()
        client = make_client("acme")
        client.call("GET", "/orgs/acme/actions/runners")
        self.gh.rejected_tokens.add("ghs_fake0001")          # revoked on GitHub's side, not expired
        status, _ = client.call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(status, 200)
        self.assertEqual(self.gh.tokens_issued, ["ghs_fake0001", "ghs_fake0002"])

    def test_a_second_401_raises_after_exactly_one_refresh(self):
        cfg, make_client = self.clients()
        self.gh.reject_every_token = True
        with self.assertRaises(rs.ApiError) as caught:
            make_client("acme").call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(len(self.gh.tokens_issued), 2)
        self.assertEqual(self.gh.requests.count(("GET", "/orgs/acme/actions/runners")), 2)

    def test_a_plain_token_is_not_retried(self):
        cfg, make_client = self.clients(ORGS="acme", GITHUB_TOKEN_ACME="tok-plain")
        self.gh.rejected_tokens.add("tok-plain")
        with self.assertRaises(rs.ApiError):
            make_client("acme").call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(self.gh.requests.count(("GET", "/orgs/acme/actions/runners")), 1)
        self.assertEqual(self.gh.tokens_issued, [])

    def test_org_token_overrides_the_app_for_that_org_only(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.runners["udooh-org"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("udooh-org", "site")
        self.cycles(ORGS="acme,udooh-org", GITHUB_TOKEN_UDOOH_ORG="tok-own")
        self.assertNotIn(("GET", "/orgs/udooh-org/installation"), self.gh.requests)
        self.assertEqual(self.gh.tokens_seen - {f"Bearer {jwt}" for jwt in self.gh.jwts_seen},
                         {"Bearer ghs_fake0001", "Bearer tok-own"})
        self.assertEqual(self.gh.variables["udooh-org/site"], {"RUNNER": "udooh-full"})
        self.assertEqual(self.gh.variables["acme/api"], {"RUNNER": "udooh-full"})

    def test_installation_id_from_env_skips_the_lookup(self):
        self.gh.app_installations["acme"] = 777
        cfg, make_client = self.clients(GITHUB_APP_INSTALLATION_ID_ACME="777")
        make_client("acme").call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(self.lookups(), 0)
        self.assertIn(("POST", "/app/installations/777/access_tokens"), self.gh.requests)

    def test_app_not_installed_skips_that_org_and_the_others_run(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("other", "site")
        self.cycles(ORGS="other,acme")
        self.assertIn("ERROR: other: GitHub App not installed on this org", self.logs)
        self.assertNotIn("other/site", self.gh.variables)
        self.assertEqual(self.gh.variables["acme/api"], {"RUNNER": "udooh-full"})

    def test_the_jwt_is_signed_with_the_key_and_names_the_app(self):
        cfg, make_client = self.clients()
        make_client("acme").call("GET", "/orgs/acme/actions/runners")
        self.assertTrue(self.gh.jwts_seen)                   # the fake verified at least one signature
        claims = pyjwt.decode(self.gh.jwts_seen[0], self.gh.app_public_key, algorithms=["RS256"],
                              options={"verify_exp": False, "verify_iat": False})
        self.assertEqual(claims, {"iat": int(NOON) - 60, "exp": int(NOON) + 540, "iss": "12345"})

    def test_a_jwt_from_another_key_is_refused(self):
        _, other_public = new_rsa_pem()
        self.gh.app_public_key = other_public
        self.gh.runners["acme"] = [("udooh-full", "online")]
        self.cycles()
        self.assertTrue(any(line.startswith("ERROR: acme: skipped this cycle") and "401" in line for line in self.logs),
                        self.logs)

    def test_secrets_never_reach_logs_errors_or_state(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("other", "site")
        cfg, state = self.cycles(2, ORGS="other,acme", DRY_RUN="false")
        errors = []
        self.gh.reject_every_token = True
        try:
            rs.client_factory(cfg, self.gh.transport, lambda: self.clock)("acme").call("GET", "/orgs/acme/repos")
        except rs.ApiError as error:
            errors.append(str(error))
        _, other_key = new_rsa_pem()
        self.gh.app_public_key = other_key                    # make the App sign-in itself fail
        try:
            rs.client_factory(cfg, self.gh.transport, lambda: self.clock)("acme").call("GET", "/orgs/acme/repos")
        except (rs.ApiError, rs.AuthError) as error:
            errors.append(str(error))
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            rs.save_state(path, state)
            with open(path, encoding="utf-8") as handle:
                saved = handle.read()
        self.assertEqual(len(errors), 2)
        self.assertTrue(self.gh.jwts_seen and self.gh.tokens_issued)
        haystack = "\n".join([*self.logs, *errors, saved])
        for secret in self.secrets():
            self.assertNotIn(secret, haystack)


class NetworkTests(Base):
    BOTH_ONLINE = [("udooh-full", "online"), ("udooh-lite", "online")]

    def client(self):
        return rs.GitHub("https://api.github.com", "tok", self.gh.transport, sleep=lambda seconds: None)

    def test_the_transport_turns_a_dropped_connection_into_a_network_error(self):
        failures = [http.client.RemoteDisconnected("Remote end closed connection without response"),
                    urllib.error.URLError(socket.gaierror("Name or service not known")),
                    TimeoutError("timed out"),
                    ConnectionResetError("reset by peer")]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with mock.patch("urllib.request.urlopen", side_effect=failure), \
                        self.assertRaises(rs.NetworkError) as caught:
                    rs.urllib_transport("GET", "https://api.github.com/orgs/acme/repos?page=1",
                                        {"Authorization": "Bearer tok-secret"}, None)
                self.assertIsInstance(caught.exception, rs.ApiError)    # handled wherever API errors are
                self.assertIn("GET /orgs/acme/repos", str(caught.exception))
                self.assertNotIn("tok-secret", str(caught.exception))

    def test_a_read_or_update_is_retried_once(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.drops[("GET", "/orgs/acme/actions/runners")] = 1
        status, _ = self.client().call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(status, 200)
        self.assertEqual(self.gh.requests.count(("GET", "/orgs/acme/actions/runners")), 2)
        self.gh.variables["acme/api"] = {"RUNNER": "old"}
        self.gh.drops[("PATCH", "/repos/acme/api/")] = 1
        self.client().call("PATCH", "/repos/acme/api/actions/variables/RUNNER", {"name": "RUNNER", "value": "new"})
        self.assertEqual(self.gh.variables["acme/api"], {"RUNNER": "new"})

    def test_a_second_drop_raises_and_a_create_is_never_repeated(self):
        self.gh.drops[("GET", "/orgs/acme/actions/runners")] = 2
        with self.assertRaises(rs.NetworkError):
            self.client().call("GET", "/orgs/acme/actions/runners")
        self.assertEqual(self.gh.requests.count(("GET", "/orgs/acme/actions/runners")), 2)
        self.gh.drops[("POST", "/repos/acme/api/")] = 1
        with self.assertRaises(rs.NetworkError):
            self.client().call("POST", "/repos/acme/api/actions/variables", {"name": "RUNNER", "value": "x"})
        self.assertEqual(self.gh.requests.count(("POST", "/repos/acme/api/actions/variables")), 1)

    def test_a_dropped_write_fails_that_repo_only(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        for name in ("api", "site"):
            self.gh.add_repo("acme", name)
            self.gh.variables[f"acme/{name}"] = {"RUNNER": "old"}
        self.gh.drops[("PATCH", "/repos/acme/api/")] = 2           # fails twice: retried once, then given up
        state = self.cycle(client=lambda cfg, org: rs.GitHub(cfg.api, cfg.tokens[org], self.gh.transport,
                                                              sleep=lambda seconds: None))
        self.assertEqual(self.gh.variables["acme/site"], {"RUNNER": "udooh-full"})
        self.assertTrue(any(line.startswith("ERROR: acme/api: could not set RUNNER=udooh-full, network error")
                            for line in self.logs), self.logs)
        self.assertNotIn("acme/api", state["repos"])                 # tried again next check
        self.assertTrue(self.logs[-1].endswith(", 1 failed"), self.logs[-1])

    def test_a_dropped_org_read_skips_that_org_and_the_next_runs(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "api")
        self.gh.drops[("GET", "/orgs/broken/")] = 99
        self.cycle({"ORGS": "broken,acme"}, client=lambda cfg, org: rs.GitHub(
            cfg.api, cfg.tokens[org], self.gh.transport, sleep=lambda seconds: None))
        self.assertTrue(any(line.startswith("ERROR: broken: skipped this cycle, network error") for line in self.logs),
                        self.logs)
        self.assertEqual(self.gh.variables["acme/api"], {"RUNNER": "udooh-full"})

    def test_anything_unexpected_is_logged_and_the_loop_goes_on(self):
        cfg = rs.load_config(BASE_ENV)

        def broken(org):
            raise RuntimeError("something nobody planned for")

        rs.safe_cycle(cfg, {}, broken, TODAY, self.logs.append)
        self.assertEqual(len(self.logs), 1)
        self.assertTrue(self.logs[0].startswith("ERROR: this check stopped early, RuntimeError: something nobody "
                                                "planned for"), self.logs)


if __name__ == "__main__":
    unittest.main()
