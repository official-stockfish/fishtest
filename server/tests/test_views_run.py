"""Test run-creation and run-mutation helper contracts."""

import re
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import test_support
from starlette.responses import RedirectResponse
from ui_user_test_case import UiUserTestCase

from fishtest.run_cache import Prio
from fishtest.spsa_workflow import parse_spsa_params
from fishtest.views_run import (
    _RUN_MODIFY_MAX_AGE_DAYS,
    can_modify_run,
    del_tasks,
    is_same_user,
    sanitize_options,
    validate_form,
    validate_modify,
)

BASE_TIME = datetime(2026, 3, 17, tzinfo=UTC)
BASE_THREADS = "1"
BASE_PRIORITY = "10"
BASE_THROUGHPUT = "100"
BASE_NUM_GAMES = "1000"
BASE_TC = "10+0.1"
BASE_REPO = "https://github.com/official-stockfish/Stockfish"
BASE_SIGNATURE = "123456"
BASE_SHA = "a" * 40
NEW_SHA = "b" * 40
SPSA_FIELD_COUNT = 6


class _SessionStub:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def flash(self, message: str, level: str = "info") -> None:
        self.messages.append((message, level))


class _UserDbStub:
    def __init__(self, user: dict[str, object]) -> None:
        self._user = dict(user)
        self.saved_users: list[dict[str, object]] = []
        self.saved_tests_repos: list[str] = []

    def save_tests_repo(self, _username: str, tests_repo: str) -> None:
        self.saved_tests_repos.append(tests_repo)

    def get_user(self, _username: str) -> dict[str, object]:
        return dict(self._user)

    def save_user(self, user: dict[str, object]) -> None:
        self.saved_users.append(dict(user))


class _RunDbStub:
    def __init__(self) -> None:
        self.pt_info = {"pt_branch": "pt-master", "pt_version": "PT"}
        self.ltc_lower_bound = 9999

    def get_nn(self, _net_name: str):
        return None


class _RequestStub:
    def __init__(
        self,
        *,
        post_data: dict[str, str],
        authenticated_userid: str = "TestRunOwner",
        can_approve: bool = False,
    ) -> None:
        self.POST = dict(post_data)
        self.authenticated_userid = authenticated_userid
        self.session = _SessionStub()
        self.userdb = _UserDbStub(
            {
                "username": authenticated_userid,
                "tests_repo": BASE_REPO,
                "registration_time": BASE_TIME - timedelta(days=365),
            }
        )
        self.rundb = _RunDbStub()
        self._can_approve = can_approve

    def has_permission(self, permission: str) -> bool:
        return permission == "approve_run" and self._can_approve


def _valid_post_data() -> dict[str, str]:
    return {
        "base-branch": "dev",
        "test-branch": "feature",
        "tc": BASE_TC,
        "new_tc": BASE_TC,
        "book": "book.pgn",
        "book-depth": "8",
        "base-signature": BASE_SIGNATURE,
        "test-signature": BASE_SIGNATURE,
        "base-options": "Threads=1 Hash=16",
        "new-options": "Threads=1 Hash=16",
        "tests-repo": BASE_REPO,
        "run-info": "Feature validation",
        "arch-filter": "x86-64",
        "compiler": "g++",
        "stop_rule": "numgames",
        "threads": BASE_THREADS,
        "priority": BASE_PRIORITY,
        "throughput": BASE_THROUGHPUT,
        "num-games": BASE_NUM_GAMES,
        "odds": "off",
        "checkbox-compiler": "off",
        "checkbox-arch-filter": "off",
    }


