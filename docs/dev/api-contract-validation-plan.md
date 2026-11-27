# Implementation Plan: Automated API Contract Validation & Drift Detection ([MISP#11325](https://github.com/MISP/MISP/issues/11325))

> [!NOTE]
> **Agent Handoff Document**: This document is a self-contained implementation specification for an autonomous coding agent. It divides [MISP/MISP#11325](https://github.com/MISP/MISP/issues/11325) into **5 separate features** and **13 ordered subtasks**, with exact file paths, schemas, edge cases, code snippets, diffs, and verification commands.

---

## 1. Problem Statement & Background

When MISP controllers tighten or modify their API contract—such as restricting state-changing actions from bodyless `GET` requests to `POST` via `$this->request->allowMethod(['post'])` (e.g., commits `50106c9a01`, `66ecb5acb2`, `9c1346ce17`, `cfc8b8a6d3`, `3060d93cba`, `b4a5486b5d`)—there is currently no automated, machine-checked mechanism to prevent silent drift between:
1. **Controller source code** (`app/Controller/*Controller.php` and shared components `CRUDComponent`, `AdminCrudComponent`, `BlockListComponent`, `ACLComponent`),
2. **Internal API metadata** (`RestResponseComponent::$__descriptions`, which powers `/api/getAllApis`, `/api/getApiInfo`, `RestResponseComponent::describe()`, `/api/rest`, and `docs/API_Doc.md`),
3. **OpenAPI 3.0 specification** (`app/webroot/doc/openapi.yaml`), and
4. **Downstream client libraries** (most notably `MISP/PyMISP`).

### Active Drift Discovered in the Codebase (To Be Remediated in Feature 3)
1. **`openapi.yaml` vs. `ServersController.php`**:
   - `/servers/pull/{serverId}/{pullTechnique}` ([app/webroot/doc/openapi.yaml:1602-1620](file:///home/pablo/Documents/MISP/app/webroot/doc/openapi.yaml#L1602-L1620)) is documented under `get:`, whereas `ServersController::pull()` ([app/Controller/ServersController.php:1019-1022](file:///home/pablo/Documents/MISP/app/Controller/ServersController.php#L1019-L1022)) enforces `$this->request->allowMethod(['post'])` (changed in commit `66ecb5acb2`).
   - `/servers/push/{serverId}/{pushTechnique}` ([app/webroot/doc/openapi.yaml:1621-1639](file:///home/pablo/Documents/MISP/app/webroot/doc/openapi.yaml#L1621-L1639)) is documented under `get:`, whereas `ServersController::push()` ([app/Controller/ServersController.php:1103-1106](file:///home/pablo/Documents/MISP/app/Controller/ServersController.php#L1103-L1106)) enforces `$this->request->allowMethod(['post'])` (changed in commit `66ecb5acb2`).
2. **`RestResponseComponent.php` vs. `AttributesController.php`**:
   - `Attribute::deleteSelected` ([app/Controller/Component/RestResponseComponent.php:46-53](file:///home/pablo/Documents/MISP/app/Controller/Component/RestResponseComponent.php#L46-L53)) declares `'method' => 'DELETE'` and `'operationId' => 'deleteAttribute'` (colliding with `/attributes/delete/{attributeId}` in `openapi.yaml`), whereas `AttributesController::deleteSelected()` ([app/Controller/AttributesController.php:1597-1603](file:///home/pablo/Documents/MISP/app/Controller/AttributesController.php#L1597-L1603)) returns `RestResponse->describe()` on `GET` and throws `MethodNotAllowedException('This function is only accessible via POST requests.')` on any non-`POST` request (including `DELETE`).
3. **Duplicate `operationId` in `RestResponseComponent.php`**:
   - `Feed::previewIndex` ([app/Controller/Component/RestResponseComponent.php:169-177](file:///home/pablo/Documents/MISP/app/Controller/Component/RestResponseComponent.php#L169-L177)) declares `'operationId' => 'getFeeds'`, colliding with `/feeds` (`getFeeds`) in `openapi.yaml`.

---

## 2. Confirmed Architectural Decisions

- **Committed Root Manifest (`api_endpoints_manifest.json`)**:
  Committed at the repository root (`api_endpoints_manifest.json`), following the established pattern of [db_schema.json](file:///home/pablo/Documents/MISP/db_schema.json) and [describeTypes.json](file:///home/pablo/Documents/MISP/describeTypes.json). Regenerated via `app/Console/cake API genManifest` and automatically invoked during `app/Console/cake Admin preRelease`.
- **Single Canonical Python Engine (`tools/api_contract/contract_tool.py`)**:
  To avoid duplicating static PHP parser logic across both PHP and Python (and because host environments may not have PHP CLI installed outside Docker while Python 3 + `PyYAML` is available everywhere), all static analysis, validation, manifest generation, PyMISP AST verification, and git revision diffing live in **one single Python package** (`tools/api_contract/`). CakePHP shells (`APIShell` and `AdminShell`) invoke `tools/api_contract/contract_tool.py` via `ProcessTool::execute([ProcessTool::pythonBin(), ...])`, matching the pattern used by `AdminShell::updateAsnCountryMap()`.
- **Immediate Drift Remediation**:
  Fix the active drift in `app/webroot/doc/openapi.yaml` and `app/Controller/Component/RestResponseComponent.php` as part of Feature 3 so all CI validations pass immediately.

---

## 3. Architecture Diagram

```mermaid
flowchart TD
    subgraph Sources["MISP Core Ground Truth"]
        C["app/Controller/*Controller.php"]
        COMP["CRUD / AdminCrud / BlockList Components"]
        ACL["ACLComponent::ACL_LIST"]
        RR["RestResponseComponent::$__descriptions"]
        RT["app/Config/routes.php"]
    end

    subgraph Tooling["Single Canonical Engine: tools/api_contract/contract_tool.py"]
        EXT["Feature 1: Static Contract Extractor"]
        GEN["Feature 2: Manifest Generator & PyMISP AST Verifier"]
        VAL["Feature 3: Multi-Layer Drift Validator"]
        DIFF["Feature 4: Git Revision Contract Differ"]
    end

    subgraph Artifacts["Published Contract Artifacts"]
        OA["app/webroot/doc/openapi.yaml"]
        MAN["api_endpoints_manifest.json"]
        RN["Release Notes / PR API Diff (Markdown & JSON)"]
    end

    subgraph Integration["CakePHP CLI & CI (Feature 5)"]
        CAKE["APIShell::genManifest & AdminShell::preRelease"]
        PYTEST["tests/test_api_contract.py"]
        PHPUNIT["app/Test/ApiContractDriftTest.php"]
        GH[".github/workflows/main.yml + GITHUB_STEP_SUMMARY"]
    end

    C & COMP & ACL & RR & RT --> EXT
    EXT --> GEN --> MAN
    CAKE --> GEN
    EXT & OA & MAN --> VAL
    VAL --> PYTEST & PHPUNIT & GH
    EXT --> DIFF --> RN --> GH
```

---

## 4. Feature & Subtask Breakdown

```mermaid
flowchart LR
    F1["Feature 1\nStatic Controller &\nRoute Extractor"] --> F2["Feature 2\nEndpoint Manifest &\nPyMISP Verifier"]
    F1 --> F3["Feature 3\nContract Drift Validator\n& Drift Remediation"]
    F2 --> F3
    F1 --> F4["Feature 4\nBreaking API-Change Differ\n& Release Notes Generator"]
    F2 --> F4
    F3 --> F5["Feature 5\nGitHub Actions CI\nIntegration"]
    F4 --> F5
```

---

### Feature 1: Static Controller & Route Contract Extractor

**Goal**: Deterministically extract the ground-truth API contract from MISP's PHP source files (`app/Controller/*Controller.php`, components, and `app/Config/routes.php`) in `<2` seconds with zero database or web server dependencies.

#### Subtask 1.1: Route & Controller Action Discovery
- [ ] Create `tools/api_contract/__init__.py` and `tools/api_contract/contract_tool.py`.
- [ ] Implement PHP comment stripping (`/* ... */` and `// ...`) and brace-balanced method extraction so private/protected helper methods inside controllers never bleed into the preceding `public function` body.
- [ ] Discover all 59 controller classes in `app/Controller/*Controller.php` plus shared base methods on `AppController` (`restSearch`, `queryACL`).
- [ ] Ignore non-action lifecycle methods (`beforeFilter`, `afterFilter`, `beforeRender`, `getEventManager`, `__construct`, `blackhole`, and any method starting with `_`).
- [ ] Convert controller names to canonical snake_case URL prefixes (e.g., `FeedsController` -> `feeds`, `GalaxyClustersController` -> `galaxy_clusters`, `EventGraphController` -> `event_graph`) while also supporting camelCase aliases used in routes/OpenAPI (e.g., `/analystData/...`, `/eventReports/...`).
- [ ] Parse `admin_` prefixed actions (e.g., `UsersController::admin_add`, `LogsController::admin_index`, `RegexpController::admin_delete`) to both `/admin/<controller>/<action>` and `/<controller>/admin_<action>` route forms (per `app/Config/routes.php`).
- [ ] Parse `Router::connect(...)` and `Router::mapResources(['events', 'attributes'])` from `app/Config/routes.php`:
  - `mapResources` maps RESTful routes on `/events` and `/attributes`: `GET /<ctrl>` -> `index`, `GET /<ctrl>/{id}` -> `view`, `POST /<ctrl>` -> `add`, `PUT/POST /<ctrl>/{id}` -> `edit`, `DELETE /<ctrl>/{id}` -> `delete`.
- [ ] Parse each public action's parameter list (`public function foo($id, $scope = 'freetext')`) into structured parameter metadata: `[{"name": "id", "required": true, "default": null}, {"name": "scope", "required": false, "default": "'freetext'"}]`.

#### Subtask 1.2: Static HTTP Method Guard & Component Flow Analyzer
- [ ] Build an intra-controller call graph for each public action by following `$this->_helperName(...)` and `$this->__helperName(...)` calls (e.g., `SharingGroupsController::addOrg`, `removeOrg`, `addServer`, and `removeServer` all delegate to `SharingGroupsController::__initialiseSGQuickEdit()`, which calls `$this->request->allowMethod(['post'])`).
- [ ] Extract HTTP method rules per action across 5 patterns:
  1. **Explicit `allowMethod` enforcement**:
     - Match `$this->request->allowMethod(...)` and `$this->controller->request->allowMethod(...)` accepting either an array `['post', 'put']` or a string `'post'`.
     - Populate `enforced_methods` (e.g., `["POST"]`).
  2. **Negative guard clauses throwing `MethodNotAllowedException`**:
     - Match `if (!$this->request->is('post')) { throw new MethodNotAllowedException(...); }` and compound forms like `if (!$this->request->is('post') && !$this->request->is('delete')) { throw new MethodNotAllowedException(...); }` or `if (!$this->request->is(['post', 'put'])) { throw new MethodNotAllowedException(...); }`.
     - If the guard checks `'ajax'` (`if (!$this->request->is('ajax'))`), set `ajax_only = true` rather than treating `AJAX` as an HTTP verb.
  3. **`RestResponse->describe()` early-return on `GET`**:
     - Match `if ($this->request->is('get')) { return $this->RestResponse->describe(...); }` (or `$this->request->is('get') && $this->_isRest()`).
     - Record `"GET"` in `describe_only_methods` so the validator knows `GET` only returns static API documentation and is **not** a valid operational HTTP method for executing the endpoint.
  4. **Shared Component Delegates**:
     - `$this->CRUD->add(...)`: operational write methods `["POST", "PUT"]`.
     - `$this->CRUD->edit(...)`: operational write methods `["POST", "PUT"]` (`GET` loads record/form).
     - `$this->CRUD->delete(...)`: operational write methods `["POST", "DELETE"]`.
     - `$this->CRUD->deleteSelection(...)`: operational write methods `["POST", "PUT", "DELETE"]`.
     - `$this->CRUD->index(...)`: accepted methods `["GET", "POST"]`.
     - `$this->CRUD->view(...)`: accepted methods `["GET"]`.
     - `$this->AdminCrud->adminDelete(...)`: enforces `["POST"]` (throws `MethodNotAllowedException`).
     - `$this->AdminCrud->adminAdd(...)`: write method `["POST"]`.
     - `$this->AdminCrud->adminEdit(...)`: write methods `["POST", "PUT"]`.
     - `$this->BlockList->delete(...)`: enforces `["POST"]` (`allowMethod(['post'])`).
     - `$this->BlockList->massDelete(...)`: write methods `["POST", "PUT", "DELETE"]`.
  5. **Positive branch-checked HTTP verbs**:
     - Record verbs checked via `$this->request->is('post')`, `$this->request->is('put')`, `$this->request->is('delete')`, `$this->request->is('get')` in `accepted_methods`.

#### Subtask 1.3: Internal Metadata Extraction (`ACLComponent` & `RestResponseComponent`)
- [ ] Parse `ACLComponent::ACL_LIST` in `app/Controller/Component/ACLComponent.php` (including `'*'` global actions `blackhole`, `debugACL`, `queryACL`, `restSearch` and per-controller arrays).
- [ ] Parse `RestResponseComponent::$__descriptions` in `app/Controller/Component/RestResponseComponent.php`, capturing `description`, `operationId`, `method`, `http_method`, `mandatory`, `optional`, and `params` for each `(ModelScope, action)` entry, and resolve `(ModelScope, action)` to its target `(Controller, action)` and canonical path (`/controller/action` or `/admin/controller/action`).

---

### Feature 2: Publishable Machine-Readable Endpoint Manifest & Downstream (`PyMISP`) Verifier

**Goal**: Maintain a deterministic, versioned JSON manifest (`api_endpoints_manifest.json`) in the repository root and provide an automated static verifier that checks `PyMISP` against it.

#### Subtask 2.1: Manifest Schema & Generator (`generate-manifest`)
- [ ] Implement `python3 tools/api_contract/contract_tool.py generate-manifest [--output api_endpoints_manifest.json]`.
- [ ] Read MISP version from `VERSION.json` (`{"major":2, "minor":5, "hotfix":50}` -> `"2.5.50"`).
- [ ] Output deterministically sorted JSON (2-space indentation, trailing newline) with the schema:
  ```json
  {
    "schema_version": 1,
    "misp_version": "2.5.50",
    "summary": {
      "total_controllers": 58,
      "total_endpoints": 620,
      "strictly_enforced_endpoints": 113,
      "openapi_mapped_endpoints": 145,
      "rest_response_described_endpoints": 57
    },
    "endpoints": {
      "/feeds/fetchFromAllFeeds": {
        "controller": "FeedsController",
        "action": "fetchFromAllFeeds",
        "routes": [
          "/feeds/fetchFromAllFeeds"
        ],
        "enforced_methods": [
          "POST"
        ],
        "accepted_methods": [
          "POST"
        ],
        "describe_only_methods": [],
        "ajax_only": false,
        "parameters": [],
        "acl": [],
        "openapi": [
          {
            "path": "/feeds/fetchFromAllFeeds",
            "methods": [
              "POST"
            ],
            "operation_ids": [
              "fetchFromAllFeeds"
            ]
          }
        ],
        "rest_response": null
      }
    }
  }
  ```
- [ ] Generate and commit `api_endpoints_manifest.json` at the repository root.

#### Subtask 2.2: CakePHP Console & Release Integration (`APIShell` & `AdminShell::preRelease`)
- [ ] In `app/Console/Command/APIShell.php`, add `genManifest()` to invoke `tools/api_contract/contract_tool.py generate-manifest --output <ROOT>/api_endpoints_manifest.json` using `ProcessTool::execute([ProcessTool::pythonBin(), ...])`.
- [ ] In `app/Console/Command/AdminShell.php`, add `updateApiManifest()` and invoke it inside `preRelease()` right after `updateAsnCountryMap()`, registering it in `getOptionParser()` if applicable.

#### Subtask 2.3: Downstream Client (`PyMISP`) Static Contract Verifier (`verify-pymisp`)
- [ ] Implement `python3 tools/api_contract/contract_tool.py verify-pymisp [--pymisp-path PyMISP] [--require-pymisp]`.
- [ ] Parse Python source files under `<pymisp-path>/pymisp/` (specifically `api.py`) using Python's `ast` module:
  - Locate calls to `self._prepare_request(method, url, ...)` (and `self._check_json_response(...)` wrappers if any).
  - Extract the literal HTTP method (`'GET'`, `'POST'`, `'PUT'`, `'DELETE'`) and normalize the target URL expression (handling string literals like `'feeds/fetchFromAllFeeds'` and `f'feeds/fetchFromFeed/{feed_id}'` by replacing `{...}` interpolations with `{param}`).
  - Match the normalized path against `api_endpoints_manifest.json` and assert that the HTTP method used by `PyMISP` is permitted by `enforced_methods` (and is not in `describe_only_methods`).
- [ ] If `<pymisp-path>/pymisp/api.py` does not exist (e.g. uninitialized git submodule in a shallow local clone), print a clear skip notice and exit `0` unless `--require-pymisp` is set.
- [ ] Also support verifying synthetic/fixture `api.py` files or snippets so unit tests in `tests/test_api_contract.py` can test the exact `PyMISP` `fetch_all_feeds` `GET` vs `POST` regression offline even when the `PyMISP` submodule is not checked out locally.

---

### Feature 3: Automated Controller-to-Contract Drift Validation & Existing Drift Remediation

**Goal**: Fail CI whenever controller method constraints, `openapi.yaml`, `RestResponseComponent.php`, `ACLComponent.php`, or `api_endpoints_manifest.json` diverge, and fix all currently existing drift.

#### Subtask 3.1: Multi-Layer Contract Validator (`validate`)
- [ ] Implement `python3 tools/api_contract/contract_tool.py validate [--check-manifest] [--format text|json|github]`:
  1. **OpenAPI Path Resolution Check**: Every path in `app/webroot/doc/openapi.yaml` must resolve to an existing public controller action (accounting for `routes.php` aliases, `/admin/...` prefixes, `Router::mapResources(['events', 'attributes'])`, and case-insensitive PHP method names like `/objects/restsearch` -> `AppController::restSearch`).
  2. **OpenAPI HTTP Method Compatibility Check**: For every `(path, http_method)` in `app/webroot/doc/openapi.yaml`:
     - If the target controller action has `enforced_methods` (from `allowMethod`, `MethodNotAllowedException`, `AdminCrud::adminDelete`, or `BlockList::delete`), `http_method.upper()` **must** be in `enforced_methods`.
     - If `http_method.upper() == "GET"` and `"GET"` is in `describe_only_methods`, fail validation because `GET` only returns the `RestResponse->describe()` help text rather than executing the operation.
  3. **`RestResponseComponent` Consistency Check**: For every `(scope, action, meta)` in `RestResponseComponent::$__descriptions`:
     - Must resolve to a valid public controller action.
     - `meta['method']` (and `meta['http_method']` if present) must match each other and must not violate the controller action's `enforced_methods`.
     - `meta['operationId']` (when present) must be unique across all entries in `RestResponseComponent::$__descriptions`.
  4. **`ACLComponent` Completeness Check**: Every public action across `app/Controller/*Controller.php` must have an entry in `ACLComponent::ACL_LIST` (either under the controller's key or under `'*'`).
  5. **Manifest Freshness Check (`--check-manifest`)**: Compare `api_endpoints_manifest.json` on disk against the freshly generated manifest in memory; fail with instructions to run `python3 tools/api_contract/contract_tool.py generate-manifest` (or `app/Console/cake API genManifest`) if they differ.

#### Subtask 3.2: Remediate Existing Drift in `openapi.yaml` and `RestResponseComponent.php`
- [ ] In `app/webroot/doc/openapi.yaml` (lines 1602-1639), change `/servers/pull/{serverId}/{pullTechnique}` and `/servers/push/{serverId}/{pushTechnique}` from `get:` to `post:`:
  ```diff
     /servers/pull/{serverId}/{pullTechnique}:
  -    get:
  +    post:
         summary: "Pull server"
         operationId: pullServer
  ...
     /servers/push/{serverId}/{pushTechnique}:
  -    get:
  +    post:
         summary: "Push server"
         operationId: pushServer
  ```
- [ ] In `app/Controller/Component/RestResponseComponent.php` (lines 46-53 and 169-177), fix `Attribute::deleteSelected` (`DELETE` -> `POST`, `operationId` -> `deleteSelectedAttributes`) and `Feed::previewIndex` (`operationId` -> `previewFeedIndex`):
  ```diff
               'deleteSelected' => array(
                   'description' => "POST a list of attribute IDs in JSON format to this API to delete the given attributes. This API also expects an event ID passed via the URL or via the event_id key. The id key also takes 'all' as a parameter for a wildcard search to mass delete attributes. If you want the function to also hard-delete already soft-deleted attributes, pass the allow_hard_delete key.",
  -                'operationId' => 'deleteAttribute',
  -                'method' => 'DELETE',
  +                'operationId' => 'deleteSelectedAttributes',
  +                'method' => 'POST',
                   'mandatory' => array('id'),
                   'optional' => array('event_id', 'allow_hard_delete'),
                   'params' => array('event_id')
               ),
  ...
               'previewIndex' => array(
                   'description' => 'Sending a GET request to this endpoint will show the parsed feed in JSON format.',
  -                'operationId' => 'getFeeds',
  +                'operationId' => 'previewFeedIndex',
                   'method' => 'GET',
  ```

#### Subtask 3.3: Automated Unit & Regression Test Suites
- [ ] Create `tests/test_api_contract.py` (runnable via `pytest tests/test_api_contract.py`) covering:
  - Extraction of `enforced_methods` for direct `allowMethod` (`FeedsController::fetchFromAllFeeds`), negative `MethodNotAllowedException` guards (`GalaxiesController::update`), helper-delegated guards (`SharingGroupsController::addOrg` -> `__initialiseSGQuickEdit`), and component-delegated guards (`EventBlocklistsController::delete` -> `BlockListComponent::delete`).
  - Full repository validation passing with zero errors (`ContractValidator.validate()`).
  - Manifest freshness check passing (`--check-manifest`).
  - Simulated drift detection:
    - Injecting `get:` on `/feeds/fetchFromAllFeeds` in an in-memory OpenAPI spec triggers an OpenAPI-vs-Controller HTTP 405 drift finding.
    - Passing a mock `PyMISP` client with `self._prepare_request('GET', 'feeds/fetchFromAllFeeds')` triggers a `PyMISP` contract violation finding, while `self._prepare_request('POST', 'feeds/fetchFromAllFeeds')` passes.
- [ ] Create `app/Test/ApiContractDriftTest.php` (offline PHPUnit test following `app/Test/LegacyCorpusFreezeTest.php`) that verifies:
  - `api_endpoints_manifest.json` exists, is valid JSON, and its `misp_version` matches `VERSION.json`.
  - Every public controller action in `app/Controller/*Controller.php` is listed in `ACLComponent::ACL_LIST` and present in `api_endpoints_manifest.json`.
  - Every `allowMethod([...])` declaration in `app/Controller/*Controller.php` agrees with `enforced_methods` in `api_endpoints_manifest.json`.

---

### Feature 4: Automated Breaking API-Change Detector & Release Notes Generator

**Goal**: Compare any two Git revisions (e.g. `<prev_tag>..HEAD` or `<pr_base>..HEAD`) and produce a structured summary of breaking and non-breaking API contract changes for release notes and PR reviews.

#### Subtask 4.1: Git Revision Contract Differ (`diff`)
- [ ] Implement `python3 tools/api_contract/contract_tool.py diff --base <rev> [--head <rev>] [--format markdown|json|github]`.
- [ ] Load repository files at `<rev>` using `git ls-tree` and `git show <rev>:<path>` (or directly from the working tree when `--head WORKTREE` is used) so diffing never checks out commits or alters working tree state.
- [ ] Compare extracted endpoint contracts between `--base` and `--head` and categorize findings into:
  1. **Breaking Changes**:
     - **HTTP Method Restricted**: An endpoint that previously had no strict method restriction (or allowed `GET`) now enforces a narrower set of methods (e.g., `FeedsController::fetchFromAllFeeds` adding `allowMethod(['post'])` in commit `50106c9a01`).
     - **Endpoint Removed**: A public controller action or OpenAPI path present in `base` was removed in `head`.
     - **Required Parameter Added**: A controller action added a new required positional parameter (without a default value), or `RestResponseComponent` added a new `mandatory` payload field.
     - **ACL Permission Tightened**: An endpoint in `ACLComponent::ACL_LIST` changed from `['*']` to specific role permissions or site-admin-only (`[]`).
  2. **Non-Breaking Changes**:
     - **New Endpoint Added**: New public controller action or new OpenAPI path.
     - **HTTP Method Relaxed**: Additional HTTP method allowed on an existing endpoint.
     - **Optional Parameter / Metadata Updated**: New optional parameter or newly documented OpenAPI / `RestResponseComponent` entry.

#### Subtask 4.2: Release Notes & Changelog Formatter
- [ ] Render Markdown output suitable for pasting directly into GitHub Releases or `docs/Changelog.md`:
  ```markdown
  ## API Contract Changes (`<base>..<head>`)

  ### Breaking Changes (Action Required for SDKs & Automation)
  | Endpoint | Controller::Action | Change Type | Previous | Current |
  | --- | --- | --- | --- | --- |
  | `/feeds/fetchFromAllFeeds` | `FeedsController::fetchFromAllFeeds` | HTTP Method Restricted | Unrestricted (`GET`/`POST`) | `POST` only |
  ...
  ```
- [ ] In `--format github`, emit `::warning::` annotations for breaking API contract changes and format a collapsible Markdown summary for `$GITHUB_STEP_SUMMARY`.

---

### Feature 5: CI/CD Workflow Integration

**Goal**: Run contract validation, PyMISP contract verification, and PR API change reporting automatically in GitHub Actions.

#### Subtask 5.1: GitHub Actions Workflow Update (`.github/workflows/main.yml`)
- [ ] Update `.github/workflows/main.yml` inside the `Run tests` step (or a dedicated `Validate API contract` step):
  - Run `python tools/api_contract/contract_tool.py validate --check-manifest --format github`
  - Run `python tools/api_contract/contract_tool.py verify-pymisp --pymisp-path PyMISP --require-pymisp`
  - Add `tests/test_api_contract.py` to the `python -m pytest -v` command on line 398 of `.github/workflows/main.yml`.
  - When `github.event_name == 'pull_request'`, run:
    ```bash
    python tools/api_contract/contract_tool.py diff --base "${{ github.event.pull_request.base.sha }}" --head HEAD --format github >> "$GITHUB_STEP_SUMMARY" || true
    ```
  - Note: `app/Test/ApiContractDriftTest.php` will run automatically via the existing `sudo -u www-data ./app/Vendor/bin/phpunit app/Test/` command on line 381 of `.github/workflows/main.yml`.

---

## 5. Summary of Files to Create / Modify

| Action | File Path | Feature | Purpose |
| --- | --- | --- | --- |
| `[NEW]` | `tools/api_contract/__init__.py` | Feature 1 | Package exports for extractor, validator, PyMISP verifier, and differ |
| `[NEW]` | `tools/api_contract/contract_tool.py` | Features 1–4 | Single canonical CLI & library (`extract`, `generate-manifest`, `validate`, `verify-pymisp`, `diff`) |
| `[NEW]` | `api_endpoints_manifest.json` | Feature 2 | Committed machine-readable endpoint/method contract manifest |
| `[MODIFY]` | `app/Console/Command/APIShell.php` | Feature 2 | Add `genManifest()` command (`app/Console/cake API genManifest`) |
| `[MODIFY]` | `app/Console/Command/AdminShell.php` | Feature 2 | Add `updateApiManifest()` and invoke it inside `preRelease()` |
| `[MODIFY]` | `app/webroot/doc/openapi.yaml` | Feature 3 | Fix `/servers/pull/{serverId}/{pullTechnique}` and `/servers/push/{serverId}/{pushTechnique}` (`get` -> `post`) |
| `[MODIFY]` | `app/Controller/Component/RestResponseComponent.php` | Feature 3 | Fix `Attribute::deleteSelected` (`DELETE` -> `POST`, unique `operationId`) and `Feed::previewIndex` (unique `operationId`) |
| `[NEW]` | `tests/test_api_contract.py` | Features 1–4 | Comprehensive `pytest` unit & historical regression test suite |
| `[NEW]` | `app/Test/ApiContractDriftTest.php` | Feature 3 | Offline PHPUnit test verifying manifest sync, ACL completeness, and `allowMethod` parity |
| `[MODIFY]` | `.github/workflows/main.yml` | Feature 5 | Run contract validation, PyMISP verification, `test_api_contract.py`, and PR step summary diff |

---

## 6. Verification Checklist for the Implementation Agent

After implementing Features 1 through 5, run the following commands in order and verify all pass with exit code `0`:

1. **Generate the manifest and verify idempotency**:
   ```bash
   python3 tools/api_contract/contract_tool.py generate-manifest --output api_endpoints_manifest.json
   ```
2. **Run full multi-layer contract validation (including manifest freshness check)**:
   ```bash
   python3 tools/api_contract/contract_tool.py validate --check-manifest
   ```
   *Expected output*: `0` contract errors across OpenAPI, `RestResponseComponent`, `ACLComponent`, and `api_endpoints_manifest.json`.
3. **Run the Pytest suite**:
   ```bash
   python3 -m pytest -v tests/test_api_contract.py
   ```
   *Expected output*: All unit and regression tests pass.
4. **Verify historical breaking-change detection against commit `50106c9a01` and `66ecb5acb2`**:
   ```bash
   python3 tools/api_contract/contract_tool.py diff --base 50106c9a01~1 --head 50106c9a01 --format markdown
   python3 tools/api_contract/contract_tool.py diff --base 66ecb5acb2~1 --head 66ecb5acb2 --format markdown
   ```
   *Expected output*: Markdown tables listing `/feeds/fetchFromFeed`, `/feeds/fetchFromAllFeeds`, `/feeds/cacheFeeds`, `/feeds/enable`, `/feeds/disable` (for `50106c9a01`) and `/servers/pull`, `/servers/push`, `/servers/cache`, `/servers/updateJSON` (for `66ecb5acb2`) under **Breaking Changes (`HTTP Method Restricted` -> `POST` only)**.
