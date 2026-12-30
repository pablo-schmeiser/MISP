"""Unit and regression tests for tools/api_contract/contract_tool.py."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.api_contract.contract_tool import (  # noqa: E402
    ContractDiffer,
    ContractExtractor,
    ContractValidator,
    GitRevisionLoader,
    PyMispVerifier,
    SourceLoader,
    WorktreeLoader,
    build_manifest,
    main,
    parse_openapi_paths,
)


class OverlayLoader(SourceLoader):
    """SourceLoader wrapping a base loader with in-memory file overrides for drift tests."""

    def __init__(self, base: SourceLoader, overrides: Dict[str, str]):
        self.base = base
        self.overrides = overrides

    def list_files(self, prefix: str):
        base_files = set(self.base.list_files(prefix))
        norm = prefix.rstrip("/") + "/"
        for p in self.overrides:
            if p.startswith(norm):
                base_files.add(p)
        return sorted(base_files)

    def read_text(self, rel_path: str) -> str:
        if rel_path in self.overrides:
            return self.overrides[rel_path]
        return self.base.read_text(rel_path)

    def exists(self, rel_path: str) -> bool:
        return rel_path in self.overrides or self.base.exists(rel_path)


class ApiContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.loader = WorktreeLoader(REPO_ROOT)
        cls.contract = ContractExtractor(cls.loader).extract()
        cls.manifest = build_manifest(cls.contract)

    def test_direct_allow_method_extraction(self) -> None:
        ep = self.contract["endpoints"]["/feeds/fetchFromAllFeeds"]
        self.assertEqual(ep["controller"], "FeedsController")
        self.assertEqual(ep["enforced_methods"], ["POST"])

    def test_negative_method_not_allowed_guard_extraction(self) -> None:
        ep = self.contract["endpoints"]["/galaxies/update"]
        self.assertEqual(ep["controller"], "GalaxiesController")
        self.assertEqual(ep["enforced_methods"], ["POST"])

    def test_helper_delegated_guard_extraction(self) -> None:
        for action in ("addOrg", "removeOrg", "addServer", "removeServer"):
            ep = self.contract["endpoints"][f"/sharing_groups/{action}"]
            self.assertEqual(ep["enforced_methods"], ["POST"], f"Expected POST for {action}")

    def test_component_delegated_guards(self) -> None:
        ep_delete = self.contract["endpoints"]["/event_blocklists/delete"]
        self.assertEqual(ep_delete["enforced_methods"], ["POST"])

        ep_sel = self.contract["endpoints"]["/event_blocklists/deleteSelection"]
        self.assertEqual(ep_sel["enforced_methods"], [])
        self.assertEqual(ep_sel["accepted_methods"], ["DELETE", "POST", "PUT"])

    def test_rest_only_guard_and_column_zero_method(self) -> None:
        ep_dup = self.contract["endpoints"]["/event_templates/duplicate"]
        self.assertEqual(ep_dup["enforced_methods"], [])
        self.assertEqual(ep_dup["rest_enforced_methods"], ["POST"])

        ep_json = self.contract["endpoints"]["/servers/updateJSON"]
        self.assertEqual(ep_json["enforced_methods"], ["POST"])

    def test_theme_conditional_allow_method_not_unconditional(self) -> None:
        ep = self.contract["endpoints"]["/object_relationships/toggleHighlighted"]
        self.assertEqual(ep["enforced_methods"], [])
        self.assertEqual(ep["conditional_enforced_methods"], ["POST"])

    def test_describe_only_methods_early_and_inverted(self) -> None:
        for key in ("/attributes/add", "/servers/add", "/communities/requestAccess"):
            ep = self.contract["endpoints"][key]
            self.assertIn("GET", ep["describe_only_methods"], f"Missing GET describe_only for {key}")

    def test_named_parameter_openapi_paths_parse_and_resolve(self) -> None:
        yaml_text = self.loader.read_text("app/webroot/doc/openapi.yaml")
        ops = parse_openapi_paths(yaml_text)
        local_ops = [o for o in ops if "local:{local}" in o["path"]]
        self.assertEqual(len(local_ops), 3)
        self.assertTrue(
            any(o["path"] == "/attributes/addTag/{attributeId}/{tagId}/local:{local}" for o in local_ops)
        )

    def test_full_repo_validation_and_manifest_freshness(self) -> None:
        res = ContractValidator(self.loader).validate(check_manifest=True)
        self.assertTrue(res["valid"], f"Unexpected validation errors: {res['errors']}")
        self.assertEqual(res["error_count"], 0)
        self.assertNotIn("misp_version", self.manifest)

    def test_validate_works_from_non_root_cwd(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "tools" / "api_contract" / "contract_tool.py"),
                "validate",
                "--check-manifest",
            ],
            cwd=str(REPO_ROOT / "app"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_simulated_openapi_method_drift_detected(self) -> None:
        yaml_text = self.loader.read_text("app/webroot/doc/openapi.yaml")
        corrupted = yaml_text.replace(
            "  /feeds/fetchFromAllFeeds:\n    post:",
            "  /feeds/fetchFromAllFeeds:\n    get:",
            1,
        )
        self.assertNotEqual(corrupted, yaml_text)
        overlay = OverlayLoader(self.loader, {"app/webroot/doc/openapi.yaml": corrupted})
        res = ContractValidator(overlay).validate(check_manifest=False)
        self.assertFalse(res["valid"])
        self.assertTrue(
            any("/feeds/fetchFromAllFeeds" in e["message"] and "POST" in e["message"] for e in res["errors"]),
            res["errors"],
        )

    def test_simulated_cross_source_operation_id_collision_detected(self) -> None:
        rr_text = self.loader.read_text("app/Controller/Component/RestResponseComponent.php")
        corrupted = rr_text.replace(
            "'operationId' => 'previewFeedIndex'",
            "'operationId' => 'getFeeds'",
            1,
        )
        self.assertNotEqual(corrupted, rr_text)
        overlay = OverlayLoader(
            self.loader,
            {"app/Controller/Component/RestResponseComponent.php": corrupted},
        )
        res = ContractValidator(overlay).validate(check_manifest=False)
        self.assertFalse(res["valid"])
        self.assertTrue(
            any(e["layer"] == "operation_id" and "getFeeds" in e["message"] for e in res["errors"]),
            res["errors"],
        )

    def test_pymisp_ast_verifier_inline_and_variable_tracking(self) -> None:
        verifier = PyMispVerifier(
            self.manifest, rest_resources=self.contract["routes"]["map_resources"]
        )
        bad_snippet = """
