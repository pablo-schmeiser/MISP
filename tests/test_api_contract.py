"""Unit and regression tests for tools/api_contract/contract_tool.py."""

import contextlib
import copy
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
    parse_openapi_request_bodies,
    parse_yaml_subset,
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

    def _diff(self, mutate):
        head = copy.deepcopy(self.contract)
        mutate(head)
        res = ContractDiffer().diff(self.contract, head)
        return tuple([(c["endpoint"], c["change_type"]) for c in res[k]] for k in ("breaking_changes", "non_breaking_changes"))

    def _diff_endpoint(self, key, before, after):
        base, head = copy.deepcopy(self.contract), copy.deepcopy(self.contract)
        base["endpoints"][key].update(before)
        head["endpoints"][key].update(after)
        res = ContractDiffer().diff(base, head)
        return tuple([c["change_type"] for c in res[k]] for k in ("breaking_changes", "non_breaking_changes"))

    def test_diff_identical_contracts_is_empty(self) -> None:
        self.assertEqual(self._diff(lambda c: None), ([], []))

    def test_diff_method_changes(self) -> None:
        def fields(enforced, describe=()):
            return {"enforced_methods": list(enforced), "describe_only_methods": list(describe)}

        restricted, relaxed = (["HTTP Method Restricted"], []), ([], ["HTTP Method Relaxed"])
        cases = [
            (fields(["POST"]), fields(["PUT"]), restricted),
            (fields(["GET", "POST"]), fields(["POST", "PUT"]), restricted),
            (fields([]), fields(["POST"]), restricted),
            (fields([]), fields([], ["GET"]), restricted),
            (fields(["POST"]), fields(["POST", "PUT"]), relaxed),
            (fields([], ["GET"]), fields([]), relaxed),
            (fields(["POST"], ["GET"]), fields(["PUT"], ["GET"]), restricted),
            (fields(["POST"]), fields(["PUT"], ["GET"]), restricted),
            (fields(["GET", "POST"]), fields(["GET", "POST", "PUT"], ["GET"]), restricted),
            (fields(["POST"]), fields([], ["GET"]), relaxed),
            (fields(["POST"]), fields(["POST"], ["GET"]), ([], [])),
        ]
        for before, after, expected in cases:
            with self.subTest(before=before, after=after):
                self.assertEqual(self._diff_endpoint("/feeds/enable", before, after), expected)

    def test_diff_positional_parameters(self) -> None:
        def params(spec):
            return {"parameters": [{"name": n.rstrip("?"), "required": not n.endswith("?"), "default": None} for n in spec.split()]}

        optional = "Optional Parameter / Metadata Updated"
        cases = [
            ("id", "feedId", [], []),
            ("id", "id other", ["Required Parameter Added"], []),
            ("id?", "id", ["Required Parameter Added"], []),
            ("id", "id?", [], [optional]),
            ("id", "id other?", [], [optional]),
            ("id other?", "id", ["Parameter Removed"], []),
            ("id a? b?", "id b?", ["Parameter Removed"], []),
            ("id a?", "a id?", ["Parameter Reordered"], []),
            ("id", "type id?", ["Parameter Reordered"], []),
            ("type? id", "type id", [], []),
        ]
        for before, after, breaking, non_breaking in cases:
            with self.subTest(before=before, after=after):
                self.assertEqual(self._diff_endpoint("/feeds/enable", params(before), params(after)), (breaking, non_breaking))

    def test_diff_inherited_actions(self) -> None:
        key = "/{controller}/restSearch"
        self.assertEqual(self._diff(lambda c: c["inherited_actions"].pop("restSearch")), ([(key, "Endpoint Removed")], []))
        self.assertEqual(
            self._diff(lambda c: c["inherited_actions"]["restSearch"].update(enforced_methods=["POST"])),
            ([(key, "HTTP Method Restricted")], []),
        )

    def test_diff_override_of_inherited_action(self) -> None:
        override = copy.deepcopy(self.contract["endpoints"]["/feeds/enable"])
        override.update(action="restSearch", enforced_methods=[], describe_only_methods=[], parameters=[])
        restricted = {**override, "enforced_methods": ["POST"]}
        for before, after, expected in (
            (None, override, []),
            (override, None, []),
            (None, restricted, ["HTTP Method Restricted"]),
        ):
            base, head = copy.deepcopy(self.contract), copy.deepcopy(self.contract)
            for contract, ep in ((base, before), (head, after)):
                if ep:
                    contract["endpoints"]["/feeds/restSearch"] = ep
            res = ContractDiffer().diff(base, head)
            self.assertEqual([c["change_type"] for c in res["breaking_changes"]], expected)
            self.assertEqual(res["non_breaking_changes"], [])

    def test_diff_dropped_route(self) -> None:
        self.assertEqual(
            self._diff(lambda c: c["endpoints"]["/feeds/index"]["routes"].remove("/feeds")),
            ([("/feeds/index", "Endpoint Removed")], []),
        )

    def _openapi_diff(self, old, new):
        text = self.loader.read_text("app/webroot/doc/openapi.yaml")
        self.assertIn(old, text)
        overlay = OverlayLoader(self.loader, {"app/webroot/doc/openapi.yaml": text.replace(old, new, 1)})
        head = ContractExtractor(overlay).extract()
        return self._diff(lambda c: c.update(head))

    def test_diff_openapi_operations(self) -> None:
        for path, key in (("/attributes/restSearch", "/attributes/restSearch"), ("/feeds/enable/{feedId}", "/feeds/enable")):
            self.assertEqual(
                self._openapi_diff(f"  {path}:\n    post:", f"  {path}:\n    put:"),
                ([(key, "HTTP Method Restricted")], []),
            )
        self.assertEqual(
            self._openapi_diff("  /attributes/restSearch:", "  /attributes/other:")[0],
            [("/attributes/restSearch", "Endpoint Removed")],
        )
        self.assertEqual(self._openapi_diff("  /feeds/enable/{feedId}:", "  /feeds/enable/{id}:"), ([], []))

    def test_diff_openapi_correction_of_rejected_verb_is_not_breaking(self) -> None:
        base = copy.deepcopy(self.contract)
        for op in base["openapi_bindings"]:
            if op["path"] == "/feeds/enable/{feedId}":
                op["method"] = "GET"
        res = ContractDiffer().diff(base, self.contract)
        self.assertEqual(res["breaking_changes"], [])
        self.assertEqual([c["endpoint"] for c in res["non_breaking_changes"]], ["/feeds/enable"])

    def _rest_response_diff(self, before, after):
        base, head = copy.deepcopy(self.contract), copy.deepcopy(self.contract)
        for contract, spec in ((base, before), (head, after)):
            rr = next(r for r in contract["rest_response_bindings"] if r["endpoint_key"] == "/attributes/restSearch")
            if spec is None:
                contract["rest_response_bindings"].remove(rr)
            else:
                rr.update(mandatory=spec[0], optional=spec[1])
        res = ContractDiffer().diff(base, head)
        return tuple([c["change_type"] for c in res[k]] for k in ("breaking_changes", "non_breaking_changes"))

    def test_diff_rest_response_fields(self) -> None:
        added, removed, optional = "Required Parameter Added", "Parameter Removed", "Optional Parameter / Metadata Updated"
        cases = [
            ((["a"], ["b"]), (["a"], []), [removed], []),
            ((["a"], ["b"]), ([], ["b"]), [removed], []),
            ((["a"], ["b"]), None, [removed], []),
            ((["a"], ["b"]), (["a", "b"], []), [added], []),
            ((["a"], ["b"]), ([], ["a", "b"]), [], [optional]),
            ((["a"], ["b"]), (["a"], ["b", "c"]), [], [optional]),
            (None, (["a"], ["b"]), [], [optional]),
            (({"OR": ["a", "b"]}, []), ({"OR": ["a", "b", "c"]}, []), [], [optional]),
            (({"OR": ["a", "b"]}, []), (["a"], ["b"]), [added], []),
            (([], {"0": "x", "Org": ["a", "b"]}), ([], {"0": "x", "Org": ["a"]}), [removed], []),
            (([], {"0": "x", "1": "y"}), ([], ["y", "x"]), [], []),
        ]
        for before, after, breaking, non_breaking in cases:
            with self.subTest(before=before, after=after):
                self.assertEqual(self._rest_response_diff(before, after), (breaking, non_breaking))

    def test_mixed_php_array_keeps_positional_entries(self) -> None:
        optional = self.contract["endpoints"]["/sharing_groups/add"]["rest_response"]["optional"]
        self.assertIn("description", optional.values())
        self.assertIn("uuid", optional["Organisation"])

    def test_yaml_subset_parser(self) -> None:
        text = """
# comment
a: plain text   # note
"b": 'it''s: ok'
c: "x \\"y\\" # z"
d: >
  folded: text

  - more
e:
- 1
- k: v
  l:
    - nested
-
f: [ "1, 2", three ]
g:
h: []
i: {}
"""
        self.assertEqual(
            parse_yaml_subset(text),
            {"a": "plain text", "b": "it's: ok", "c": 'x "y" # z', "d": None, "e": ["1", {"k": "v", "l": ["nested"]}, ""], "f": ["1, 2", "three"], "g": "", "h": [], "i": {}},
        )

    def test_yaml_subset_parser_rejects_other_syntax(self) -> None:
        for text in (
            "a: &x 1", "a: *x", "a: {b: c}", "a: !!str 1", "a: b: c", "a: one\n  two", 'a: "one\n  two"', "a:\n    b: 1\n  c: 2",
            "a: 1\na: 2", "a:\n\tb: 1", "<<: x", "? a", "a: [b, [c]]", "a: [b,\n  c]", "---\na: 1", "a: 1\nplain", "a: 1\n- b", ": a: 1",
        ):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "Unsupported YAML at line"):
                parse_yaml_subset(text)

    BODY_API = """
paths:
  /feeds/enable/{feedId}:
    post:
      operationId: enableFeed
      requestBody:
        $ref: "#/components/requestBodies/Enable"
components:
  requestBodies:
    Enable:
      required: false
      content:
        application/json:
          schema:
            $ref: "#/components/schemas/Feed"
  schemas:
    Feed:
      allOf:
        - $ref: "#/components/schemas/Base"
        - type: object
          required:
            - name
          properties:
            name:
              type: string
            parent:
              $ref: "#/components/schemas/Feed"
    Base:
      type: object
      properties:
        url:
          type: string
        rules:
          type: array
          items:
            type: object
            properties:
              org:
                type: string
        target:
          oneOf:
            - type: object
              required: [ id, kind ]
              properties:
                id:
                  type: string
                kind:
                  type: string
            - type: object
              required: [ id ]
              properties:
                id:
                  type: string
"""

    def test_request_body_resolution(self) -> None:
        body = parse_openapi_request_bodies(self.BODY_API)[("/feeds/enable/{feedId}", "POST")]
        self.assertFalse(body["required"])
        self.assertEqual(body["required_fields"], {("name",), ("target", "id")})
        self.assertEqual(
            body["fields"],
            {(), ("name",), ("parent",), ("url",), ("rules",), ("rules", "[]"), ("rules", "[]", "org"), ("target",), ("target", "id"), ("target", "kind")},
        )
        with self.assertRaisesRegex(ValueError, "Unresolved"):
            parse_openapi_request_bodies(self.BODY_API.replace("    Base:", "    Other:"))

    def test_diff_request_bodies(self) -> None:
        added, removed, optional = "Required Parameter Added", "Parameter Removed", "Optional Parameter / Metadata Updated"
        ref = '      requestBody:\n        $ref: "#/components/requestBodies/Enable"\n'
        url = "        url:\n          type: string\n"
        nested = "              org:\n                type: string\n"
        cases = [
            ("              type: string\n            parent:", "              type: integer\n            parent:", [], []),
            ("            - name\n", "            - name\n            - parent\n", [added], []),
            ("      type: object\n      properties:\n        url:", "      type: object\n      required: [ secret ]\n      properties:\n        secret:\n          type: string\n        url:", [added], []),
            ("required: [ id ]", "required: [ id, kind ]", [added], []),
            ("required: [ id ]", "required: [ kind ]", [added], [optional]),
            (url, "", [removed], []),
            (nested, "", [removed], []),
            (url, url + "        extra:\n          type: object\n          required: [ x ]\n          properties:\n            x:\n              type: string\n", [], [optional]),
            ("          required:\n            - name\n", "", [], [optional]),
            ("required: false", "required: true", [added], []),
            ("required: true", "required: false", [], [optional]),
            (ref, "", [removed], []),
        ]

        def contract(text):
            bodies = parse_openapi_request_bodies(text)
            ops = [
                {**op, "endpoint_key": "/feeds/enable", "resolved_controller": "FeedsController", "resolved_action": "enable", "request_body": bodies.get((op["path"], op["method"]))}
                for op in parse_openapi_paths(text)
            ]
            return {**self.contract, "openapi_bindings": ops}

        for before, after, breaking, non_breaking in cases:
            base_text = self.BODY_API.replace("required: false", before) if before == "required: true" else self.BODY_API
            with self.subTest(before=before, after=after):
                self.assertIn(before, base_text)
                res = ContractDiffer().diff(contract(base_text), contract(base_text.replace(before, after, 1)))
                self.assertEqual([c["change_type"] for c in res["breaking_changes"]], breaking)
                self.assertEqual([c["change_type"] for c in res["non_breaking_changes"]], non_breaking)

    def test_diff_request_body_in_real_openapi(self) -> None:
        breaking, non_breaking = self._openapi_diff(
            "    EnrichEventRequest:\n      required: true", "    EnrichEventRequest:\n      required: false"
        )
        self.assertEqual((breaking, non_breaking), ([], [("/events/enrichEvent", "Optional Parameter / Metadata Updated")]))
        breaking, non_breaking = self._openapi_diff(
            "              searchDatefrom:", "              searchDateRenamed:"
        )
        self.assertEqual(breaking, [("/events/index", "Parameter Removed")])
        self.assertEqual(non_breaking, [("/events/index", "Optional Parameter / Metadata Updated")])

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