class SpsaParsingTests(unittest.TestCase):
    def test_parse_spsa_params_returns_structured_params(self):
        spsa = {
            "raw_params": "Tempo,1,0,2,0.5,0.1",
            "num_iter": 100,
            "gamma": 0.101,
            "A": 25,
            "alpha": 0.602,
        }

        params = parse_spsa_params(spsa)

        self.assertEqual(len(params), 1)
        self.assertEqual(params[0]["name"], "Tempo")
        self.assertEqual(params[0]["start"], 1.0)

    def test_parse_spsa_params_rejects_wrong_field_count(self):
        spsa = {
            "raw_params": "Tempo,1,0,2,0.5",
            "num_iter": 100,
            "gamma": 0.101,
            "A": 25,
            "alpha": 0.602,
        }

        with self.assertRaisesRegex(ValueError, str(SPSA_FIELD_COUNT)):
            parse_spsa_params(spsa)

    def test_parse_spsa_params_rejects_non_finite_values(self):
        spsa = {
            "raw_params": "Tempo,nan,0,2,0.5,0.1",
            "num_iter": 100,
            "gamma": 0.101,
            "A": 25,
            "alpha": 0.602,
        }

        with self.assertRaisesRegex(ValueError, "line 1 field start"):
            parse_spsa_params(spsa)

    def test_parse_spsa_params_rejects_non_positive_c_end(self):
        spsa = {
            "raw_params": "Tempo,1,0,2,0,0.1",
            "num_iter": 100,
            "gamma": 0.101,
            "A": 25,
            "alpha": 0.602,
        }

        with self.assertRaisesRegex(ValueError, "line 1 field c_end"):
            parse_spsa_params(spsa)


class SanitizeOptionsTests(unittest.TestCase):
    def test_sanitize_options_normalizes_spacing(self):
        options = sanitize_options("Threads=1   Hash=16")

        self.assertEqual(options, "Threads=1 Hash=16")

    def test_sanitize_options_rejects_non_ascii(self):
        with self.assertRaisesRegex(ValueError, "ASCII"):
            sanitize_options("Hash=16 Eval=caf\u00e9")


class ValidateModifyTests(unittest.TestCase):
    def test_validate_modify_rejects_old_run(self):
        request = _RequestStub(post_data=_valid_post_data())
        old_run = {
            "start_time": BASE_TIME - timedelta(days=_RUN_MODIFY_MAX_AGE_DAYS + 1),
            "args": {"num_games": 1000},
        }

        response = validate_modify(request, old_run, now=BASE_TIME)

        self.assertIsInstance(response, RedirectResponse)
        self.assertEqual(request.session.messages[0][1], "error")

    def test_validate_modify_accepts_current_run(self):
        request = _RequestStub(post_data=_valid_post_data())
        current_run = {
            "start_time": BASE_TIME,
            "args": {"num_games": 1000},
        }

        response = validate_modify(request, current_run, now=BASE_TIME)

        self.assertIsNone(response)

    def test_validate_modify_allows_zero_games(self):
        post_data = _valid_post_data()
        post_data["num-games"] = "0"
        request = _RequestStub(post_data=post_data)
        current_run = {
            "start_time": BASE_TIME,
            "args": {"num_games": 1000},
        }

        response = validate_modify(request, current_run, now=BASE_TIME)

        self.assertIsNone(response)

    def test_validate_modify_rejects_non_thousand_step_games(self):
        post_data = _valid_post_data()
        post_data["num-games"] = "1500"
        request = _RequestStub(post_data=post_data)
        current_run = {
            "start_time": BASE_TIME,
            "args": {"num_games": 2000},
        }

        response = validate_modify(request, current_run, now=BASE_TIME)

        self.assertIsInstance(response, RedirectResponse)
        self.assertEqual(
            request.session.messages,
            [("Number of games must be a multiple of 1000", "error")],
        )


