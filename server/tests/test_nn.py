"""Test neural-network upload and storage behavior."""

import unittest
from datetime import UTC, datetime

import test_support
from valgebra import ValidationError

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
