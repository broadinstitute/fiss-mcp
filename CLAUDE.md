# Terra.Bio MCP Server

## Project Purpose
Build an MCP (Model Context Protocol) server that enables Claude and Claude Code to interact with Terra.Bio workspaces via the FISS (firecloud) API. Primary use cases:
- Develop and debug WDL pipelines with Claude Code monitoring Terra workflow runs
- Run regression tests against benchmark datasets on Terra
- Monitor job submissions, interpret logs, and debug failures

## Technical Approach
- **Framework**: Python with [FastMCP](https://github.com/jlowin/fastmcp) (mcp Python SDK)
- **API Client**: [firecloud/FISS](https://github.com/broadinstitute/fiss) Python library
- **Authentication**: Local user has pre-authenticated Google credentials that work with FISS
- **Development Guide**: Follow [MCP Specification](https://modelcontextprotocol.io/llms-full.txt) and [FastMCP docs](https://github.com/jlowin/fastmcp)

## Key Design Decisions

### Read-Only Safety Mode
- **Default Behavior**: Server runs in read-only mode to prevent accidental modifications to Terra workspaces
- **Protected Operations**: Write operations are disabled by default:
  - `update_method_config` - Updating workflow configurations
  - `copy_method_config` - Copying workflow configurations
  - `submit_workflow` - Launching new workflows
  - `abort_submission` - Canceling running workflows
  - `upload_entities` - Upserting entity data (creates or updates rows)
  - `update_workspace_attributes` - Changing Workspace Data rows (workspace attributes)
- **Enabling Writes**: Use `--allow-writes` command-line flag to enable write operations
- **Error Messages**: Clear, actionable messages guide users to restart with `--allow-writes` if needed
- **Testing**: Comprehensive test coverage with `enable_writes` pytest fixture for write tool tests

**Usage Examples**:
```bash
# Default: Read-only mode (safe for exploration)
python -m terra_mcp.server

# Enable write operations (for active development)
python -m terra_mcp.server --allow-writes
```

### Workspace Identification
- Always require explicit workspace namespace + name in tool calls
- No implicit "current workspace" to avoid confusion
- Format: `workspace_namespace="my-namespace"`, `workspace_name="my-workspace"`

### Error Handling
- All error messages must be actionable and LLM-friendly
- **WDL logs truncation strategy**:
  - For error logs: Keep the LAST ~25K characters (tail), not first
  - Rationale: Stack traces and actual failures appear at the end
  - Consider smart truncation: first 5K chars + last 20K chars for context
  - Always indicate when truncation occurred and total log size
- Provide clear next steps in error responses

### Response Formats
- Support both JSON and Markdown response formats where appropriate
- Default to concise responses, offer detailed option
- Always include human-readable summaries with technical data

## Implementation Summary

All planned tools have been successfully implemented following test-driven development (TDD) principles.

### Workspace & Data Discovery (4 tools)
1. ✅ `list_workspaces` - List the account's accessible Terra workspaces
   - `name_contains` (case-insensitive substring on the name), `namespace`
     (exact, case-insensitive) and `limit` (default 100, None for all); rows are
     sorted by namespace then name
   - Requests only four fields via `fapi.list_workspaces(fields=...)`. Without
     it Terra builds and transfers the complete object for every workspace an
     account can see and the tool discards nearly all of it. Measured on a
     2,239-workspace account: **20,746,328 bytes without `fields`, 433,923
     with** (18 keys per workspace down to 4), so this call was slow for the
     same reason `get_entities` was, volume rather than latency. A 400 falls
     back to an unfiltered request (issue #16)
   - Returns a dict (`workspaces`, `count`, `matching`, `total_accessible`,
     `truncated`, `filters`), not a bare list
2. ✅ `get_workspace_metadata` - Get workspace metadata and attributes for dashboard documentation
   - Returns dashboard description (markdown), custom attributes/tags, bucket name, Google project, workspace ID, creator/timestamps, lock state, normalized authorization domain group names, and caller's access level
   - Wraps `fapi.get_workspace` (HTTP GET, read-only by design)
3. ✅ `get_workspace_data_tables` - List data tables in a workspace
   - Returns row count plus `columns`/`column_count` per table, which are the names
     to pass to `get_entities(columns=[...])` without first fetching a row
4. ✅ `get_entities` - Read one page of rows from a Terra data table
   - Wraps `fapi.get_entities_query` (the `entityQuery` endpoint), **not**
     `fapi.get_entities` (issue #15)
   - `entity_name` does an exact single-row lookup via `fapi.get_entity`, which
     is the only correct way to answer "does this row exist": `filter_terms` is
     a substring search, so a miss does not prove absence, and a missing row
     returns an empty result rather than an error
   - `columns=[...]` selects attributes (maps to the API's `fields`), `page` and
     `page_size` (max 1000) paginate, `filter_terms` text-matches rows
   - Response carries `total_pages`, `has_more`, `total_entities` and
     `matching_entities` so an agent can decide whether to keep paging
   - HTTP 400 is reported separately, since an unknown column name is the usual
     cause and the message points at `get_workspace_data_tables`
   - **The problem was size, not latency.** Measured against
     `broad-firecloud-dsde-methods/sr-malaria`, table `sample`, 3,473 rows x 163
     attributes:

     | Call | Time | Bytes |
     |---|---|---|
     | `fapi.get_entities` (old, whole table) | 2.8 s | 37,094,614 |
     | one page, all columns | 0.2 s | 1,081,058 |
     | one page, 2 columns | 0.3 s | 28,444 |
     | `filter_terms="3D7"` (94 matches) | 1.1 s | 27,372 |

     Terra was never slow; the 60 s client timeout was 37 MB in transit. Paging
     alone is therefore not enough: one page of every column is still ~1 MB,
     roughly 270k tokens, so `max_response_bytes` (default 250,000, 0 disables)
     refuses an oversized page with instructions to pass `columns`, lower
     `page_size`, or raise the limit deliberately

### Workflow Monitoring & Status (7 tools)
4. ✅ `list_submissions` - List all submissions in a workspace
   - Returns full submission metadata including status, submitter, workflows
5. ✅ `get_submission_status` - Check workflow submission status by ID
   - Supports `max_workflows` parameter (default: 10, use 0 for all)
   - By default omits `inputResolutions` to reduce response size (94% smaller)
   - Set `include_inputs=True` to see full workflow input values
6. ✅ `get_job_metadata` - Get Cromwell metadata with progressive disclosure modes
   - **Summary mode (default)**: Returns structured summary (~1-2K tokens vs 100K+)
     - Workflow status, task counts by status, failed task details with errors
     - Optimized for LLM context efficiency
   - **Extract mode (semantic parameters)**: Extract specific data without loading full metadata
     - Semantic parameters: `task_name`, `output_name`, `shard_index` for intuitive extraction
     - Dot-path notation: `field_path="calls.*[0].runtimeAttributes"` for flexible queries
     - Supports wildcards for batch extraction across all tasks
     - Returns only requested data with size metrics
   - **Full download mode**: Complete Cromwell JSON with size warnings
     - Includes guidance to write to temp file and explore with jq/grep
     - Prevents context exhaustion by encouraging file-based exploration
7. ✅ `get_workflow_logs` - Fetch stderr/stdout from GCS
   - Returns GCS URLs by default (fast)
   - `fetch_content=True` to fetch actual log content from GCS
   - Smart truncation (first 5K + last 20K chars) by default when fetching
   - `truncate=False` for full logs when needed
   - `max_chars` parameter to customize truncation limit
8. ✅ `get_workflow_outputs` - Get output files from completed workflows
   - Returns workflow outputs dictionary (GCS paths and scalar values)
9. ✅ `get_workflow_cost` - Get cost information for workflows
   - Returns cost breakdown by compute, storage, network
   - Note: Cost data may be delayed (takes hours for GCP to process)
10. ✅ `get_batch_job_status` - Get Google Batch job status for infrastructure debugging
   - Extracts Batch job ID from Cromwell metadata
   - Queries Google Batch API for job status and events
   - Auto-detects: docker pull failures, preemption, OOM, quota issues
   - Returns timing info (run_duration, pre_run_duration) and Cloud Logging query

### Workflow Configuration & Management (5 tools)
11. ✅ `get_method_config` - Get method configuration details
    - Returns WDL workflow definition and configuration
    - Useful for verifying workflow versions match Git commits
12. ✅ `update_method_config` - Update/modify method configuration
    - Change workflow versions, inputs, outputs
    - Essential for switching between Git branches during development
    - Takes only the fields to change. Terra's update call *replaces* the config
      and rejects a partial body with HTTP 400, so the tool reads the current
      config, applies `updates` and sends the whole thing (issue #24)
    - `merge_nested=True` (default) merges dict fields (`inputs`, `outputs`,
      `methodRepoMethod`) key by key, and a key set to null is removed;
      `merge_nested=False` replaces each passed field whole
    - **Drops an inherited `methodUri` whenever `methodRepoMethod` is updated.**
      Terra trusts `methodUri` over `methodVersion`: sent a new version with the
      old URI it answers 200 and keeps the old version (verified live), which
      would make a version switch a silent no-op
    - Returns the config plus the same `validation` entry as `copy_method_config`;
      errors carry Terra's own message, and a 404 on the write is reported as
      Terra's complaint (usually a missing method snapshot), not as a missing config
13. ✅ `copy_method_config` - Duplicate method configuration to new name
    - Copy workflow configurations within workspace
    - Useful for creating test variants of workflows
    - Reads the source with `fapi.get_workspace_config` and creates it under the
      new name with `fapi.create_workspace_config`; FISS has no within-workspace
      copy, and `fapi.copy_config_from_repo` copies from the Agora methods
      repository instead (issue #22)
    - The copy starts at `methodConfigVersion` 1; copying a config onto itself is
      rejected before any API call
    - Terra answers the create with the config wrapped alongside its validation
      of the mappings (verified live). The tool returns the config's fields plus
      a `validation` entry (`ok`, `invalidInputs`, `missingInputs`,
      `extraInputs`, `invalidOutputs`), since a copy with broken mappings is
      created all the same
14. ✅ `submit_workflow` - Launch a WDL workflow
    - Submit workflows with specified method configuration
    - Supports both single entity and batch processing via expressions
    - Configurable call caching
    - `entity_type` and `entity_name` are optional: omit both (and `expression`)
      for a config with no root entity type. `entity_name` or `expression`
      without `entity_type` is rejected before any API call
    - `user_comment`, `delete_intermediate_output_files`,
      `memory_retry_multiplier` and `per_workflow_cost_cap` are passed through
15. ✅ `abort_submission` - Cancel a running workflow
    - Cancels all workflows in a submission

### Data Management (2 tools)
16. ✅ `upload_entities` - Upsert entity data in Terra data tables
    - Creates rows that don't exist yet, updates those that do (attributes not
      listed are left untouched)
    - Attribute values may be scalars, entity references, or entity-reference
      lists (`{"itemsType": "EntityReference", "items": [...]}`)
    - Supports batch uploads, including mixed `entityType`s in one call
    - Validates entity format (must be a dict with name, entityType, attributes)
      and rejects names containing tabs/newlines, which would corrupt the loadfile
    - Per-entity writes are not atomic: a mid-batch failure reports rows created
      and attributes written separately, since the loadfile step creates every
      row before any attribute PATCH runs
    - 404/403 on the loadfile step (the first API call) report workspace-not-found
      and access-denied explicitly, since that is where a bad workspace surfaces
17. ✅ `update_workspace_attributes` - Add, update or remove Workspace Data rows
    - Workspace Data (the Data tab's key/value table, `workspace.<key>` in configs)
      is stored as **workspace attributes, not entities**, so `upload_entities`
      cannot reach it. Wraps `fapi.update_workspace_attributes` (a PATCH of
      `AddUpdateAttribute` / `RemoveAttribute` operations)
    - `updates` maps key to value, null removes; keys not mentioned are untouched
    - **Terra stores a row's Description column as a separate attribute,
      `__DESCRIPTION__<key>`** (seen on live workspaces). `descriptions` sets it;
      removing a key also removes its description, and `__DESCRIPTION__` keys in
      `updates` are refused so the two cannot drift apart
    - `description` (dashboard markdown) and every prefixed name (`tag:tags`,
      `system:columnSettings`, which holds the data tables' column settings,
      `library:...`) are Terra's own metadata, refused unless
      `allow_reserved=True`. `default:` is refused too: Terra reports `default:foo`
      as `foo`, so the prefixed name would not match the stored key
    - Reads the current attributes first (`get_workspace(fields="workspace.attributes")`,
      ~40 KB on a large workspace) to report each key's `previous` value, skip
      unchanged values and absent removals, and refuse a description for a key
      that does not exist. A request with nothing to change sends no PATCH
    - Plain lists of scalars are sent typed, as Terra stores and returns them:
      `{"itemsType": "AttributeValue", "items": [...]}`. Any other list goes as
      a bare array, which Terra stores as raw JSON (verified live)
    - **Entity references are refused before any call.** Terra answers a single
      reference or a typed `EntityReference` list with HTTP 400 `Workspace
      attributes cannot reference entities` (verified live), and reads any
      object with both `entityType` and `entityName` as a reference, extra keys
      or not. A plain list made up only of references is refused as well: Terra
      would store it as a JSON array of objects, not as references. The same
      shape nested inside other JSON is stored as JSON and allowed
    - Unchanged detection compares JSON, because in Python `True == 1`, with
      whole floats read as integers: Terra stores `3.0` as `3` (verified live),
      so resending it would be a write that changes nothing
    - `descriptions` refuses `__DESCRIPTION__`-prefixed keys (the prefix would be
      doubled) and reserved names even with `allow_reserved=True`, since those
      are not rows and have no Description column
    - The result does not depend on the PATCH response's body, only its status
    - **A workspace name with a space needs the PATCH retried with the name
      percent-encoded twice** (`_patch_workspace_attributes`). Terra's front API
      decodes the name in this route and forwards it to Rawls unencoded, so the
      plain name gets HTTP 500 `Illegal URI reference` (source FireCloud) while
      the read on the same name answers 200. Verified live: plain name 500,
      `my%2520ws` 200. The plain name is always tried first and the retry runs
      only on that exact failure, so a fix on Terra's side cannot break it.
      Only spaces were tested, and the other write tools were not checked for
      the same fault

### GCS Bucket Access (4 tools, read-only)
18. ✅ `list_gcs_objects` - List objects in a GCS bucket or under a prefix
    - Supports recursive (default) or `ls`-style listing via `recursive=False` (uses `/` as delimiter)
    - `max_results` parameter caps return size; reports `truncated` flag
    - Returns objects with `name`, `size`, `content_type`, `updated`, `md5_hash`
19. ✅ `get_gcs_object_metadata` - Get metadata for a single GCS object
    - Returns size, content type, md5/crc32c hashes, timestamps, storage class
    - Does NOT download object content (cheap, fast)
    - Useful for size-checking before downloads
20. ✅ `read_gcs_object` - Read a portion of a GCS object inline
    - 100 KB default `max_bytes` cap to protect MCP context budget
    - Configurable `offset` for reading from middle of large files
    - Text content (UTF-8 decodable) returned in `content`
    - Binary content (gzip, BAM, etc.) returned base64-encoded in `content_base64`
21. ✅ `download_gcs_file` - Stream a complete GCS file to local disk
    - Safety: refuses to overwrite existing files unless `overwrite=True`
    - Safety: refuses if download would consume >90% of free disk space unless `skip_disk_check=True`
    - Safety: transfers to a temp file beside the destination and publishes it
      only after the size matches GCS metadata, so a failed or short transfer
      never leaves a partial file at `local_path`
    - Publishing honours the umask (`mkstemp` would otherwise leave every
      download mode 0600) and uses `os.link` when `overwrite=False`, so a file
      that appears during the transfer is not silently clobbered by `os.replace`
    - Both backends move the object's *stored* bytes (`raw_download` / undecoded
      stream), so a range lines up with the stored length even for an object
      with `Content-Encoding: gzip`; `get_workflow_logs` still decodes text
    - Reads and downloads are pinned to the generation reported by the preceding
      stat, so an overwrite mid-call cannot mix sizes, hashes and bytes
    - Auto-creates parent directories via `os.makedirs(exist_ok=True)`
    - Suitable for files too large for context (BAMs, FASTQs, large VCFs)

## FISS/Terra Context

### Key Terra Concepts
- **Workspace**: Container for data, workflows, and analyses (identified by namespace + name)
- **Data Tables**: Structured data (entities) used as workflow inputs
- **Method Configuration**: Workflow configuration that links a WDL method to specific inputs/outputs
  - Contains method snapshot ID (version), input/output mappings, and root entity type
  - Identified by configuration namespace + configuration name
  - Can be updated to point to different WDL versions (essential for development workflows)
- **Submission**: A workflow run, can contain multiple workflows
- **Workflow**: Individual WDL execution within a submission
- **Job**: Individual task execution within a workflow

### Portability: what is and is not Terra-deployment specific

- **The API host is not hardcoded.** Every call goes through FISS, which reads
  `root_url` from `[DEFAULT]` in `~/.fissconfig` (or `./.fissconfig`) and
  defaults to `https://api.firecloud.org/api/`. Verified: a `.fissconfig` with
  `root_url` set is honoured by `fccore.config_parse()`. Nothing in this
  repository assumes one institution's Terra.
- **Google-backed workspaces are assumed by two tool groups.** The GCS tools and
  `get_batch_job_status` depend on `gs://` buckets and Google Batch
  respectively, so they do not apply to a Terra workspace backed by Azure
  storage; the FISS tools are unaffected. `get_batch_job_status` also needs the
  workspace's Cromwell to be on Batch rather than the older Pipelines API.
- **Requester-pays buckets** are unsupported in both GCS backends (would need
  `userProject` / `user_project`).

### Important FISS API Notes
- API has rate limits - implement exponential backoff
- Workflow logs are in Google Cloud Storage (GCS), accessed via gs:// URLs
- Logs are duplicated in both GCS and GCP Batch Logs Explorer
- Submission status values: "Submitted", "Running", "Succeeded", "Failed", "Aborted"
- Job metadata includes Cromwell metadata with detailed execution info
- `fapi.get_workflow_metadata()` supports `include_key` and `exclude_key` parameters for filtering

### FISS API Functions Used

**Workspace & Discovery:**
- `fapi.list_workspaces(fields=...)` - List accessible workspaces; `fields` is a comma-separated list of dotted paths such as `workspace.namespace,workspace.name`, and without it Terra returns every field of every workspace
- `fapi.get_workspace(namespace, workspace, fields=None)` - Get workspace metadata and attributes (dashboard data); `fields="workspace.attributes"` returns only `{"workspace": {"attributes": {...}}}` (verified live)
- `fapi.list_entity_types(namespace, workspace)` - List data tables
- `fapi.get_entities_query(namespace, workspace, etype, page=, page_size=, filter_terms=, fields=)` - One page of entities; `fields` is a comma-separated string. Preferred over `fapi.get_entities`, which has no paging and times out on real tables

**Workflow Monitoring:**
- `fapi.list_submissions(namespace, workspace)` - List all submissions
- `fapi.get_submission(namespace, workspace, submission_id)` - Get submission status
- `fapi.get_workflow_metadata(namespace, workspace, submission_id, workflow_id, include_key, exclude_key)` - Get Cromwell metadata
- `fapi.get_workflow_outputs(namespace, workspace, submission_id, workflow_id)` - Get workflow outputs
- `fapi.get_workflow_cost(namespace, workspace, submission_id, workflow_id)` - Get cost information

**Workflow Management:**
- `fapi.get_workspace_config(namespace, workspace, cnamespace, config)` - Get method config details
- `fapi.update_workspace_config(namespace, workspace, cnamespace, configname, body)` - Update method config. `body` must be the **complete** config: the endpoint replaces, it does not merge, and a partial body is a 400
- `fapi.create_workspace_config(namespace, workspace, body)` - Create a method config; used with `get_workspace_config` to copy one within a workspace
- `fapi.create_submission(wnamespace, workspace, cnamespace, config, entity=, etype=, expression=, use_callcache=, user_comment=, delete_intermediate_output_files=, memory_retry_multiplier=, per_workflow_cost_cap=)` - Submit workflow. `entity` is the entity **name** and comes before `etype`, the entity type; always pass both by keyword (issue #20)
- `fapi.abort_submission(namespace, workspace, submission_id)` - Cancel submission

**Data Management:**
- `fapi.upload_entities(namespace, workspace, tsv_string, model="flexible")` - Import a TSV
  loadfile; takes a **string**, not a list of dicts. Used with a one-column
  `entity:<type>_id` header to create-or-noop rows
- `fapi.update_entity(namespace, workspace, etype, ename, updates)` - PATCH attributes on an
  *existing* entity; carries arbitrary JSON, so entity references work
- `fapi.update_workspace_attributes(namespace, workspace, attrs)` - PATCH workspace
  attributes (the Workspace Data table); `attrs` is a list of operations in the shape
  `fapi._attr_set()` / `fapi._attr_rem()` build

**Google Batch API:**
- `batch_v1.BatchServiceClient.get_job(name)` - Get Batch job status and events for infrastructure debugging

**Google Cloud Storage (read-only):**

All GCS access goes through `src/terra_mcp/gcs.py`, never `storage.Client()`
directly, because two backends have to be interchangeable (see "Two GCS
backends" below). The interface is `list_objects`, `stat_object`, `read_range`,
`read_text`, `download`; both backends return the same dict shapes and raise
`google.cloud.exceptions.NotFound` / `Forbidden`.

JSON backend (`google-cloud-storage`, default):
- `storage.Client()` - GCS client using Application Default Credentials
- `client.list_blobs(bucket, prefix=, max_results=, delimiter=)` - List objects in a bucket/prefix
- `client.bucket(name).get_blob(blob_name)` - Stat a blob (returns None if not found)
- `client.bucket(name).blob(name)` - Blob handle without a metadata round trip
- `blob.download_as_bytes(start=, end=)` - Download a byte range (inclusive end)
- `blob.download_to_filename(path)` - Stream a complete blob to local disk

XML backend (`requests`, for sandboxes that block `storage.googleapis.com`):
- `GET https://{bucket}.storage.googleapis.com/?list-type=2&prefix=&delimiter=&continuation-token=` - List (S3-compatible XML)
- `HEAD https://{bucket}.storage.googleapis.com/{key}` - Metadata from `x-goog-*` headers
- `GET ... {key}` with `Range: bytes=a-b` - Byte range read
- Auth: `google.auth.default(scopes=[devstorage.read_only])` + `creds.refresh()`, `Authorization: Bearer`

### Claude Science support is macOS-only

The connector install path (`scripts/install-claude-science.sh`, the README's
Claude Science section) was written and tested only on macOS, and the installer
dies on anything else: `[[ "$(uname -s)" == "Darwin" ]] || die ...`. Claude
Science also runs on Windows 11 and Linux x64, and nothing in the server is
macOS-specific, but the install layout is built around macOS particulars (a
Homebrew interpreter outside `$HOME`, `/opt/fiss-mcp`, `/private/tmp`, the
observed sandbox behaviour) and Windows has different local-connector rules
(command must start with `npx`, `node`, `python` or a full path; `npm`, `.cmd`,
`.bat` and `.ps1` launches are unsupported). Supporting either means working out
and *testing* a new layout, not editing the docs.

### Two GCS backends (`--gcs-backend`)

- **Why**: Claude Science runs local MCP servers in a sandbox that permanently
  blocks `storage.googleapis.com`, the only host the GCS **JSON** API is served
  on. Its UI allows a bucket's own hostname
  (`{bucket}.storage.googleapis.com`), which serves the GCS **XML** API. So
  `client_options={"api_endpoint": ...}` cannot rescue the stock client; a
  second code path was required.
- **`auto` (default)**: try JSON once; on a connection-level failure (proxy
  refusal, DNS) switch to XML and latch that for the process. A 403/404 *from
  GCS* means the host is reachable and must not trigger a switch - that
  distinction lives in `gcs._looks_unreachable`.
- **The probe must be retry-bounded.** `google-cloud-storage`'s `DEFAULT_RETRY`
  has a 120 s deadline and retries `requests.ConnectionError`, of which
  `ProxyError` is a subclass, so an unbounded probe would retry a blocked host
  for two minutes and the MCP client would time out before `auto` ever fell
  back. While `_active_backend is None`, every JSON call passes
  `DEFAULT_RETRY.with_timeout(PROBE_TIMEOUT_SECONDS)`; afterwards the library
  default applies. Measured: the bounded policy gives up in 8 s over 5 attempts.
- **Detection runs off the `__cause__` chain.** A bounded retry raises
  `google.api_core.exceptions.RetryError`, *not* the `ProxyError`, so
  `_looks_unreachable` has to walk `__cause__` / `__context__`. Break that and
  `auto` silently stops falling back.
- **The backend latches only after the XML call succeeds.** Latching on the
  strength of a failed JSON call alone would let one transient reset degrade a
  whole session to XML semantics (null `time_created`, no listing
  `content_type`, ETag-derived `md5_hash`).
- **The JSON client is cached** in a module global and cleared by
  `set_backend()`; `tests/conftest.py` resets that state around every test,
  since almost every test patches `storage.Client`.
- **Deliberate XML-side gaps**: no `time_created` (not reported), no
  `content_type` in listings, and listing `md5_hash` comes from the ETag so it
  is `None` for composite objects. Requester-pays buckets are unsupported in
  both backends (Terra workspace buckets are not requester-pays).
- **Project is optional**: `storage.Client()` raises `EnvironmentError: Project
  was not passed...` with user ADC and no readable gcloud config. Reads never
  use the project, so `gcs._json_client()` falls back to a placeholder; the XML
  backend needs no project at all.

### Logging: `ctx.*` must be awaited

`Context.info/debug/warning/error` are coroutines in FastMCP >= 3. Calling one
without `await` drops the message and only emits a `RuntimeWarning`, which hid
the real exception behind every "verify your Google credentials" error.
`tests/test_server.py::TestServerInitialization::test_every_ctx_log_call_is_awaited`
walks the AST and fails if any `ctx.*` call is unawaited or sits in a sync
`def`. Helpers that log therefore have to be `async` (`_check_write_access`,
`_fetch_gcs_log`).

Errors go through `_log_error(ctx, message)`, which both sends the MCP log
notification and mirrors the message (with traceback, when in an except block)
to stderr - Claude Science surfaces only stderr. Generic handlers also append
`Underlying error: {type(e).__name__}: {e}` to their `ToolError` text, since
masked messages made failures undiagnosable from the client side.

## Development Notes & Learnings

### Test-Driven Development (TDD)
- All tools were implemented following TDD principles: write tests first, then implement
- 90+ total tests with comprehensive coverage
- Comprehensive test coverage includes:
  - Success scenarios for all tools
  - Error handling (404, 403, 400, 409 responses)
  - Edge cases (empty data, invalid formats, truncation)
  - Helper function tests (GCS log fetching, truncation logic)
  - Read-only mode safety feature (7 dedicated tests)
- Tests use mocked FISS API responses for fast, deterministic execution
- Mock GCS client for log fetching tests to avoid external dependencies
- **`enable_writes` pytest fixture**: Temporarily enables write operations for testing write tools
  - Ensures write tool tests pass while preserving read-only default behavior
  - Automatically restores original state after each test

### Testing with FastMCP
- FastMCP uses decorators that wrap functions in `FunctionTool` objects
- Access underlying function via `.fn` attribute: `mcp._tool_manager._tools["tool_name"].fn`
- Always import `ToolError` from `fastmcp.exceptions`, not `fastmcp` directly
- Use `pytest.mark.asyncio` for all async tool tests
- Mock context object (`ctx = AsyncMock()`) for logging verification - `MagicMock` fails on `await ctx.info(...)` since FastMCP 3 made the log methods coroutines
- GCS tests patch `terra_mcp.gcs.storage.Client` (the module that now owns the client), not `terra_mcp.server.storage.Client`

### Git Workflow Best Practices
- **Never amend pushed commits**: Once a commit has been pushed to a remote branch, do not use `git commit --amend`. This rewrites history and requires force pushing, which can cause issues for collaborators.
- **Create new commits for fixes**: If you need to fix something after pushing, create a new commit with the fix rather than amending the previous one.
- **Use feature branches**: Create a feature branch for each new feature or bug fix. This keeps the main branch clean and makes PRs easier to review.
- **Commit message format**: Use clear, descriptive commit messages. Include a summary line, optional body, and `Co-Authored-By` trailer when appropriate.

### Running behind a SOCKS proxy (`socksio`)

httpx, which fastmcp uses, builds a transport for **every** proxy present in the
environment when a client is constructed, so a `socks5h://` value in `ALL_PROXY`
raises `ImportError: Using SOCKS proxy, but the 'socksio' package is not
installed` at startup even when all real traffic goes through the plain HTTP
proxy in `HTTPS_PROXY`. Claude Science's sandbox sets exactly that, so `socksio`
is a declared dependency. Our own calls are unaffected: `requests` selects the
explicit `https` proxy, so the GCS XML backend needs no `PySocks`.

### FISS Installation
- The `setuptools<80` / `--no-build-isolation` workaround (fiss#192) was removed after firecloud 0.16.39 fixed the upstream issue (fiss#200)
- Standard `pip install -e ".[dev]"` now works without special steps
- The floor is `firecloud>=0.16.41`: `submit_workflow` always passes
  `per_workflow_cost_cap`, which `fapi.create_submission` first accepts in
  0.16.41, so any older firecloud turns every submission into a `TypeError`. CI
  installs the newest firecloud and cannot catch a floor that is too low;
  `test_submit_workflow_optional_settings_default_to_fiss_defaults` fails on such
  a version because it reads the real signature

### GCS Log Fetching
- Use `google-cloud-storage` library to fetch log content
- Parse gs:// URLs: `gs://bucket/path/to/file` → bucket="bucket", blob="path/to/file"
- Logs can be large (>1MB), always provide truncation options
- Smart truncation preserves context (first 5K) and errors (last 20K)
- Return both URLs and optional content for flexibility
- Handle GCS fetch failures gracefully (return None, log error)

### Progressive Disclosure Pattern for get_job_metadata
- **Design goal**: Prevent LLM context exhaustion by forcing agents to request only what they need
- **Two-mode approach optimized for LLM agents**:
  1. **Summary mode (default)**: Structured, semantic summary (~1-2K tokens)
     - Workflow status, task counts, failed task details with errors
     - Helper function `_build_metadata_summary()` extracts actionable information
     - Perfect for initial debugging and understanding workflow state
  2. **Extract mode (semantic parameters + dot-path)**: Targeted field extraction
     - Semantic parameters match how agents think: `task_name="illumina_demux"`, `output_name="commonBarcodes"`
     - Supports scatter/gather: `shard_index=5` to select specific shard
     - Dot-path notation for flexible extraction: `field_path="calls.*[0].runtimeAttributes"`
     - Wildcard support for batch extraction: `calls.*.runtimeAttributes` gets all task runtimes
     - Custom dot-path parser (no external dependencies, no query language syntax to learn)
     - Clear error messages show available options when paths fail
     - Agents should make multiple extract calls if they need several pieces of data
- **No full download mode**: Originally included as an "escape hatch", but agents would use it and blow up their context. Removed to prevent footgun scenario. Everything is accessible via extract mode.
- **Why semantic parameters instead of JMESPath**:
  - LLM agents struggled with JMESPath syntax despite documentation
  - Semantic parameters are intuitive and discoverable via type hints
  - Dot-path notation is simpler and matches how agents reference JSON in conversation
  - No external library dependency, smaller attack surface
  - Better error messages with available options (shows task names, output names, etc.)
- **Discoverability for LLM agents**:
  - Mode parameter uses `Literal` type hints - visible in tool schema
  - Rich docstring with clear usage patterns and real-world examples
  - Default mode (summary) is safest and most useful
  - Warning messages guide agents away from dangerous patterns
  - Parameter validation provides helpful suggestions when mistakes occur

### FISS API Quirks & Debugging
- **Critical bug**: `include_key` parameter in `get_workflow_metadata` returns empty nested data
  - Symptom: Using `include_key=["calls", "status"]` returns `calls: {}` (empty dict)
  - Root cause: FISS API filters out nested data within included keys
  - Solution: Use `exclude_key` instead to filter out unwanted fields
  - Impact: Without this fix, `get_workflow_logs` returns 0 tasks with no log data
- **Check FISS signatures, and assert on what is sent**: two write tools shipped
  broken because their arguments did not match the FISS function they called.
  `submit_workflow` passed entity type and name positionally in the wrong order
  (issue #20), and `copy_method_config` called `fapi.copy_config_from_repo` with
  one argument too few, raising `TypeError` on every call (issue #22). Both had
  passing tests, because the tests patched the `fapi` function and asserted only
  on the mock's return value, and a `MagicMock` accepts any arguments. A test for
  a tool that calls FISS must assert on `call_args`. Verify a signature with
  `inspect.signature(fapi.<name>)` rather than from memory or from this file.
- **Terra answers config writes with a wrapper, and saves broken configs**:
  both the create and the update endpoint return
  `{"methodConfiguration": {...}, "invalidInputs": {...}, "missingInputs": [...], "extraInputs": [...], "invalidOutputs": {...}, "validInputs": [...], "validOutputs": [...]}`
  with HTTP 200/201 even when mappings are invalid. `_config_with_validation`
  flattens that into the config plus a `validation` entry for both tools.
- **Debugging strategy for empty data**:
  1. Test the tool by calling the function directly (bypass MCP protocol)
  2. Compare API response with/without filtering parameters
  3. Check if the issue is with parameter filtering vs. actual missing data
  4. Add regression tests to prevent the bug from returning
- **Local testing workflow for MCP tools**:
  ```python
  # Import and call tool functions directly for fast debugging
  from terra_mcp.server import mcp
  tool_fn = mcp._tool_manager._tools["tool_name"].fn
  result = await tool_fn(params..., ctx=MagicMock())
  ```
- **MCP server reconnection**: After fixing code, use `claude mcp reconnect <server-name>` to reload without restarting Claude Code
- **Smart truncation effectiveness**: Real-world test showed 88% size reduction (208K→25K chars) while preserving error messages

### MCP Server Design Patterns
- Long-running workflows: Claude will need to poll status, MCP is stateless
- Always provide sensible defaults but allow full data access when needed
- Use `Annotated` type hints for parameter descriptions (visible to LLMs)
- Two-tier error handling: `ToolError` for user-facing, masked exceptions for internal
- Comprehensive error messages with actionable next steps
- Validation before API calls to catch errors early
- Consistent response formats across all tools
- **Context size optimization**: Default to minimal responses to avoid exhausting LLM context
  - `get_job_metadata` uses progressive disclosure with two modes:
    - **Summary mode (default)**: Structured summary optimized for LLMs (~1-2K tokens vs 100K+)
    - **Extract mode**: Semantic parameters + dot-path notation to extract only needed data
    - Agents should make multiple extract calls if they need several pieces of data
  - `get_submission_status` omits `inputResolutions` by default (94% size reduction: 30K→1.7K tokens for 9 workflows)
    - Set `include_inputs=True` to see full workflow input values when debugging
    - Real-world impact: Critical for submissions with many workflows to avoid context exhaustion

### Code Quality & CI/CD
- Ruff for linting and formatting (enforced in CI)
- GitHub Actions workflow with test matrix (Python 3.11, 3.12)
- Codecov integration for coverage tracking
- Formatting check prevents commits with style violations

## Skills Implementation

### Overview
MCP Skills are procedural knowledge files that teach Claude how to perform multi-step workflows. Skills are served via FastMCP's `SkillsDirectoryProvider` and discovered from `SKILL.md` files.

### Why Skills?
- **Centralized procedural knowledge**: Multi-step workflows were duplicated across tool docstrings
- **Lazy loading**: Skills are loaded only when relevant to the task
- **Discoverability**: Skills have descriptions that help Claude find them automatically
- **Context efficiency**: Tool docstrings stay focused on individual tool usage

### Skills Location
Skills are stored in `src/terra_mcp/skills/` with this structure:
```
skills/
├── debug-workflow-failure/
│   └── SKILL.md
├── extract-workflow-data/
│   └── SKILL.md
├── submit-workflow-safely/
│   └── SKILL.md
├── navigate-subworkflows/
│   └── SKILL.md
└── manage-context-size/
    └── SKILL.md
```

### SKILL.md Format
Each SKILL.md file has YAML frontmatter with two **required** fields, `name` and
`description`. `name` must match the skill's directory exactly; `description`
helps Claude discover when to use it:
```markdown
---
name: debug-workflow-failure
description: Debug failed Terra/Cromwell workflow submissions. Use when analyzing failed submissions...
---

# Skill Title

Step-by-step instructions...
```

Both fields come from the [Agent Skill specification](https://agentskills.io/specification),
which constrains them: `name` is 1-64 characters of lowercase letters, digits and
hyphens, with no leading, trailing or consecutive hyphens, and must equal the
directory name; `description` is 1-1024 characters. FastMCP's newer
`SkillsDirectoryProvider` validates every folder against that spec and **refuses
to start the server** if one fails, so an invalid skill is a startup failure, not
a cosmetic gap. `TestSkills::test_skills_satisfy_agent_skill_spec` guards this by
calling FastMCP's own `Skill.from_directory`, so the test enforces exactly what
the runtime does, and it discovers skills recursively.

### Design Decisions
1. **Full docstrings remain unchanged**: Tool docstrings contain complete procedural guidance since Claude Code doesn't yet consume MCP-served skills
2. **Skills are future-ready**: Skills are served via MCP resources for when clients add support
3. **Skills consolidate knowledge**: Multi-step workflows documented in both docstrings AND skills
4. **FastMCP version**: Skills require FastMCP >=4.2.0. `server.py` imports
   `SkillsDirectoryProvider` from `fastmcp.skills.provider`, which first ships in
   4.2.0 (it is absent in 4.1.8) and replaces `fastmcp.server.providers.skills`,
   removed in 4.3. Because the new path is present from 4.2.0 onward, no upper
   bound is needed. The provider registers `SkillsExtension`, so skills are served
   both as `skill://` resources and through the MCP skills extension; the
   `skill://` surface is unchanged by the migration.

### Current Limitation
Claude Code (and similar agents) do not currently consume skills served via MCP resources. They have their own native skills system that reads from `~/.claude/skills/` directories. The SkillsDirectoryProvider exposes skills for future MCP client support, but users who want to use these skills with Claude Code would need to manually copy them to their local skills directory.

### Adding New Skills
1. Create a new directory under `src/terra_mcp/skills/` with a descriptive kebab-case name
2. Create `SKILL.md` with YAML frontmatter containing **both** a `name` field (identical
   to the directory name) and a `description` field — see "SKILL.md Format" above for the
   spec's constraints on each
3. Write clear, step-by-step instructions with code examples
4. Add test for the new skill in `tests/test_server.py`
5. Run `pytest tests/test_server.py::TestSkills` — the spec check will reject a skill whose
   `name` is missing, malformed, or out of step with its directory

## Future Enhancements

Potential areas for expansion beyond the current 22 tools:

### Workflow Analysis & Optimization
- Automatic cost optimization suggestions based on resource usage
- Call-caching analysis and recommendations
- Workflow performance profiling and bottleneck identification
- Historical trend analysis for workflow execution times and costs

### Enhanced Error Handling & Reliability
- Automatic retry logic for transient API failures
- Exponential backoff for rate limit handling
- Batch operation support with progress tracking
- Detailed validation of WDL inputs before submission

### WDL Integration
- WDL parsing and syntax validation
- Integration with WDL linting tools (womtool, miniwdl)
- WDL dependency analysis and visualization
- Automatic WDL variable extraction for input mapping

### Advanced Data Operations
- Bulk entity operations with transaction support
- Workspace cloning and migration tools
- Entity query language with complex filters
- Pagination support for large entity tables
- TSV import/export for entity data

### Terra Platform Integration
- Terra notebook operations and management
- Workspace data model visualization
- Bucket management and access control
- Billing project administration

### Developer Experience
- Interactive workflow debugging with breakpoints
- Workflow execution replay and what-if analysis
- Integration with IDE extensions (VS Code, PyCharm)
- Workflow template library and scaffolding