class ValidateFormTests(unittest.TestCase):
    def test_validate_form_numgames_path_returns_normalized_data(self):
        request = _RequestStub(post_data=_valid_post_data())

        with (
            mock.patch(
                "fishtest.views_run.gh.normalize_repo", side_effect=lambda repo: repo
            ),
            mock.patch(
                "fishtest.views_run.gh.parse_repo",
                return_value=("official-stockfish", "Stockfish"),
            ),
            mock.patch("fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO),
            mock.patch(
                "fishtest.views_run.get_sha",
                side_effect=[(BASE_SHA, "base"), (NEW_SHA, "new")],
            ),
            mock.patch("fishtest.views_run.get_nets", return_value=[]),
        ):
            data = validate_form(request)

        self.assertEqual(data["new_tc"], BASE_TC)
        self.assertEqual(data["num_games"], int(BASE_NUM_GAMES))
        self.assertNotIn("compiler", data)
        self.assertNotIn("arch_filter", data)
        self.assertEqual(data["resolved_base"], BASE_SHA)
        self.assertEqual(data["resolved_new"], NEW_SHA)

    def test_validate_form_numgames_path_rejects_one_game_with_correct_message(self):
        post_data = _valid_post_data()
        post_data["num-games"] = "1"
        request = _RequestStub(post_data=post_data)

        with (
            mock.patch(
                "fishtest.views_run.gh.normalize_repo", side_effect=lambda repo: repo
            ),
            mock.patch(
                "fishtest.views_run.gh.parse_repo",
                return_value=("official-stockfish", "Stockfish"),
            ),
            mock.patch("fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO),
            mock.patch(
                "fishtest.views_run.get_sha",
                side_effect=[(BASE_SHA, "base"), (NEW_SHA, "new")],
            ),
            mock.patch("fishtest.views_run.get_nets", return_value=[]),
        ):
            with self.assertRaisesRegex(ValueError, "Number of games must be >= 1000"):
                validate_form(request)

    def test_validate_form_numgames_path_rejects_non_thousand_step_games(self):
        post_data = _valid_post_data()
        post_data["num-games"] = "1500"
        request = _RequestStub(post_data=post_data)

        with (
            mock.patch(
                "fishtest.views_run.gh.normalize_repo", side_effect=lambda repo: repo
            ),
            mock.patch(
                "fishtest.views_run.gh.parse_repo",
                return_value=("official-stockfish", "Stockfish"),
            ),
            mock.patch("fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO),
            mock.patch(
                "fishtest.views_run.get_sha",
                side_effect=[(BASE_SHA, "base"), (NEW_SHA, "new")],
            ),
            mock.patch("fishtest.views_run.get_nets", return_value=[]),
        ):
            with self.assertRaisesRegex(
                ValueError,
                "Number of games must be a multiple of 1000",
            ):
                validate_form(request)

    def test_validate_form_spsa_path_rejects_one_game_with_correct_message(self):
        post_data = _valid_post_data()
        post_data["stop_rule"] = "spsa"
        post_data["num-games"] = "1"
        post_data["spsa_A"] = "0.1"
        post_data["spsa_alpha"] = "0.602"
        post_data["spsa_gamma"] = "0.101"
        post_data["spsa_raw_params"] = "Tempo,1,0,2,0.5,0.1"
        request = _RequestStub(post_data=post_data)

        with (
            mock.patch(
                "fishtest.views_run.gh.normalize_repo", side_effect=lambda repo: repo
            ),
            mock.patch(
                "fishtest.views_run.gh.parse_repo",
                return_value=("official-stockfish", "Stockfish"),
            ),
            mock.patch("fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO),
            mock.patch(
                "fishtest.views_run.get_sha",
                side_effect=[(BASE_SHA, "base"), (NEW_SHA, "new")],
            ),
            mock.patch("fishtest.views_run.get_nets", return_value=[]),
        ):
            with self.assertRaisesRegex(ValueError, "Number of games must be >= 1000"):
                validate_form(request)

    def test_validate_form_canonicalizes_tests_repo_and_updates_user(self):
        post_data = _valid_post_data()
        post_data["tests-repo"] = BASE_REPO + "/"
        request = _RequestStub(post_data=post_data)
        request.userdb._user["tests_repo"] = BASE_REPO + "/"

        with (
            mock.patch("fishtest.views_run.gh.normalize_repo", return_value=BASE_REPO),
            mock.patch(
                "fishtest.views_run.gh.parse_repo",
                return_value=("official-stockfish", "Stockfish"),
            ),
            mock.patch("fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO),
            mock.patch(
                "fishtest.views_run.get_sha",
                side_effect=[(BASE_SHA, "base"), (NEW_SHA, "new")],
            ),
            mock.patch("fishtest.views_run.get_nets", return_value=[]),
        ):
            data = validate_form(request)

        self.assertEqual(data["tests_repo"], BASE_REPO)
        self.assertEqual(request.userdb.saved_tests_repos[-1], BASE_REPO)
        # The cached copy of the user is not written back.
        self.assertEqual(request.userdb.saved_users, [])

    def test_validate_form_rejects_invalid_arch_regex(self):
        post_data = _valid_post_data()
        post_data["checkbox-arch-filter"] = "on"
        post_data["arch-filter"] = "["
        request = _RequestStub(post_data=post_data)

        with (
            mock.patch(
                "fishtest.views_run.gh.normalize_repo", side_effect=lambda repo: repo
            ),
            mock.patch(
                "fishtest.views_run.gh.parse_repo",
                return_value=("official-stockfish", "Stockfish"),
            ),
            mock.patch("fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO),
        ):
            with self.assertRaisesRegex(ValueError, "Invalid arch filter"):
                validate_form(request)

    def test_validate_form_names_the_time_control_that_fails(self):
        # The form shows the base and test time controls as "TC" and "Test TC";
        # the error names the one that failed. The odds box off makes the test
        # time control a copy of the base one.
        for field, label, odds in (("tc", "TC", "off"), ("new_tc", "Test TC", "on")):
            post_data = _valid_post_data()
            post_data["odds"] = odds
            post_data[field] = "10+0.1x"
            request = _RequestStub(post_data=post_data)

            with (
                self.subTest(field=field),
                mock.patch(
                    "fishtest.views_run.gh.normalize_repo",
                    side_effect=lambda repo: repo,
                ),
                mock.patch(
                    "fishtest.views_run.gh.parse_repo",
                    return_value=("official-stockfish", "Stockfish"),
                ),
                mock.patch(
                    "fishtest.views_run.gh.get_master_repo", return_value=BASE_REPO
                ),
                mock.patch(
                    "fishtest.views_run.get_sha",
                    side_effect=[(BASE_SHA, "base"), (NEW_SHA, "new")],
                ),
                mock.patch("fishtest.views_run.get_nets", return_value=[]),
                self.assertRaisesRegex(ValueError, rf"^Invalid {label}: '10\+0\.1x'"),
            ):
                validate_form(request)


class TemplateConstraintContractTests(unittest.TestCase):
    def test_tests_run_template_uses_shared_create_num_games_constraints(self):
        repo_root = Path(__file__).resolve().parents[1]
        template_source = (
            repo_root / "fishtest" / "templates" / "tests_run.html.j2"
        ).read_text(encoding="utf-8")

        self.assertIn(
            'min="{{ create_num_games_constraints.min }}"',
            template_source,
        )
        self.assertIn(
            'step="{{ create_num_games_constraints.step }}"',
            template_source,
        )
        self.assertIn(
            "const numGamesMin = {{ create_num_games_constraints.min }};",
            template_source,
        )
        self.assertIn(
            "const numGamesStep = {{ create_num_games_constraints.step }};",
            template_source,
        )
        self.assertNotIn(
            'document.getElementById("num-games").value = 1000 * Math.round(s.num_games / 1000);',
            template_source,
        )

    def test_tests_view_template_uses_shared_modify_num_games_constraints(self):
        repo_root = Path(__file__).resolve().parents[1]
        template_source = (
            repo_root / "fishtest" / "templates" / "tests_view.html.j2"
        ).read_text(encoding="utf-8")

        self.assertIn(
            'min="{{ modify_num_games_constraints.min }}"',
            template_source,
        )
        self.assertIn(
            'step="{{ modify_num_games_constraints.step }}"',
            template_source,
        )

    def test_tests_run_template_sets_auto_purge_defaults_by_test_type(self):
        repo_root = Path(__file__).resolve().parents[1]
        template_source = (
            repo_root / "fishtest" / "templates" / "tests_run.html.j2"
        ).read_text(encoding="utf-8")

        checkbox_default = re.search(
            r'id="checkbox-auto-purge"[^>]*?'
            r'args\.get\(\s*"auto_purge"\s*,\s*(True|False)\s*\)',
            template_source,
        )
        self.assertEqual(checkbox_default and checkbox_default.group(1), "False")

        presets = dict(
            re.findall(
                r"""id="(\w+_test)"\s+data-options='\{\{(.*?)\}\s*\|\s*tojson\s*\}\}'""",
                template_source,
                re.DOTALL,
            )
        )
        for preset_id in ("pt_test", "pt_smp_test"):
            auto_purge = re.search(
                r'"auto_purge"\s*:\s*(true|false)\b', presets.get(preset_id, "")
            )
            self.assertEqual(auto_purge and auto_purge.group(1), "false", preset_id)

        self.assertIn(
            'if (!isRun && typeof auto_purge === "boolean") {',
            template_source,
        )
        self.assertIn(
            'document.getElementById("checkbox-auto-purge").checked = auto_purge;',
            template_source,
        )


class RunPermissionTests(unittest.TestCase):
    def test_del_tasks_returns_deep_copy_without_tasks(self):
        original_run = {
            "args": {"username": "TestRunOwner"},
            "tasks": [{"worker_info": {"username": "worker"}}],
        }

        cloned_run = del_tasks(original_run)
        cloned_run["args"]["username"] = "Changed"

        self.assertNotIn("tasks", cloned_run)
        self.assertEqual(original_run["args"]["username"], "TestRunOwner")

    def test_run_permission_helpers_follow_owner_or_approver_contract(self):
        run = {"args": {"username": "TestRunOwner"}}
        owner_request = _RequestStub(post_data=_valid_post_data())
        approver_request = _RequestStub(
            post_data=_valid_post_data(),
            authenticated_userid="TestRunApprover",
            can_approve=True,
        )

        self.assertTrue(is_same_user(owner_request, run))
        self.assertFalse(is_same_user(approver_request, run))
        self.assertTrue(can_modify_run(owner_request, run))
        self.assertTrue(can_modify_run(approver_request, run))


class TestRunActionViews(UiUserTestCase):
    username = "TestRunActionsUser"

    def test_tests_stop_hx_detail_redirects_home(self):
        self._login_user()
        run_id = self._create_run()

        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/tests/stop",
            data={
                "run-id": run_id,
                "csrf_token": csrf,
            },
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_delete_hx_redirects_home(self):
        self._login_user()
        run_id = self._create_run()

        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/tests/delete",
            data={
                "run-id": run_id,
                "csrf_token": csrf,
            },
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_purge_hx_detail_redirects_home(self):
        self._login_user()
        run_id = self._create_run()
        run = self.rundb.get_run(run_id)
        self.rundb.set_inactive_run(run)

        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/tests/purge",
            data={
                "run-id": run_id,
                "csrf_token": csrf,
            },
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_stop_hx_detail_error_redirects_home(self):
        self._login_user()
        run_id = self._create_run()
        run = self.rundb.get_run(run_id)
        run["args"]["username"] = "some_other_user"
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/tests/stop",
            data={
                "run-id": run_id,
                "csrf_token": csrf,
            },
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_delete_hx_error_redirects_home(self):
        self._login_user()
        run_id = self._create_run()
        run = self.rundb.get_run(run_id)
        run["args"]["username"] = "some_other_user"
        self.rundb.buffer(run, priority=Prio.SAVE_NOW)

        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        response = self.client.post(
            "/tests/delete",
            data={
                "run-id": run_id,
                "csrf_token": csrf,
            },
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_modify_sends_csrf_token(self):
        self._login_user()
        run_id = self._create_run()

        response = self.client.get(f"/tests/view/{run_id}")
        self.assertEqual(response.status_code, 200)
        csrf = test_support.extract_csrf_token(response.text)

        run = self.rundb.get_run(run_id)
        response = self.client.post(
            "/tests/modify",
            data={
                "run": run_id,
                "num-games": str(run["args"]["num_games"]),
                "priority": str(run["args"]["priority"]),
                "throughput": str(run["args"].get("throughput", 1000)),
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers.get("location"), "/tests")

    def test_tests_modify_without_csrf_returns_403(self):
        self._login_user()
        run_id = self._create_run()

        response = self.client.post(
            "/tests/modify",
            data={
                "run": run_id,
                "num-games": "20000",
                "priority": "0",
                "throughput": "1000",
            },
            follow_redirects=False,
        )

        self.assertEqual(response.status_code, 403)
