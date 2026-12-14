"""Tests for runner_switch. Run: python3 -m unittest -v   (from this folder)

No network and no wall clock: GitHub is a fake, the date is pinned.
"""
import base64
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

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
        self.tokens_issued = 0

    def add_repo(self, org, name, **extra):
        self.repos.setdefault(org, []).append({"full_name": f"{org}/{name}", **extra})

    def transport(self, method, url, headers, body):
        path = url.replace("https://api.github.com", "")
        self.requests.append((method, path))
        self.tokens_seen.add(headers["Authorization"])
        for prefix, status in self.fail.items():
            if path.startswith(prefix):
                return status, None
        match = re.match(r"^/orgs/([^/]+)/installation$", path)
        if match:
            assert headers["Authorization"].count(".") == 2, "installation lookup must use the App JWT"
            installation = self.app_installations.get(match[1])
            return (200, {"id": installation}) if installation else (404, None)
        match = re.match(r"^/app/installations/(\d+)/access_tokens$", path)
        if match and method == "POST":
            assert headers["Authorization"].count(".") == 2, "token exchange must use the App JWT"
            if int(match[1]) not in self.app_installations.values():
                return 404, None
            self.tokens_issued += 1
            return 201, {"token": f"inst-{match[1]}-{self.tokens_issued}", "expires_at": "2026-12-14T13:00:00Z"}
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

    def cycle(self, env=None, state=None, today=TODAY):
        cfg = rs.load_config({**BASE_ENV, **(env or {})})
        state = {} if state is None else state
        rs.run_cycle(cfg, state, lambda org: rs.GitHub(cfg.api, cfg.tokens[org], self.gh.transport), today, self.logs.append)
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
        self.assertIn("acme: could not read Actions minutes, GitHub returned 403 (the token may need the organization "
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
        self.assertTrue(any(line.startswith("broken: skipped this cycle") for line in self.logs))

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
                      "2 repos: 1 changed, 1 already right, 0 waiting, 0 skipped, 0 failed", self.logs)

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
        self.assertTrue(self.logs[-1].endswith("0 to change, 1 already right, 0 waiting, 0 skipped, 0 failed"), self.logs[-1])

    def test_a_write_the_token_cannot_make_is_reported_not_claimed(self):
        self.gh.runners["acme"] = self.BOTH_ONLINE
        self.gh.add_repo("acme", "hidden")
        self.gh.add_repo("acme", "site")
        self.gh.fail["/repos/acme/hidden/actions/variables"] = 404   # what GitHub answers when the token cannot see it
        state = self.cycle()
        self.assertNotIn("acme/hidden: full repo, RUNNER=udooh-full (created)", self.logs)
        self.assertIn("acme/hidden: could not set RUNNER=udooh-full, GitHub API POST /repos/acme/hidden/actions/variables "
                      "returned 404 (the token cannot see this repo, or lacks 'Variables: Read and write' on it)", self.logs)
        self.assertEqual(self.gh.variables["acme/site"], {"RUNNER": "udooh-full"})   # the next repo still gets done
        self.assertNotIn("acme/hidden", state["repos"])                              # and the failed one is retried
        self.assertTrue(self.logs[-1].endswith("1 changed, 0 already right, 0 waiting, 0 skipped, 1 failed"), self.logs[-1])

    def test_startup_lines_show_the_settings(self):
        cfg = rs.load_config({**BASE_ENV, "ORGS": "acme,udooh-org", "REPO_KINDS": "acme/site=lite,udooh-org/api=full"})
        lines = rs.describe_config(cfg)
        self.assertEqual(lines[0], "acme: credential token; strategy self-hosted-first; default kind full; full repos get udooh-full, "
                                   "lite repos get udooh-lite, GitHub means ubuntu-latest; "
                                   "listed lite: acme/site; listed full: none")
        self.assertIn("listed full: udooh-org/api", lines[1])
        self.assertEqual(lines[2], "switch after 1 checks in a row agree, every 120s; "
                                   "every repo is re-checked and listed every 30 checks")


FAKE_KEY = b"-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n-----END RSA PRIVATE KEY-----\n"
FAKE_KEY_B64 = base64.b64encode(FAKE_KEY).decode()
APP_ENV = {"ORGS": "acme", "GITHUB_APP_ID": "12345", "GITHUB_APP_PRIVATE_KEY_B64": FAKE_KEY_B64,
           "DRY_RUN": "false", "FLIP_AFTER_CHECKS": "1"}
NOON = dt.datetime(2026, 12, 14, 12, 0, tzinfo=dt.timezone.utc).timestamp()


def fake_signer(key, data):
    assert key == FAKE_KEY
    return b"sig:" + data[-8:]


