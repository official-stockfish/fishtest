"""Test neural-network upload and storage behavior."""

import gzip
import hashlib
import shutil
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import test_support
from valgebra import ValidationError

from fishtest import nets
from fishtest.http.settings import (
    HTMX_INPUT_CHANGED_DELAY_MS,
    UI_STATE_COOKIE_MAX_AGE_SECONDS,
)


def show(mc):
    exception = mc.exception
    print(f"{exception.__class__.__name__}: {mc.exception!s}")


class TestNN(unittest.TestCase):
    def setUp(self):
        self.rundb = test_support.get_rundb()
        self.name = "nn-0000000000a0.nnue"
        self.user = "user00"
        self.first_test = datetime(2024, 1, 1, tzinfo=UTC)
        self.last_test = datetime(2024, 3, 24, tzinfo=UTC)
        self.last_test_old = datetime(2023, 3, 24, tzinfo=UTC)
        self.run_id = "64e74776a170cb1f26fa3930"

    def tearDown(self):
        self.rundb.nndb.delete_many({})

    def test_nn(self):
        self.rundb.upload_nn(self.user, self.name)
        net = self.rundb.get_nn(self.name)
        del net["_id"]
        self.assertEqual(net, {"user": self.user, "name": self.name, "downloads": 0})
        self.rundb.increment_nn_downloads(self.name)
        net = self.rundb.get_nn(self.name)
        del net["_id"]
        self.assertEqual(net, {"user": self.user, "name": self.name, "downloads": 1})
        with self.assertRaises(ValidationError) as mc:
            new_net = {
                "user": self.user,
                "name": self.name,
                "downloads": 0,
                "first_test": {"date": self.first_test, "id": self.run_id},
                "is_master": True,
            }
            self.rundb.update_nn(new_net)
        show(mc)
        with self.assertRaises(ValidationError) as mc:
            new_net = {
                "user": self.user,
                "name": self.name,
                "downloads": 0,
                "is_master": True,
            }
            self.rundb.update_nn(new_net)
        show(mc)
        with self.assertRaises(ValidationError) as mc:
            new_net = {
                "user": self.user,
                "name": self.name,
                "downloads": 0,
                "first_test": {"date": self.first_test, "id": self.run_id},
                "is_master": True,
                "last_test": {"date": self.last_test_old, "id": self.run_id},
            }
            self.rundb.update_nn(new_net)
        show(mc)
        new_net = {
            "user": self.user,
            "name": self.name,
            "downloads": 0,
            "first_test": {"date": self.first_test, "id": self.run_id},
            "is_master": True,
            "last_test": {"date": self.last_test, "id": self.run_id},
        }
        self.rundb.update_nn(new_net)
        net = self.rundb.get_nn(self.name)
        del net["_id"]
        new_net["downloads"] = 1
        self.assertEqual(net, new_net)