from urllib.parse import urljoin

class FakePyMISP:
    def fetch_all_feeds(self):
        return self._prepare_request('GET', 'feeds/fetchFromAllFeeds')

    def fetch_feed(self, feed_id):
        url = urljoin('feeds/fetchFromFeed', str(feed_id))
        return self._check_json_response(self._prepare_request('GET', url))

    def pull_server(self, server_id, technique=None):
        url = f'servers/pull/{server_id}'
        if technique:
            url = f'{url}/{technique}'
        return self._prepare_request('GET', url)

    def delete_selected_attr_bad(self):
        return self._prepare_request('DELETE', 'attributes/deleteSelected')
"""
        res_bad = verifier.verify_source(bad_snippet, filename="fake_api.py")
        self.assertEqual(len(res_bad["findings"]), 5, res_bad["findings"])
        self.assertEqual(
            {f["function"] for f in res_bad["findings"]},
            {"fetch_all_feeds", "fetch_feed", "pull_server", "delete_selected_attr_bad"},
        )

        good_snippet = """
from urllib.parse import urljoin

class FakePyMISP:
    def fetch_all_feeds(self):
        return self._prepare_request('POST', 'feeds/fetchFromAllFeeds')

    def fetch_feed(self, feed_id):
        url = urljoin('feeds/fetchFromFeed', str(feed_id))
        return self._check_json_response(self._prepare_request('POST', url))

    def pull_server(self, server_id, technique=None):
        url = f'servers/pull/{server_id}'
        if technique:
            url = f'{url}/{technique}'
        return self._prepare_request('POST', url)
"""
        res_good = verifier.verify_source(good_snippet, filename="good_api.py")
        self.assertEqual(res_good["findings"], [], res_good["findings"])

    def _verify_snippet(self, body: str):
        verifier = PyMispVerifier(
            self.manifest, rest_resources=self.contract["routes"]["map_resources"]
        )
        return verifier.verify_source("class FakePyMISP:\n" + body)

    def test_pymisp_conditional_expression_url_checked(self) -> None:
        res = self._verify_snippet("""
    def add_event(self, metadata):
        return self._prepare_request('POST', 'events/add' + ('/metadata:1' if metadata else ''))
""")
        self.assertEqual((res["findings"], res["unchecked"], res["checked"]), ([], [], 2))

    def test_pymisp_removed_endpoint_reported(self) -> None:
        res = self._verify_snippet("""
    def gone_action(self):
        return self._prepare_request('GET', 'servers/noSuchAction')

    def gone_controller(self, x):
        return self._prepare_request('GET', f'noSuchController/view/{x}')