class AppConfigTests(unittest.TestCase):
    def test_app_is_used_when_set(self):
        cfg = rs.load_config(APP_ENV)
        self.assertEqual(cfg.tokens, {"acme": None})
        self.assertEqual((cfg.app.app_id, cfg.app.key, cfg.app.installations), ("12345", FAKE_KEY, {"acme": None}))
        self.assertEqual(rs.credential(cfg, "acme"), "GitHub App 12345")

    def test_org_token_beats_app_and_app_beats_shared_token(self):
        cfg = rs.load_config({**APP_ENV, "ORGS": "acme,udooh-org", "GITHUB_TOKEN": "shared", "GITHUB_TOKEN_UDOOH_ORG": "own"})
        self.assertEqual(cfg.tokens, {"acme": None, "udooh-org": "own"})

    def test_installation_id_per_org(self):
        cfg = rs.load_config({**APP_ENV, "GITHUB_APP_INSTALLATION_ID_ACME": "777"})
        self.assertEqual(cfg.app.installations, {"acme": "777"})
        self.assertEqual(rs.credential(cfg, "acme"), "GitHub App 12345 (installation 777)")

    def test_rejects_bad_app_settings(self):
        bad = [
            {"GITHUB_APP_PRIVATE_KEY_B64": ""},                       # id without key
            {"GITHUB_APP_ID": ""},                                    # key without id
            {"GITHUB_APP_ID": "my-app"},
            {"GITHUB_APP_PRIVATE_KEY_B64": "not base64!"},
            {"GITHUB_APP_PRIVATE_KEY_B64": base64.b64encode(b"hello").decode()},
            {"GITHUB_APP_INSTALLATION_ID_ACME": "abc"},
        ]
        for extra in bad:
            with self.subTest(extra=extra), self.assertRaises(rs.ConfigError) as caught:
                rs.load_config({**APP_ENV, **extra})
            self.assertNotIn(FAKE_KEY_B64, str(caught.exception))


class AppAuthTests(unittest.TestCase):
    def setUp(self):
        self.gh = FakeGitHub()
        self.gh.app_installations["acme"] = 42
        self.now = NOON
        self.cfg = rs.load_config(APP_ENV)
        self.auth = rs.AppAuth(self.cfg.api, self.cfg.app, self.gh.transport, fake_signer, lambda: self.now)

    def test_looks_up_the_installation_then_reuses_the_token(self):
        self.assertEqual(self.auth.token("acme"), "inst-42-1")
        self.assertEqual(self.auth.token("acme"), "inst-42-1")
        self.assertEqual([r for r in self.gh.requests if "installation" in r[1]], [
            ("GET", "/orgs/acme/installation"), ("POST", "/app/installations/42/access_tokens")])

    def test_renews_five_minutes_before_expiry_without_a_new_lookup(self):
        self.auth.token("acme")
        self.now = NOON + 3600 - 299                           # token expires at 13:00
        self.assertEqual(self.auth.token("acme"), "inst-42-2")
        self.assertEqual(sum(1 for r in self.gh.requests if r[1] == "/orgs/acme/installation"), 1)

    def test_jwt_names_the_app_and_lives_under_ten_minutes(self):
        header, payload, signature = self.auth._jwt().split(".")
        pad = lambda part: part + "=" * (-len(part) % 4)
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(header))), {"alg": "RS256", "typ": "JWT"})
        claims = json.loads(base64.urlsafe_b64decode(pad(payload)))
        self.assertEqual(claims["iss"], "12345")
        self.assertEqual((claims["iat"], claims["exp"]), (int(NOON) - 60, int(NOON) + 540))
        self.assertTrue(base64.urlsafe_b64decode(pad(signature)).startswith(b"sig:"))

    def test_configured_installation_skips_the_lookup(self):
        cfg = rs.load_config({**APP_ENV, "GITHUB_APP_INSTALLATION_ID_ACME": "42"})
        auth = rs.AppAuth(cfg.api, cfg.app, self.gh.transport, fake_signer, lambda: self.now)
        self.assertEqual(auth.token("acme"), "inst-42-1")
        self.assertNotIn(("GET", "/orgs/acme/installation"), self.gh.requests)

    def test_not_installed_is_named(self):
        self.gh.app_installations.clear()
        with self.assertRaises(rs.AuthError) as caught:
            self.auth.token("acme")
        self.assertEqual(str(caught.exception), "the GitHub App 12345 is not installed on acme")

    def test_a_cycle_runs_on_the_app_and_a_missing_install_skips_only_that_org(self):
        self.gh.runners["acme"] = [("udooh-full", "online"), ("udooh-lite", "online")]
        self.gh.add_repo("acme", "api")
        self.gh.add_repo("other", "site")
        cfg = rs.load_config({**APP_ENV, "ORGS": "other,acme"})
        auth = rs.AppAuth(cfg.api, cfg.app, self.gh.transport, fake_signer, lambda: self.now)
        logs = []
        rs.run_cycle(cfg, {}, lambda org: rs.GitHub(cfg.api, lambda: auth.token(org), self.gh.transport), TODAY, logs.append)
        self.assertIn("other: skipped this cycle, the GitHub App 12345 is not installed on other", logs)
        self.assertEqual(self.gh.variables["acme/api"], {"RUNNER": "udooh-full"})
        self.assertIn("Bearer inst-42-1", self.gh.tokens_seen)
        self.assertFalse([line for line in logs if "inst-" in line or FAKE_KEY_B64 in line])


@unittest.skipUnless(shutil.which("openssl"), "needs the openssl command")
class OpensslSignTests(unittest.TestCase):
    def test_signature_verifies_and_the_key_file_is_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            key, pub = os.path.join(folder, "k.pem"), os.path.join(folder, "p.pem")
            subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
            subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", pub], check=True, capture_output=True)
            before = set(os.listdir(tempfile.gettempdir()))
            with open(key, "rb") as handle:
                signature = rs.openssl_sign(handle.read(), b"header.payload")
            self.assertEqual(set(os.listdir(tempfile.gettempdir())) - before, set())
            sig_path = os.path.join(folder, "sig")
            with open(sig_path, "wb") as handle:
                handle.write(signature)
            verify = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", sig_path],
                                    input=b"header.payload", capture_output=True)
            self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)

    def test_a_bad_key_gives_a_clear_error(self):
        with self.assertRaises(rs.AuthError) as caught:
            rs.openssl_sign(FAKE_KEY, b"data")
        self.assertIn("could not sign", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