class TestNNViews(unittest.TestCase):
    def setUp(self):
        self.rundb = test_support.get_rundb()
        self.client = test_support.make_test_client(
            rundb=self.rundb,
            include_api=False,
            include_views=True,
        )
        test_support.authenticate_client(self.client, username="NNViewsUser")

    def tearDown(self):
        self.rundb.nndb.delete_many({"name": {"$regex": "^nn-h16-"}})

    def test_nns_form_uses_htmx_triggered_search_without_script_block(self):
        response = self.client.get("/nns")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="search_nn"', response.text)
        expected_trigger = (
            'hx-trigger="submit, input changed delay:'
            f"{HTMX_INPUT_CHANGED_DELAY_MS}ms from:#network_name"
        )
        self.assertIn(
            expected_trigger,
            response.text,
        )
        self.assertNotIn(">Search</button>", response.text)
        self.assertIn('type="search"', response.text)
        self.assertIn('type="hidden" name="master_only" value="0"', response.text)
        self.assertIn('data-ui-cookie-name="master_only"', response.text)
        self.assertIn(
            f'data-ui-cookie-max-age="{UI_STATE_COOKIE_MAX_AGE_SECONDS}"',
            response.text,
        )
        self.assertNotIn("hx-on::before-request", response.text)
        self.assertNotIn("document.cookie =", response.text)
        self.assertNotIn('getElementById("search_nn").addEventListener', response.text)

    def test_nns_master_only_cookie_fallback_filters_results(self):
        docs = [
            {
                "name": "nn-h16-cookie-master.nnue",
                "user": "CookieUploader",
                "downloads": 8,
                "is_master": True,
            },
            {
                "name": "nn-h16-cookie-other.nnue",
                "user": "CookieUploader",
                "downloads": 1,
                "is_master": False,
            },
        ]
        self.rundb.nndb.insert_many(docs)

        self.client.cookies.set("master_only", "true")
        response = self.client.get("/nns?network_name=nn-h16-cookie&view=all")

        self.assertEqual(response.status_code, 200)
        self.assertIn("nn-h16-cookie-master.nnue", response.text)
        self.assertNotIn("nn-h16-cookie-other.nnue", response.text)

    def test_nns_server_side_search_hx_fragment(self):
        hit_name = "nn-h16-hit.nnue"
        miss_name = "nn-h16-miss.nnue"
        docs = [
            {
                "name": hit_name,
                "user": "H16Uploader",
                "downloads": 8,
                "is_master": True,
            },
            {
                "name": miss_name,
                "user": "OtherUploader",
                "downloads": 1,
                "is_master": False,
            },
        ]
        self.rundb.nndb.insert_many(docs)
        response = self.client.get(
            "/nns?network_name=h16-hit&user=h16uploader&master_only=1",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(hit_name, response.text)
        self.assertNotIn(miss_name, response.text)
        self.assertRegex(
            response.text,
            r'title="Total nets">Nets</div>\s*<div class="card-body">\s*<h4 class="card-title mb-0 monospace summary-card-value">1</h4>',
        )
        self.assertRegex(
            response.text,
            r'title="Total downloads">Downloads</div>\s*<div class="card-body">\s*<h4 class="card-title mb-0 monospace summary-card-value">8</h4>',
        )
        self.assertNotIn("<!doctype html>", response.text.lower())

    def test_nns_search_treats_regex_metacharacters_as_literals(self):
        literal_name = "nn-h16-net[1].nnue"
        broad_name = "nn-h16-net1.nnue"
        literal_user = "Regex(User)"
        broad_user = "RegexUser"
        docs = [
            {
                "name": literal_name,
                "user": literal_user,
                "downloads": 4,
                "is_master": False,
            },
            {
                "name": broad_name,
                "user": broad_user,
                "downloads": 9,
                "is_master": False,
            },
        ]
        self.rundb.nndb.insert_many(docs)

        response = self.client.get(
            "/nns?network_name=net[1]&user=Regex(User)",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(literal_name, response.text)
        self.assertIn(literal_user, response.text)
        self.assertNotIn(broad_name, response.text)
        self.assertNotIn(broad_user, response.text)

    def test_nns_summary_cards_render_full_filtered_totals(self):
        docs = [
            {
                "name": "nn-h16-summary-a.nnue",
                "user": "AlphaUser",
                "downloads": 10,
                "is_master": True,
            },
            {
                "name": "nn-h16-summary-b.nnue",
                "user": "BetaUser",
                "downloads": 5,
                "is_master": False,
            },
            {
                "name": "nn-h16-summary-c.nnue",
                "user": "AlphaUser",
                "downloads": 3,
                "is_master": True,
            },
        ]
        self.rundb.nndb.insert_many(docs)

        response = self.client.get("/nns?view=all")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            'title="Total master nets">Master nets</div>',
            response.text,
        )
        self.assertIn(
            'title="Total contributors">Contributors</div>',
            response.text,
        )
        self.assertRegex(
            response.text,
            r'title="Total nets">Nets</div>\s*<div class="card-body">\s*<h4 class="card-title mb-0 monospace summary-card-value">3</h4>',
        )
        self.assertRegex(
            response.text,
            r'title="Total master nets">Master nets</div>\s*<div class="card-body">\s*<h4 class="card-title mb-0 monospace summary-card-value">2</h4>',
        )
        self.assertRegex(
            response.text,
            r'title="Total contributors">Contributors</div>\s*<div class="card-body">\s*<h4 class="card-title mb-0 monospace summary-card-value">2</h4>',
        )
        self.assertRegex(
            response.text,
            r'title="Total downloads">Downloads</div>\s*<div class="card-body">\s*<h4 class="card-title mb-0 monospace summary-card-value">18</h4>',
        )
        self.assertIn("These networks are freely available for download", response.text)
        self.assertIn(
            'href="https://creativecommons.org/share-your-work/public-domain/cc0/" target="_blank" rel="noopener noreferrer"',
            response.text,
        )

    def test_nns_view_all_hides_pagination_and_shows_switch_back(self):
        docs = [
            {
                "name": f"nn-h16-view-all-{idx:03d}.nnue",
                "user": "H16ViewAll",
                "downloads": idx,
                "is_master": idx % 2 == 0,
            }
            for idx in range(60)
        ]
        self.rundb.nndb.insert_many(docs)
        response = self.client.get("/nns?view=all")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Show paginated", response.text)
        self.assertNotIn("?page=2", response.text)

    def test_nns_table_has_server_sortable_headers_and_active_arrow(self):
        response = self.client.get("/nns?sort=time&order=desc")
        self.assertEqual(response.status_code, 200)
        self.assertIn('id="nns_table"', response.text)
        self.assertIn('aria-sort="descending"', response.text)
        self.assertIn('class="sort-indicator"', response.text)
        self.assertIn("?sort=name&order=asc", response.text)
        self.assertIn('hx-get="/nns?sort=name&order=asc', response.text)
        self.assertIn('hx-target="#nns-content"', response.text)
        self.assertIn('hx-push-url="true"', response.text)

    def test_nns_sort_by_downloads_asc(self):
        docs = [
            {
                "name": "nn-h16-sort-a.nnue",
                "user": "SortUser",
                "downloads": 9,
                "is_master": False,
            },
            {
                "name": "nn-h16-sort-b.nnue",
                "user": "SortUser",
                "downloads": 1,
                "is_master": False,
            },
        ]
        self.rundb.nndb.insert_many(docs)
        response = self.client.get("/nns?sort=downloads&order=asc&view=all")
        self.assertEqual(response.status_code, 200)
        first_idx = response.text.find("nn-h16-sort-b.nnue")
        second_idx = response.text.find("nn-h16-sort-a.nnue")
        self.assertGreaterEqual(first_idx, 0)
        self.assertGreaterEqual(second_idx, 0)
        self.assertLess(first_idx, second_idx)

    def test_nns_hx_fragment_includes_view_toggle_for_state_transitions(self):
        docs = [
            {
                "name": f"nn-h16-fragment-toggle-{idx:03d}.nnue",
                "user": "H16Fragment",
                "downloads": idx,
                "is_master": idx % 2 == 0,
            }
            for idx in range(60)
        ]
        self.rundb.nndb.insert_many(docs)

        paged_fragment = self.client.get(
            "/nns", headers={"HX-Request": "true", "HX-Request-Type": "partial"}
        )
        self.assertEqual(paged_fragment.status_code, 200)
        self.assertIn('id="search_nn"', paged_fragment.text)
        self.assertIn("Show all", paged_fragment.text)
        self.assertIn(
            'id="nns_view" name="view" value="paged"',
            paged_fragment.text,
        )
        self.assertIn(
            'id="nns_sort" name="sort" value="time"',
            paged_fragment.text,
        )
        self.assertIn(
            'id="nns_order" name="order" value="desc"',
            paged_fragment.text,
        )

        all_fragment = self.client.get(
            "/nns?view=all",
            headers={"HX-Request": "true", "HX-Request-Type": "partial"},
        )
        self.assertEqual(all_fragment.status_code, 200)
        self.assertIn('id="search_nn"', all_fragment.text)
        self.assertIn("Show paginated", all_fragment.text)
        self.assertIn(
            'id="nns_view" name="view" value="all"',
            all_fragment.text,
        )

    def test_nns_links_preserve_encoded_filters(self):
        response = self.client.get(
            "/nns?network_name=nn-h16%2Fspace+name&user=H16+User%2FQA&view=all"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("network_name=nn-h16%2Fspace+name", response.text)
        self.assertIn("user=H16+User%2FQA", response.text)


class TestStoreNetwork(unittest.TestCase):
    """The checks and the storage the upload page and the API share."""

    def setUp(self):
        self.rundb = test_support.get_rundb()
        self.actiondb = self.rundb.actiondb
        self.user = "TestStoreNetworkUser"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.nets_dir = Path(directory.name)
        patcher = patch.object(nets, "NETS_DIR", self.nets_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.rundb.nndb.delete_many({})
        self.actiondb.actions.delete_many({"username": self.user})

    def net(self, content=b"a net"):
        return f"nn-{hashlib.sha256(content).hexdigest()[:12]}.nnue", content

    def store(self, name, content):
        nets.store_network(self.rundb, self.actiondb, self.user, name, content)

    def refusal(self, name, content):
        with self.assertRaises(nets.NetRefused) as refused:
            self.store(name, content)
        return refused.exception

    def uploaded(self, count, hours_ago):
        stamp = time.time() - hours_ago * 3600
        self.actiondb.actions.insert_many(
            [
                {
                    "action": "upload_nn",
                    "username": self.user,
                    "nn": f"n{i}",
                    "time": stamp,
                }
                for i in range(count)
            ]
        )

    def test_a_user_at_the_daily_bound_is_refused(self):
        self.uploaded(nets.NETS_PER_DAY_MAX, hours_ago=23)
        name, content = self.net()
        refused = self.refusal(name, content)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(
            refused.errors,
            [f"A user can upload at most {nets.NETS_PER_DAY_MAX} nets in 24 hours"],
        )
        self.assertEqual(list(self.nets_dir.iterdir()), [])

    def test_an_upload_older_than_a_day_does_not_count(self):
        self.uploaded(nets.NETS_PER_DAY_MAX, hours_ago=25)
        name, content = self.net()
        self.store(name, content)
        self.assertTrue((self.nets_dir / f"{name}.gz").exists())

    def test_a_nearly_full_disk_refuses_a_net(self):
        name, content = self.net()
        usage = shutil.disk_usage(self.nets_dir)._replace(
            free=nets.NETS_DISK_FREE_MIN + len(content) - 1
        )
        with (
            patch.object(nets.shutil, "disk_usage", return_value=usage),
            self.assertLogs("fishtest.nets", level="ERROR"),
        ):
            refused = self.refusal(name, content)
        self.assertEqual(refused.status_code, 507)
        self.assertEqual(list(self.nets_dir.iterdir()), [])
        self.assertIsNone(self.rundb.get_nn(name))

    def test_a_third_upload_at_once_is_refused(self):
        self.assertEqual(nets.NET_UPLOADS_AT_ONCE, 2)
        with nets.upload_slot(), nets.upload_slot():
            with self.assertRaises(nets.NetRefused) as refused, nets.upload_slot():
                pass
        self.assertEqual(refused.exception.status_code, 503)
        with nets.upload_slot():
            pass

    def test_a_net_is_stored_compressed_and_recorded(self):
        name, content = self.net()
        self.store(name, content)
        stored = self.nets_dir / f"{name}.gz"
        self.assertEqual(gzip.decompress(stored.read_bytes()), content)
        self.assertEqual(self.rundb.get_nn(name)["user"], self.user)
        action = self.actiondb.actions.find_one({"username": self.user})
        self.assertEqual((action["action"], action["nn"]), ("upload_nn", name))

    def test_a_name_the_database_holds_is_refused(self):
        name, content = self.net()
        self.store(name, content)
        (self.nets_dir / f"{name}.gz").unlink()
        refused = self.refusal(name, content)
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.errors, [f"Network {name} already exists"])

    def test_a_file_that_exists_is_refused(self):
        name, content = self.net()
        (self.nets_dir / f"{name}.gz").write_bytes(b"")
        with self.assertLogs("fishtest.nets", "ERROR"):
            self.assertEqual(self.refusal(name, content).status_code, 409)
        self.assertIsNone(self.rundb.get_nn(name))

    def test_a_name_or_hash_that_does_not_match_is_refused(self):
        name, content = self.net()
        for bad_name in ("nn-0123456789ab.nnue", name.replace(".nnue", ".bin")):
            with self.subTest(name=bad_name):
                refused = self.refusal(bad_name, content)
                self.assertEqual(refused.status_code, 400)
        self.assertEqual(list(self.nets_dir.iterdir()), [])
        self.assertIsNone(self.rundb.get_nn(name))

    def test_a_net_at_the_size_limit_is_refused(self):
        name, content = self.net(b"x" * 8)
        with patch.object(nets, "NETWORK_SIZE_MAX", len(content)):
            refused = self.refusal(name, content)
        self.assertEqual(refused.status_code, 413)
        self.assertEqual(refused.errors, ["Network must be < 200MB"])