""")
        self.assertEqual({f["function"] for f in res["findings"]}, {"gone_action", "gone_controller"})
        self.assertEqual(res["unchecked"], [])

    def test_pymisp_dynamic_controller_unchecked(self) -> None:
        res = self._verify_snippet("""
    def search(self, controller):
        return self._prepare_request('POST', urljoin(self.root_url, f'{controller}/restSearch'))

    def concatenated(self, kind):
        return self._prepare_request('GET', 'event' + kind + '/index')

    def appended(self, kind):
        url = 'admin/'
        url += kind
        return self._prepare_request('GET', url)
""")
        self.assertEqual(res["findings"], [])
        self.assertEqual(res["checked"], 0)
        self.assertEqual([u["function"] for u in res["unchecked"]], ["search", "concatenated", "appended"])

    def test_pymisp_unevaluable_call_unchecked(self) -> None:
        res = self._verify_snippet("""
    def direct_call(self, url, method):
        self._prepare_request('GET', url)
        self._prepare_request(method, 'events/index')
""")
        self.assertEqual(res["findings"], [])
        self.assertEqual(res["checked"], 0)
        self.assertEqual(
            [(u["line"], u["function"], u["reason"]) for u in res["unchecked"]],
            [
                (4, "direct_call", "URL is not statically evaluable"),
                (5, "direct_call", "HTTP method is not statically evaluable"),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            api = Path(tmp) / "api.py"
            api.write_text("def f(self, url):\n    self._prepare_request('GET', url)\n", encoding="utf-8")
            for fmt, expected in (("text", "(f): unchecked:"), ("github", "::notice file="), ("json", '"unchecked"')):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = main(["verify-pymisp", "--pymisp-path", str(api), "--format", fmt])
                self.assertEqual(rc, 0)
                self.assertIn(expected, buf.getvalue())

    def test_verify_pymisp_missing_path_skips_unless_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does_not_exist"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_skip = main(["verify-pymisp", "--pymisp-path", str(missing)])
            self.assertEqual(rc_skip, 0)
            self.assertIn("SKIPPED", buf.getvalue())

            buf_req = io.StringIO()
            with contextlib.redirect_stdout(buf_req):
                rc_req = main(["verify-pymisp", "--pymisp-path", str(missing), "--require-pymisp"])
            self.assertEqual(rc_req, 1)

    def test_historical_breaking_change_diffs(self) -> None:
        differ = ContractDiffer()

        # 50106c9a01: FeedsController POST restrictions
        b1 = ContractExtractor(GitRevisionLoader(REPO_ROOT, "50106c9a01~1")).extract()
        h1 = ContractExtractor(GitRevisionLoader(REPO_ROOT, "50106c9a01")).extract()
        d1 = differ.diff(b1, h1, "50106c9a01~1", "50106c9a01")
        eps1 = {c["endpoint"] for c in d1["breaking_changes"] if c["change_type"] == "HTTP Method Restricted"}
        self.assertEqual(
            eps1,
            {
                "/feeds/fetchFromFeed",
                "/feeds/fetchFromAllFeeds",
                "/feeds/cacheFeeds",
                "/feeds/enable",
                "/feeds/disable",
            },
        )

        # 66ecb5acb2: ServersController POST restrictions
        b2 = ContractExtractor(GitRevisionLoader(REPO_ROOT, "66ecb5acb2~1")).extract()
        h2 = ContractExtractor(GitRevisionLoader(REPO_ROOT, "66ecb5acb2")).extract()
        d2 = differ.diff(b2, h2, "66ecb5acb2~1", "66ecb5acb2")
        eps2 = {c["endpoint"] for c in d2["breaking_changes"] if c["change_type"] == "HTTP Method Restricted"}
        self.assertEqual(
            eps2,
            {"/servers/pull", "/servers/push", "/servers/cache", "/servers/updateJSON"},
        )

    def test_diff_github_format_separates_warnings_and_summary_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary_path = Path(tmp) / "summary.md"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(
                    [
                        "diff",
                        "--base",
                        "66ecb5acb2~1",
                        "--head",
                        "66ecb5acb2",
                        "--format",
                        "github",
                        "--summary-file",
                        str(summary_path),
                    ]
                )
            self.assertEqual(rc, 0)
            stdout_txt = buf.getvalue()
            summary_txt = summary_path.read_text(encoding="utf-8")
            self.assertIn("::warning ", stdout_txt)
            self.assertNotIn("::warning", summary_txt)
            self.assertIn("| `/servers/pull` |", summary_txt)


if __name__ == "__main__":
    unittest.main()
