"""Tests for Terra.Bio MCP Server

Basic test suite to verify server initialization, tool registration,
and error handling with mocked FISS API calls.
"""

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# FastMCP 3.x: decorated functions are directly callable, import them for testing
from terra_mcp import server as terra_server
from terra_mcp.server import mcp


@pytest.fixture
def enable_writes():
    """Pytest fixture to temporarily enable write operations for testing"""
    import terra_mcp.server as server_module

    original_allow_writes = server_module.ALLOW_WRITES
    server_module.ALLOW_WRITES = True
    yield
    server_module.ALLOW_WRITES = original_allow_writes


class TestServerInitialization:
    """Test basic server setup and configuration"""

    def test_every_ctx_log_call_is_awaited(self):
        """Context.info/error/warning/debug are coroutines under FastMCP >= 3.

        Calling one without awaiting it drops the log line silently (and emits
        only a RuntimeWarning), which hid the real cause of tool failures. Walk
        the AST instead of trusting review: any ctx.* call that is not the
        direct child of an Await, or that sits in a sync def, is the bug.
        """
        import ast
        import inspect

        import terra_mcp.server

        tree = ast.parse(inspect.getsource(terra_mcp.server))

        # Identity, not line number: two calls on one line, or a ctx.* call
        # nested as an argument inside a different awaited call, would both look
        # awaited if this keyed on position.
        awaited = {
            id(node.value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
        }

        def ctx_calls(root):
            return [
                node
                for node in ast.walk(root)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "ctx"
            ]

        unawaited = [
            (call.lineno, call.col_offset) for call in ctx_calls(tree) if id(call) not in awaited
        ]
        assert unawaited == []
        in_sync_defs = [
            (func.name, call.lineno)
            for func in ast.walk(tree)
            if isinstance(func, ast.FunctionDef)
            for call in ctx_calls(func)
        ]
        assert in_sync_defs == []

    def test_server_exists(self):
        """Verify MCP server instance exists"""
        assert mcp is not None
        assert mcp.name == "Terra.Bio MCP Server"

    @pytest.mark.asyncio
    async def test_server_has_tools(self):
        """Verify all Phase 1, Phase 2, Phase 3, and Phase 4 tools are registered"""
        # FastMCP 3.x: use list_tools() to get registered tools
        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}

        # Verify all Phase 1 tools are present
        assert "list_workspaces" in tool_names
        assert "get_workspace_metadata" in tool_names
        assert "get_workspace_data_tables" in tool_names
        assert "get_submission_status" in tool_names
        assert "get_job_metadata" in tool_names
        assert "get_workflow_logs" in tool_names

        # Verify all Phase 2 tools are present
        assert "list_submissions" in tool_names
        assert "get_workflow_outputs" in tool_names
        assert "get_workflow_cost" in tool_names

        # Verify all Phase 3 tools are present
        assert "get_entities" in tool_names
        assert "get_method_config" in tool_names
        assert "update_method_config" in tool_names
        assert "copy_method_config" in tool_names
        assert "submit_workflow" in tool_names
        assert "abort_submission" in tool_names

        # Verify all Phase 4 tools are present
        assert "upload_entities" in tool_names
        assert "update_workspace_attributes" in tool_names

        # Verify GCS read-only tools are present
        assert "list_gcs_objects" in tool_names
        assert "get_gcs_object_metadata" in tool_names
        assert "read_gcs_object" in tool_names
        assert "download_gcs_file" in tool_names


class TestListWorkspaces:
    """Test list_workspaces tool"""

    @pytest.mark.asyncio
    async def test_list_workspaces_success(self):
        """Test successful workspace listing"""
        # Mock FISS API response
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [
            {
                "workspace": {
                    "namespace": "test-namespace",
                    "name": "test-workspace",
                    "createdBy": "user@example.com",
                    "createdDate": "2024-01-01T00:00:00Z",
                }
            },
            {
                "workspace": {
                    "namespace": "another-namespace",
                    "name": "another-workspace",
                    "createdBy": "user2@example.com",
                    "createdDate": "2024-02-01T00:00:00Z",
                }
            },
        ]

        with patch("terra_mcp.server.fapi.list_workspaces", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            list_workspaces_fn = terra_server.list_workspaces

            # Create mock context
            ctx = AsyncMock()
            result = await list_workspaces_fn(ctx)

            # Verify result structure (sorted by namespace, then name)
            assert result["count"] == 2
            assert result["matching"] == 2
            assert result["total_accessible"] == 2
            assert result["truncated"] is False
            rows = result["workspaces"]
            assert rows[0]["namespace"] == "another-namespace"
            assert rows[0]["name"] == "another-workspace"
            assert rows[1]["namespace"] == "test-namespace"
            assert rows[1]["created_by"] == "user@example.com"

    @staticmethod
    def _many(count):
        """A Terra response with `count` workspaces across two namespaces."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [
            {
                "workspace": {
                    "namespace": "broad-firecloud-dsde-methods" if i % 2 else "other-ns",
                    "name": f"sr-malaria-{i}" if i % 3 == 0 else f"project-{i}",
                    "createdBy": "user@example.com",
                    "createdDate": "2024-01-01T00:00:00Z",
                }
            }
            for i in range(count)
        ]
        return mock_response

    @pytest.mark.asyncio
    async def test_requests_only_the_four_fields_it_returns(self):
        """Issue #16: Terra otherwise sends every field of every workspace."""
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(3)) as listing:
            await terra_server.list_workspaces(AsyncMock())

        assert listing.call_args.kwargs["fields"] == terra_server.WORKSPACE_LIST_FIELDS

    @pytest.mark.asyncio
    async def test_falls_back_when_terra_rejects_the_fields_parameter(self):
        rejected = MagicMock(status_code=400)
        accepted = self._many(2)

        with patch(
            "terra_mcp.server.fapi.list_workspaces", side_effect=[rejected, accepted]
        ) as listing:
            result = await terra_server.list_workspaces(AsyncMock())

        assert listing.call_count == 2
        assert listing.call_args_list[1].kwargs == {}  # retried without fields
        assert result["count"] == 2

    @pytest.mark.asyncio
    async def test_name_contains_filters_case_insensitively(self):
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(30)):
            result = await terra_server.list_workspaces(AsyncMock(), name_contains="SR-Malaria")

        assert result["matching"] == 10  # every third of 30
        assert result["total_accessible"] == 30
        assert all("sr-malaria" in w["name"] for w in result["workspaces"])
        assert result["filters"]["name_contains"] == "SR-Malaria"

    @pytest.mark.asyncio
    async def test_namespace_filters_exactly(self):
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(10)):
            result = await terra_server.list_workspaces(
                AsyncMock(), namespace="BROAD-FireCloud-DSDE-Methods"
            )

        assert result["matching"] == 5
        assert {w["namespace"] for w in result["workspaces"]} == {"broad-firecloud-dsde-methods"}

    @pytest.mark.asyncio
    async def test_filters_combine(self):
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(30)):
            result = await terra_server.list_workspaces(
                AsyncMock(), namespace="other-ns", name_contains="sr-malaria"
            )

        assert all(
            w["namespace"] == "other-ns" and "sr-malaria" in w["name"] for w in result["workspaces"]
        )

    @pytest.mark.asyncio
    async def test_limit_caps_the_rows_and_reports_truncation(self):
        """The reported case was 2,234 workspaces."""
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(2234)):
            result = await terra_server.list_workspaces(AsyncMock())

        assert result["count"] == 100  # default limit
        assert result["matching"] == 2234
        assert result["total_accessible"] == 2234
        assert result["truncated"] is True

    @pytest.mark.asyncio
    async def test_limit_none_returns_everything(self):
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(2234)):
            result = await terra_server.list_workspaces(AsyncMock(), limit=None)

        assert result["count"] == 2234
        assert result["truncated"] is False

    @pytest.mark.asyncio
    async def test_rows_are_sorted_by_namespace_then_name(self):
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(20)):
            result = await terra_server.list_workspaces(AsyncMock())

        keys = [(w["namespace"], w["name"]) for w in result["workspaces"]]
        assert keys == sorted(keys)

    @pytest.mark.asyncio
    async def test_no_match_is_an_empty_result_not_an_error(self):
        with patch("terra_mcp.server.fapi.list_workspaces", return_value=self._many(10)):
            result = await terra_server.list_workspaces(AsyncMock(), name_contains="nothing-here")

        assert result["count"] == 0
        assert result["matching"] == 0
        assert result["workspaces"] == []
        assert result["total_accessible"] == 10

    @pytest.mark.asyncio
    async def test_list_workspaces_api_error(self):
        """Test handling of FISS API errors"""
        from fastmcp.exceptions import ToolError

        # Mock failed API response
        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"

        with patch("terra_mcp.server.fapi.list_workspaces", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            list_workspaces_fn = terra_server.list_workspaces

            ctx = AsyncMock()

            # Should raise ToolError with actionable message
            with pytest.raises(ToolError) as exc_info:
                await list_workspaces_fn(ctx)

            assert "Failed to fetch workspaces" in str(exc_info.value)
            assert "500" in str(exc_info.value)


class TestGetWorkspaceMetadata:
    """Test get_workspace_metadata tool"""

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_success(self):
        """Test successful workspace metadata retrieval"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "accessLevel": "OWNER",
            "workspace": {
                "namespace": "test-ns",
                "name": "test-ws",
                "workspaceId": "abc-123",
                "bucketName": "fc-abc-123",
                "googleProject": "broad-test-project",
                "createdBy": "user@example.com",
                "createdDate": "2024-01-01T00:00:00Z",
                "lastModified": "2024-02-01T00:00:00Z",
                "isLocked": False,
                "authorizationDomain": [
                    {"membersGroupName": "auth-domain-1"},
                ],
                "attributes": {
                    "description": "# Dashboard\nThis is the dashboard description.",
                    "tag:tags": {"itemsType": "AttributeValue", "items": ["wgs", "qc"]},
                    "custom_field": "custom_value",
                },
            },
        }

        with patch("terra_mcp.server.fapi.get_workspace", return_value=mock_response):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()
            result = await get_workspace_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
            )

            assert result["workspace"] == "test-ns/test-ws"
            assert result["description"] == "# Dashboard\nThis is the dashboard description."
            assert result["attributes"]["custom_field"] == "custom_value"
            assert "tag:tags" in result["attributes"]
            assert result["bucket_name"] == "fc-abc-123"
            assert result["google_project"] == "broad-test-project"
            assert result["workspace_id"] == "abc-123"
            assert result["created_by"] == "user@example.com"
            assert result["created_date"] == "2024-01-01T00:00:00Z"
            assert result["last_modified"] == "2024-02-01T00:00:00Z"
            assert result["is_locked"] is False
            assert result["authorization_domain"] == ["auth-domain-1"]
            assert result["access_level"] == "OWNER"

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_empty_attributes(self):
        """Test workspace with no description and no attributes"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "accessLevel": "READER",
            "workspace": {
                "namespace": "test-ns",
                "name": "test-ws",
                "workspaceId": "xyz-789",
                "bucketName": "fc-xyz-789",
                "googleProject": "test-project",
                "createdBy": "user@example.com",
                "createdDate": "2024-01-01T00:00:00Z",
                "lastModified": "2024-01-01T00:00:00Z",
                "isLocked": True,
                "authorizationDomain": [],
                "attributes": {},
            },
        }

        with patch("terra_mcp.server.fapi.get_workspace", return_value=mock_response):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()
            result = await get_workspace_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
            )

            assert result["description"] == ""
            assert result["attributes"] == {}
            assert result["authorization_domain"] == []
            assert result["is_locked"] is True
            assert result["access_level"] == "READER"

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_missing_attributes_key(self):
        """Test workspace where 'attributes' key is missing entirely"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "accessLevel": "OWNER",
            "workspace": {
                "namespace": "test-ns",
                "name": "test-ws",
            },
        }

        with patch("terra_mcp.server.fapi.get_workspace", return_value=mock_response):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()
            result = await get_workspace_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
            )

            assert result["description"] == ""
            assert result["attributes"] == {}
            assert result["bucket_name"] is None
            assert result["is_locked"] is False

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_not_found(self):
        """Test handling of non-existent workspace"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_workspace", return_value=mock_response):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workspace_metadata_fn(
                    workspace_namespace="nonexistent",
                    workspace_name="workspace",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg
            assert "nonexistent/workspace" in error_msg

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_access_denied(self):
        """Test handling of permission errors"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 403

        with patch("terra_mcp.server.fapi.get_workspace", return_value=mock_response):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workspace_metadata_fn(
                    workspace_namespace="restricted",
                    workspace_name="workspace",
                    ctx=ctx,
                )

            assert "Access denied" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_server_error(self):
        """Test handling of unexpected HTTP error"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 500
        mock_response.text = "Internal Server Error"

        with patch("terra_mcp.server.fapi.get_workspace", return_value=mock_response):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workspace_metadata_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    ctx=ctx,
                )

            assert "HTTP 500" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_get_workspace_metadata_unexpected_exception(self):
        """Test handling of unexpected exception during API call"""
        from fastmcp.exceptions import ToolError

        with patch(
            "terra_mcp.server.fapi.get_workspace",
            side_effect=ConnectionError("network failure"),
        ):
            get_workspace_metadata_fn = terra_server.get_workspace_metadata

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workspace_metadata_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    ctx=ctx,
                )

            assert "Failed to fetch workspace metadata" in str(exc_info.value)


class TestGetWorkspaceDataTables:
    """Test get_workspace_data_tables tool"""

    @pytest.mark.asyncio
    async def test_get_data_tables_success(self):
        """Test successful data table retrieval"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "participant": {"count": 100, "idName": "participant_id", "attributeNames": []},
            "sample": {"count": 500, "idName": "sample_id", "attributeNames": []},
        }

        with patch("terra_mcp.server.fapi.list_entity_types", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            get_workspace_data_tables_fn = terra_server.get_workspace_data_tables

            ctx = AsyncMock()
            result = await get_workspace_data_tables_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
            )

            assert result["workspace"] == "test-ns/test-ws"
            assert len(result["tables"]) == 2
            assert result["tables"][0]["name"] == "participant"
            assert result["tables"][0]["count"] == 100
            assert result["tables"][1]["name"] == "sample"
            assert result["tables"][1]["count"] == 500

    @pytest.mark.asyncio
    async def test_reports_column_names_for_choosing_get_entities_columns(self):
        """Issue #15: picking `columns` requires knowing the names up front."""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "sample": {
                "count": 3473,
                "idName": "sample_id",
                "attributeNames": ["cram_path", "cram_index", "tissue_type"],
            },
            "participant": {"count": 10, "idName": "participant_id"},
        }

        with patch("terra_mcp.server.fapi.list_entity_types", return_value=mock_response):
            result = await terra_server.get_workspace_data_tables("ns", "ws", AsyncMock())

        tables = {t["name"]: t for t in result["tables"]}
        assert tables["sample"]["columns"] == ["cram_path", "cram_index", "tissue_type"]
        assert tables["sample"]["column_count"] == 3
        assert tables["sample"]["count"] == 3473
        # a response without attributeNames must not blow up
        assert tables["participant"]["columns"] == []
        assert tables["participant"]["column_count"] == 0

    @pytest.mark.asyncio
    async def test_get_data_tables_workspace_not_found(self):
        """Test handling of non-existent workspace"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.list_entity_types", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            get_workspace_data_tables_fn = terra_server.get_workspace_data_tables

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workspace_data_tables_fn(
                    workspace_namespace="nonexistent",
                    workspace_name="workspace",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg
            assert "nonexistent/workspace" in error_msg

    @pytest.mark.asyncio
    async def test_get_data_tables_access_denied(self):
        """Test handling of permission errors"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 403

        with patch("terra_mcp.server.fapi.list_entity_types", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            get_workspace_data_tables_fn = terra_server.get_workspace_data_tables

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workspace_data_tables_fn(
                    workspace_namespace="restricted",
                    workspace_name="workspace",
                    ctx=ctx,
                )

            assert "Access denied" in str(exc_info.value)


class TestGetSubmissionStatus:
    """Test get_submission_status tool"""

    @pytest.mark.asyncio
    async def test_get_submission_status_success(self):
        """Test successful submission status retrieval with inputResolutions omitted by default"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "submissionId": "abc-123",
            "status": "Succeeded",
            "submissionDate": "2024-01-01T10:00:00Z",
            "workflows": [
                {
                    "workflowId": "wf-1",
                    "status": "Succeeded",
                    "inputResolutions": [
                        {"inputName": "test.input1", "value": "gs://bucket/file1.txt"}
                    ],
                },
                {
                    "workflowId": "wf-2",
                    "status": "Succeeded",
                    "inputResolutions": [
                        {"inputName": "test.input2", "value": "gs://bucket/file2.txt"}
                    ],
                },
                {
                    "workflowId": "wf-3",
                    "status": "Failed",
                    "inputResolutions": [
                        {"inputName": "test.input3", "value": "gs://bucket/file3.txt"}
                    ],
                },
            ],
        }

        with patch("terra_mcp.server.fapi.get_submission", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            get_submission_status_fn = terra_server.get_submission_status

            ctx = AsyncMock()
            result = await get_submission_status_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="abc-123",
                ctx=ctx,
            )

            assert result["submission_id"] == "abc-123"
            assert result["status"] == "Succeeded"
            assert result["workflow_count"] == 3
            assert result["status_summary"]["Succeeded"] == 2
            assert result["status_summary"]["Failed"] == 1
            assert len(result["workflows"]) == 3

            # Verify inputResolutions is omitted by default
            for workflow in result["workflows"]:
                assert "inputResolutions" not in workflow
                assert "workflowId" in workflow  # Other fields still present
                assert "status" in workflow

    @pytest.mark.asyncio
    async def test_get_submission_status_with_many_workflows(self):
        """Test that workflow list is limited to 10"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "submissionId": "abc-123",
            "status": "Running",
            "submissionDate": "2024-01-01T10:00:00Z",
            "workflows": [{"workflowId": f"wf-{i}", "status": "Running"} for i in range(25)],
        }

        with patch("terra_mcp.server.fapi.get_submission", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            get_submission_status_fn = terra_server.get_submission_status

            ctx = AsyncMock()
            result = await get_submission_status_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="abc-123",
                ctx=ctx,
            )

            # Should return first 10 workflows only
            assert result["workflow_count"] == 25
            assert len(result["workflows"]) == 10
            assert result["note"] is not None
            assert "first 10 of 25" in result["note"]

    @pytest.mark.asyncio
    async def test_get_submission_status_not_found(self):
        """Test handling of non-existent submission"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_submission", return_value=mock_response):
            # Access the underlying function from the FunctionTool wrapper
            get_submission_status_fn = terra_server.get_submission_status

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_submission_status_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="nonexistent",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg
            assert "nonexistent" in error_msg
            assert "test-ns/test-ws" in error_msg

    @pytest.mark.asyncio
    async def test_get_submission_status_custom_workflow_limit(self):
        """Test that max_workflows parameter controls workflow list size"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "submissionId": "abc-123",
            "status": "Running",
            "submissionDate": "2024-01-01T10:00:00Z",
            "workflows": [{"workflowId": f"wf-{i}", "status": "Running"} for i in range(25)],
        }

        with patch("terra_mcp.server.fapi.get_submission", return_value=mock_response):
            get_submission_status_fn = terra_server.get_submission_status

            ctx = AsyncMock()

            # Test with max_workflows=5
            result = await get_submission_status_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="abc-123",
                ctx=ctx,
                max_workflows=5,
            )

            assert result["workflow_count"] == 25
            assert len(result["workflows"]) == 5
            assert "first 5 of 25" in result["note"]

            # Test with max_workflows=0 (return all)
            result_all = await get_submission_status_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="abc-123",
                ctx=ctx,
                max_workflows=0,
            )

            assert result_all["workflow_count"] == 25
            assert len(result_all["workflows"]) == 25
            assert result_all["note"] is None

    @pytest.mark.asyncio
    async def test_get_submission_status_with_inputs(self):
        """Test that include_inputs=True preserves inputResolutions"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "submissionId": "abc-123",
            "status": "Succeeded",
            "submissionDate": "2024-01-01T10:00:00Z",
            "workflows": [
                {
                    "workflowId": "wf-1",
                    "status": "Succeeded",
                    "inputResolutions": [
                        {"inputName": "test.input1", "value": "gs://bucket/file1.txt"}
                    ],
                },
                {
                    "workflowId": "wf-2",
                    "status": "Failed",
                    "inputResolutions": [
                        {"inputName": "test.input2", "value": "gs://bucket/file2.txt"}
                    ],
                },
            ],
        }

        with patch("terra_mcp.server.fapi.get_submission", return_value=mock_response):
            get_submission_status_fn = terra_server.get_submission_status

            ctx = AsyncMock()
            result = await get_submission_status_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="abc-123",
                ctx=ctx,
                include_inputs=True,
            )

            assert result["submission_id"] == "abc-123"
            assert result["workflow_count"] == 2
            assert len(result["workflows"]) == 2

            # Verify inputResolutions is INCLUDED when include_inputs=True
            for workflow in result["workflows"]:
                assert "inputResolutions" in workflow
                assert len(workflow["inputResolutions"]) == 1
                assert "inputName" in workflow["inputResolutions"][0]
                assert "value" in workflow["inputResolutions"][0]


class TestGetJobMetadata:
    """Test get_job_metadata tool with summary/query/full_download modes"""

    @pytest.mark.asyncio
    async def test_summary_mode_default(self):
        """Test summary mode (default) returns structured summary"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-456",
            "workflowName": "test_workflow",
            "status": "Succeeded",
            "start": "2024-01-01T10:00:00Z",
            "end": "2024-01-01T11:00:00Z",
            "calls": {
                "task1": [{"executionStatus": "Succeeded"}],
                "task2": [{"executionStatus": "Succeeded"}],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            result = await get_job_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
                # mode="summary" is default
            )

            # Verify structured summary format
            assert result["workflow_id"] == "wf-456"
            assert result["workflow_name"] == "test_workflow"
            assert result["status"] == "Succeeded"
            assert result["tasks"]["total"] == 2
            assert result["tasks"]["by_status"]["Succeeded"] == 2
            assert result["execution_summary"]["start"] == "2024-01-01T10:00:00Z"
            assert result["execution_summary"]["end"] == "2024-01-01T11:00:00Z"
            # Should not have failed_tasks since all succeeded
            assert "failed_tasks" not in result

    @pytest.mark.asyncio
    async def test_summary_mode_with_failures(self):
        """Test summary mode includes failed task details"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-456",
            "workflowName": "test_workflow",
            "status": "Failed",
            "start": "2024-01-01T10:00:00Z",
            "end": "2024-01-01T11:00:00Z",
            "calls": {
                "task1": [{"executionStatus": "Succeeded"}],
                "task2": [
                    {
                        "executionStatus": "Failed",
                        "shardIndex": -1,
                        "attempt": 1,
                        "stderr": "gs://bucket/logs/stderr.log",
                        "stdout": "gs://bucket/logs/stdout.log",
                        "failures": [{"message": "OutOfMemoryError: Java heap space"}],
                        "start": "2024-01-01T10:30:00Z",
                        "end": "2024-01-01T10:45:00Z",
                    }
                ],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            result = await get_job_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
                mode="summary",
            )

            # Verify failed tasks are included
            assert result["status"] == "Failed"
            assert result["tasks"]["total"] == 2
            assert result["tasks"]["by_status"]["Succeeded"] == 1
            assert result["tasks"]["by_status"]["Failed"] == 1
            assert "failed_tasks" in result
            assert len(result["failed_tasks"]) == 1

            failed_task = result["failed_tasks"][0]
            assert failed_task["name"] == "task2"
            assert failed_task["error"] == "OutOfMemoryError: Java heap space"
            assert failed_task["stderr_url"] == "gs://bucket/logs/stderr.log"
            assert failed_task["attempt"] == 1

    @pytest.mark.asyncio
    async def test_extract_mode_specific_output(self):
        """Test extract mode with task_name and output_name"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-456",
            "workflowName": "test_workflow",
            "status": "Succeeded",
            "calls": {
                "illumina_demux": [
                    {
                        "shardIndex": -1,
                        "outputs": {
                            "commonBarcodes": "gs://bucket/barcodes.txt",
                            "metrics": "gs://bucket/metrics.txt",
                        },
                    }
                ],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            result = await get_job_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
                mode="extract",
                task_name="illumina_demux",
                output_name="commonBarcodes",
            )

            assert result["mode"] == "extract"
            assert result["extracted_data"] == "gs://bucket/barcodes.txt"
            assert "commonBarcodes" in result["path_used"]
            assert result["size_chars"] > 0

    @pytest.mark.asyncio
    async def test_extract_mode_with_shard_index(self):
        """Test extract mode with shard_index parameter"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-456",
            "workflowName": "test_workflow",
            "status": "Succeeded",
            "calls": {
                "scatter_task": [
                    {"shardIndex": 0, "outputs": {"result": "result_0"}},
                    {"shardIndex": 1, "outputs": {"result": "result_1"}},
                    {"shardIndex": 2, "outputs": {"result": "result_2"}},
                ],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            result = await get_job_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
                mode="extract",
                task_name="scatter_task",
                shard_index=1,
                output_name="result",
            )

            assert result["mode"] == "extract"
            assert result["extracted_data"] == "result_1"

    @pytest.mark.asyncio
    async def test_extract_mode_field_path_wildcard(self):
        """Test extract mode with field_path using wildcards"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-456",
            "workflowName": "test_workflow",
            "status": "Succeeded",
            "calls": {
                "task1": [
                    {
                        "executionStatus": "Succeeded",
                        "runtimeAttributes": {"cpu": 2, "memory": "4GB"},
                    }
                ],
                "task2": [
                    {
                        "executionStatus": "Succeeded",
                        "runtimeAttributes": {"cpu": 4, "memory": "8GB"},
                    }
                ],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            result = await get_job_metadata_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
                mode="extract",
                field_path="calls.*[0].runtimeAttributes",
            )

            assert result["mode"] == "extract"
            assert "task1" in result["extracted_data"]
            assert "task2" in result["extracted_data"]
            assert result["extracted_data"]["task1"]["cpu"] == 2
            assert result["extracted_data"]["task2"]["cpu"] == 4

    @pytest.mark.asyncio
    async def test_extract_mode_missing_output(self):
        """Test extract mode fails gracefully when output not found"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-456",
            "calls": {
                "task1": [{"outputs": {"file1": "gs://bucket/file1.txt"}}],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            with pytest.raises(ToolError, match="Output 'missing_output' not found"):
                await get_job_metadata_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-456",
                    ctx=ctx,
                    mode="extract",
                    task_name="task1",
                    output_name="missing_output",
                )

    @pytest.mark.asyncio
    async def test_extract_mode_missing_parameters(self):
        """Test extract mode requires either output_name or field_path"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"id": "wf-456", "calls": {}}

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_job_metadata_fn = terra_server.get_job_metadata

            ctx = AsyncMock()
            with pytest.raises(ToolError, match='mode="extract" requires either output_name'):
                await get_job_metadata_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-456",
                    ctx=ctx,
                    mode="extract",
                    # Missing both output_name and field_path
                )


class TestGetWorkflowLogs:
    """Test get_workflow_logs tool"""

    @pytest.mark.asyncio
    async def test_get_workflow_logs_success(self):
        """Test successful workflow logs retrieval"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "workflowName": "test_workflow",
            "status": "Failed",
            "calls": {
                "task1": [
                    {
                        "stderr": "gs://bucket/logs/task1-stderr.log",
                        "stdout": "gs://bucket/logs/task1-stdout.log",
                        "executionStatus": "Failed",
                        "attempt": 1,
                        "shardIndex": -1,
                    }
                ],
                "task2": [
                    {
                        "stderr": "gs://bucket/logs/task2-stderr.log",
                        "stdout": "gs://bucket/logs/task2-stdout.log",
                        "executionStatus": "Succeeded",
                        "attempt": 1,
                        "shardIndex": 0,
                    }
                ],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_response):
            get_workflow_logs_fn = terra_server.get_workflow_logs

            ctx = AsyncMock()
            result = await get_workflow_logs_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
            )

            assert result["workflow_id"] == "wf-456"
            assert result["workflow_name"] == "test_workflow"
            assert result["status"] == "Failed"
            assert result["task_count"] == 2
            assert "task1" in result["logs"]
            assert "task2" in result["logs"]
            assert result["logs"]["task1"]["stderr_url"] == "gs://bucket/logs/task1-stderr.log"
            assert result["logs"]["task1"]["status"] == "Failed"
            assert result["logs"]["task2"]["status"] == "Succeeded"
            assert result["fetch_content"] is False

    @pytest.mark.asyncio
    async def test_get_workflow_logs_with_content_fetching(self):
        """Test workflow logs with actual content fetching from GCS"""
        from unittest.mock import Mock

        mock_metadata_response = MagicMock()
        mock_metadata_response.status_code = 200
        mock_metadata_response.json.return_value = {
            "workflowName": "test_workflow",
            "status": "Failed",
            "calls": {
                "task1": [
                    {
                        "stderr": "gs://bucket/logs/task1-stderr.log",
                        "stdout": "gs://bucket/logs/task1-stdout.log",
                        "executionStatus": "Failed",
                        "attempt": 1,
                        "shardIndex": -1,
                    }
                ],
            },
        }

        # Mock GCS client
        mock_blob = Mock()
        mock_blob.download_as_text.return_value = "Error: Task failed\nStacktrace here..."
        mock_bucket = Mock()
        mock_bucket.blob.return_value = mock_blob
        mock_storage_client = Mock()
        mock_storage_client.bucket.return_value = mock_bucket

        with patch(
            "terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_metadata_response
        ):
            with patch("terra_mcp.gcs.storage.Client", return_value=mock_storage_client):
                get_workflow_logs_fn = terra_server.get_workflow_logs

                ctx = AsyncMock()
                result = await get_workflow_logs_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-456",
                    ctx=ctx,
                    fetch_content=True,
                    truncate=False,
                )

                # Verify content was fetched
                assert result["fetch_content"] is True
                assert "stderr" in result["logs"]["task1"]
                assert "stdout" in result["logs"]["task1"]
                assert result["logs"]["task1"]["stderr"] == "Error: Task failed\nStacktrace here..."
                assert "stderr_truncated" not in result["logs"]["task1"]  # No truncation

    @pytest.mark.asyncio
    async def test_get_workflow_logs_with_truncation(self):
        """Test workflow logs with truncation applied"""
        from unittest.mock import Mock

        mock_metadata_response = MagicMock()
        mock_metadata_response.status_code = 200
        mock_metadata_response.json.return_value = {
            "workflowName": "test_workflow",
            "status": "Failed",
            "calls": {
                "task1": [
                    {
                        "stderr": "gs://bucket/logs/task1-stderr.log",
                        "stdout": "",
                        "executionStatus": "Failed",
                        "attempt": 1,
                        "shardIndex": -1,
                    }
                ],
            },
        }

        # Create a large log file that will be truncated
        large_log = "A" * 30000  # 30K characters

        mock_blob = Mock()
        mock_blob.download_as_text.return_value = large_log
        mock_bucket = Mock()
        mock_bucket.blob.return_value = mock_blob
        mock_storage_client = Mock()
        mock_storage_client.bucket.return_value = mock_bucket

        with patch(
            "terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_metadata_response
        ):
            with patch("terra_mcp.gcs.storage.Client", return_value=mock_storage_client):
                get_workflow_logs_fn = terra_server.get_workflow_logs

                ctx = AsyncMock()
                result = await get_workflow_logs_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-456",
                    ctx=ctx,
                    fetch_content=True,
                    truncate=True,
                    max_chars=10000,
                )

                # Verify truncation occurred
                assert result["logs"]["task1"]["stderr_truncated"] is True
                stderr_content = result["logs"]["task1"]["stderr"]
                assert len(stderr_content) < len(large_log)
                assert "Truncated" in stderr_content
                assert "Total log size: 30,000" in stderr_content

    @pytest.mark.asyncio
    async def test_get_workflow_logs_uses_exclude_key_not_include_key(self):
        """Test that get_workflow_logs uses exclude_key to avoid empty calls dict

        Regression test for bug where using include_key returned empty calls dict.
        FISS API's include_key parameter doesn't work as expected - it filters out
        nested data within the included keys, so we use exclude_key instead.
        """
        mock_metadata_response = MagicMock()
        mock_metadata_response.status_code = 200
        mock_metadata_response.json.return_value = {
            "workflowName": "test_workflow",
            "status": "Failed",
            "calls": {
                "task1": [
                    {
                        "stderr": "gs://bucket/stderr.log",
                        "stdout": "gs://bucket/stdout.log",
                        "executionStatus": "Failed",
                        "attempt": 1,
                        "shardIndex": 0,
                    }
                ],
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata") as mock_get_metadata:
            mock_get_metadata.return_value = mock_metadata_response

            get_workflow_logs_fn = terra_server.get_workflow_logs

            ctx = AsyncMock()
            result = await get_workflow_logs_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-456",
                ctx=ctx,
                fetch_content=False,
            )

            # Verify that exclude_key was used (not include_key)
            mock_get_metadata.assert_called_once()
            call_kwargs = mock_get_metadata.call_args[1]
            assert "exclude_key" in call_kwargs
            assert "include_key" not in call_kwargs

            # Verify that logs were properly extracted (would be empty if include_key was used)
            assert result["task_count"] == 1
            assert "task1" in result["logs"]
            assert result["logs"]["task1"]["stderr_url"] == "gs://bucket/stderr.log"


class TestListSubmissions:
    """Test list_submissions tool"""

    @pytest.mark.asyncio
    async def test_list_submissions_success(self):
        """Test successful submission listing with sorting by date"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [
            {
                "submissionId": "sub-123",
                "status": "Succeeded",
                "submissionDate": "2024-01-01T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [{"workflowId": "wf-1", "status": "Succeeded"}],
            },
            {
                "submissionId": "sub-456",
                "status": "Running",
                "submissionDate": "2024-01-02T14:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "AnotherWorkflow",
                "workflows": [
                    {"workflowId": "wf-2", "status": "Running"},
                    {"workflowId": "wf-3", "status": "Succeeded"},
                ],
            },
        ]

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
            )

            assert len(result) == 2
            # Should be sorted by date descending (most recent first)
            assert result[0]["submissionId"] == "sub-456"  # 2024-01-02 (more recent)
            assert result[0]["status"] == "Running"
            assert result[1]["submissionId"] == "sub-123"  # 2024-01-01 (older)
            assert result[1]["status"] == "Succeeded"
            assert len(result[0]["workflows"]) == 2

    @pytest.mark.asyncio
    async def test_list_submissions_workspace_not_found(self):
        """Test handling of non-existent workspace"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await list_submissions_fn(
                    workspace_namespace="nonexistent",
                    workspace_name="workspace",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg
            assert "nonexistent/workspace" in error_msg

    @pytest.mark.asyncio
    async def test_list_submissions_access_denied(self):
        """Test handling of permission errors"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 403

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await list_submissions_fn(
                    workspace_namespace="restricted",
                    workspace_name="workspace",
                    ctx=ctx,
                )

            assert "Access denied" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_list_submissions_empty_workspace(self):
        """Test workspace with no submissions"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = []

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="empty-ws",
                ctx=ctx,
            )

            assert result == []
            assert len(result) == 0

    @pytest.mark.asyncio
    async def test_list_submissions_pagination_default(self):
        """Test pagination with default limit (20 submissions)"""
        # Create 25 mock submissions to test default pagination
        mock_submissions = []
        for i in range(25):
            mock_submissions.append(
                {
                    "submissionId": f"sub-{i:03d}",
                    "status": "Succeeded",
                    "submissionDate": f"2024-01-{i + 1:02d}T10:00:00Z",
                    "submitter": "user@example.com",
                    "methodConfigurationName": "MyWorkflow",
                    "workflows": [{"workflowId": f"wf-{i}", "status": "Succeeded"}],
                }
            )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
            )

            # Should return only 20 submissions (default limit)
            assert len(result) == 20
            # Should be sorted by date descending (most recent first)
            # Most recent is sub-024 (2024-01-25)
            assert result[0]["submissionId"] == "sub-024"
            assert result[19]["submissionId"] == "sub-005"

    @pytest.mark.asyncio
    async def test_list_submissions_pagination_custom_limit(self):
        """Test pagination with custom limit"""
        # Create 15 mock submissions
        mock_submissions = []
        for i in range(15):
            mock_submissions.append(
                {
                    "submissionId": f"sub-{i:03d}",
                    "status": "Succeeded",
                    "submissionDate": f"2024-01-{i + 1:02d}T10:00:00Z",
                    "submitter": "user@example.com",
                    "methodConfigurationName": "MyWorkflow",
                    "workflows": [],
                }
            )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
                limit=5,
            )

            # Should return only 5 submissions
            assert len(result) == 5
            # Should be most recent 5
            assert result[0]["submissionId"] == "sub-014"
            assert result[4]["submissionId"] == "sub-010"

    @pytest.mark.asyncio
    async def test_list_submissions_filter_by_status(self):
        """Test filtering by submission status"""
        mock_submissions = [
            {
                "submissionId": "sub-001",
                "status": "Succeeded",
                "submissionDate": "2024-01-01T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
            {
                "submissionId": "sub-002",
                "status": "Failed",
                "submissionDate": "2024-01-02T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
            {
                "submissionId": "sub-003",
                "status": "Running",
                "submissionDate": "2024-01-03T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
            {
                "submissionId": "sub-004",
                "status": "Failed",
                "submissionDate": "2024-01-04T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
        ]

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
                status="Failed",
            )

            # Should return only Failed submissions
            assert len(result) == 2
            assert all(s["status"] == "Failed" for s in result)
            # Should be sorted by date descending
            assert result[0]["submissionId"] == "sub-004"
            assert result[1]["submissionId"] == "sub-002"

    @pytest.mark.asyncio
    async def test_list_submissions_filter_by_submitter(self):
        """Test filtering by submitter email"""
        mock_submissions = [
            {
                "submissionId": "sub-001",
                "status": "Succeeded",
                "submissionDate": "2024-01-01T10:00:00Z",
                "submitter": "alice@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
            {
                "submissionId": "sub-002",
                "status": "Succeeded",
                "submissionDate": "2024-01-02T10:00:00Z",
                "submitter": "bob@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
            {
                "submissionId": "sub-003",
                "status": "Running",
                "submissionDate": "2024-01-03T10:00:00Z",
                "submitter": "alice@example.com",
                "methodConfigurationName": "MyWorkflow",
                "workflows": [],
            },
        ]

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
                submitter="alice@example.com",
            )

            # Should return only alice's submissions
            assert len(result) == 2
            assert all(s["submitter"] == "alice@example.com" for s in result)
            # Should be sorted by date descending
            assert result[0]["submissionId"] == "sub-003"
            assert result[1]["submissionId"] == "sub-001"

    @pytest.mark.asyncio
    async def test_list_submissions_filter_by_workflow_name(self):
        """Test filtering by workflow/method configuration name"""
        mock_submissions = [
            {
                "submissionId": "sub-001",
                "status": "Succeeded",
                "submissionDate": "2024-01-01T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "AlignmentWorkflow",
                "workflows": [],
            },
            {
                "submissionId": "sub-002",
                "status": "Succeeded",
                "submissionDate": "2024-01-02T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "VariantCalling",
                "workflows": [],
            },
            {
                "submissionId": "sub-003",
                "status": "Running",
                "submissionDate": "2024-01-03T10:00:00Z",
                "submitter": "user@example.com",
                "methodConfigurationName": "AlignmentWorkflow",
                "workflows": [],
            },
        ]

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
                workflow_name="AlignmentWorkflow",
            )

            # Should return only AlignmentWorkflow submissions
            assert len(result) == 2
            assert all(s["methodConfigurationName"] == "AlignmentWorkflow" for s in result)
            # Should be sorted by date descending
            assert result[0]["submissionId"] == "sub-003"
            assert result[1]["submissionId"] == "sub-001"

    @pytest.mark.asyncio
    async def test_list_submissions_combined_filters(self):
        """Test combining multiple filters"""
        mock_submissions = []
        for i in range(10):
            mock_submissions.append(
                {
                    "submissionId": f"sub-{i:03d}",
                    "status": "Failed" if i % 3 == 0 else "Succeeded",
                    "submissionDate": f"2024-01-{i + 1:02d}T10:00:00Z",
                    "submitter": "alice@example.com" if i % 2 == 0 else "bob@example.com",
                    "methodConfigurationName": "WorkflowA" if i < 5 else "WorkflowB",
                    "workflows": [],
                }
            )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
                status="Failed",
                submitter="alice@example.com",
                limit=5,
            )

            # Should return Failed submissions from alice only
            # Matching indices: 0 (Failed, alice), 6 (Failed, alice)
            assert len(result) == 2
            assert all(s["status"] == "Failed" for s in result)
            assert all(s["submitter"] == "alice@example.com" for s in result)
            # Should be sorted by date descending
            assert result[0]["submissionId"] == "sub-006"
            assert result[1]["submissionId"] == "sub-000"

    @pytest.mark.asyncio
    async def test_list_submissions_limit_none_returns_all(self):
        """Test that limit=None returns all filtered submissions"""
        mock_submissions = []
        for i in range(25):
            mock_submissions.append(
                {
                    "submissionId": f"sub-{i:03d}",
                    "status": "Succeeded",
                    "submissionDate": f"2024-01-{i + 1:02d}T10:00:00Z",
                    "submitter": "user@example.com",
                    "methodConfigurationName": "MyWorkflow",
                    "workflows": [],
                }
            )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = mock_submissions

        with patch("terra_mcp.server.fapi.list_submissions", return_value=mock_response):
            list_submissions_fn = terra_server.list_submissions

            ctx = AsyncMock()
            result = await list_submissions_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                ctx=ctx,
                limit=None,
            )

            # Should return all 25 submissions
            assert len(result) == 25
            # Should still be sorted by date descending
            assert result[0]["submissionId"] == "sub-024"
            assert result[24]["submissionId"] == "sub-000"


class TestGetWorkflowOutputs:
    """Test get_workflow_outputs tool"""

    @pytest.mark.asyncio
    async def test_get_workflow_outputs_success(self):
        """Test successful workflow outputs retrieval"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "id": "wf-123",
            "outputs": {
                "MyWorkflow.output_file": "gs://bucket/outputs/result.bam",
                "MyWorkflow.output_index": "gs://bucket/outputs/result.bam.bai",
                "MyWorkflow.metrics": {"quality_score": 95.5, "read_count": 1000000},
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_outputs", return_value=mock_response):
            get_workflow_outputs_fn = terra_server.get_workflow_outputs

            ctx = AsyncMock()
            result = await get_workflow_outputs_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-123",
                ctx=ctx,
            )

            assert result["id"] == "wf-123"
            assert "outputs" in result
            assert "MyWorkflow.output_file" in result["outputs"]
            assert result["outputs"]["MyWorkflow.output_file"] == "gs://bucket/outputs/result.bam"

    @pytest.mark.asyncio
    async def test_get_workflow_outputs_not_found(self):
        """Test handling of non-existent workflow"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_workflow_outputs", return_value=mock_response):
            get_workflow_outputs_fn = terra_server.get_workflow_outputs

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workflow_outputs_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="nonexistent",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg
            assert "nonexistent" in error_msg

    @pytest.mark.asyncio
    async def test_get_workflow_outputs_access_denied(self):
        """Test handling of permission errors"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 403

        with patch("terra_mcp.server.fapi.get_workflow_outputs", return_value=mock_response):
            get_workflow_outputs_fn = terra_server.get_workflow_outputs

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workflow_outputs_fn(
                    workspace_namespace="restricted",
                    workspace_name="workspace",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    ctx=ctx,
                )

            assert "Access denied" in str(exc_info.value)


class TestGetWorkflowCost:
    """Test get_workflow_cost tool"""

    @pytest.mark.asyncio
    async def test_get_workflow_cost_success(self):
        """Test successful workflow cost retrieval"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "cost": 2.45,
            "currency": "USD",
            "costBreakdown": {
                "compute": 2.00,
                "storage": 0.35,
                "network": 0.10,
            },
            "status": "complete",
        }

        with patch("terra_mcp.server.fapi.get_workflow_cost", return_value=mock_response):
            get_workflow_cost_fn = terra_server.get_workflow_cost

            ctx = AsyncMock()
            result = await get_workflow_cost_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-123",
                ctx=ctx,
            )

            assert result["cost"] == 2.45
            assert result["currency"] == "USD"
            assert "costBreakdown" in result
            assert result["costBreakdown"]["compute"] == 2.00

    @pytest.mark.asyncio
    async def test_get_workflow_cost_pending(self):
        """Test workflow cost when calculation is still pending"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "cost": None,
            "currency": "USD",
            "status": "pending",
            "message": "Cost calculation in progress",
        }

        with patch("terra_mcp.server.fapi.get_workflow_cost", return_value=mock_response):
            get_workflow_cost_fn = terra_server.get_workflow_cost

            ctx = AsyncMock()
            result = await get_workflow_cost_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                workflow_id="wf-123",
                ctx=ctx,
            )

            assert result["status"] == "pending"
            assert result["cost"] is None

    @pytest.mark.asyncio
    async def test_get_workflow_cost_not_found(self):
        """Test handling of non-existent workflow"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_workflow_cost", return_value=mock_response):
            get_workflow_cost_fn = terra_server.get_workflow_cost

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workflow_cost_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="nonexistent",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg
            assert "nonexistent" in error_msg

    @pytest.mark.asyncio
    async def test_get_workflow_cost_access_denied(self):
        """Test handling of permission errors"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 403

        with patch("terra_mcp.server.fapi.get_workflow_cost", return_value=mock_response):
            get_workflow_cost_fn = terra_server.get_workflow_cost

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_workflow_cost_fn(
                    workspace_namespace="restricted",
                    workspace_name="workspace",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    ctx=ctx,
                )

            assert "Access denied" in str(exc_info.value)


class TestTruncationHelper:
    """Test truncation helper function"""

    def test_truncate_short_content(self):
        """Test that short content is not truncated"""
        from terra_mcp.server import _truncate_log_content

        content = "Short log content"
        result, was_truncated = _truncate_log_content(content, max_chars=1000)

        assert result == content
        assert was_truncated is False

    def test_truncate_long_content(self):
        """Test that long content is truncated correctly"""
        from terra_mcp.server import _truncate_log_content

        # Create content with identifiable head and tail
        head = "START" * 1000  # 5000 chars
        middle = "MIDDLE" * 5000  # 30000 chars
        tail = "END" * 1000  # 3000 chars
        content = head + middle + tail

        result, was_truncated = _truncate_log_content(content, max_chars=10000)

        assert was_truncated is True
        assert "START" in result  # Head preserved
        assert "END" in result  # Tail preserved
        assert "Truncated" in result  # Truncation message present
        assert len(result) <= 10100  # Approximately max_chars (with message)

    def test_truncate_custom_max_chars(self):
        """Test truncation with custom max_chars"""
        from terra_mcp.server import _truncate_log_content

        content = "X" * 100000
        result, was_truncated = _truncate_log_content(content, max_chars=5000)

        assert was_truncated is True
        assert len(result) <= 5100  # Approximately 5000 + message


class TestGCSLogFetching:
    """Test GCS log fetching helper"""

    @pytest.mark.asyncio
    async def test_fetch_gcs_log_invalid_url(self):
        """Test handling of invalid GCS URLs"""
        from terra_mcp.server import _fetch_gcs_log

        ctx = AsyncMock()

        # Test non-GCS URL
        content, error = await _fetch_gcs_log("http://example.com/log.txt", ctx)
        assert content is None
        assert "not a gs:// URL" in error

        # Test malformed GCS URL
        content, error = await _fetch_gcs_log("gs://bucket-only", ctx)
        assert content is None
        assert "malformed GCS URL" in error

    @pytest.mark.asyncio
    async def test_fetch_gcs_log_success(self):
        """Test successful GCS log fetch"""
        from unittest.mock import Mock

        from terra_mcp.server import _fetch_gcs_log

        mock_blob = Mock()
        mock_blob.download_as_text.return_value = "Log content here"
        mock_bucket = Mock()
        mock_bucket.blob.return_value = mock_blob
        mock_client = Mock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            content, error = await _fetch_gcs_log("gs://my-bucket/path/to/log.txt", ctx)

            assert content == "Log content here"
            assert error is None
            mock_client.bucket.assert_called_once_with("my-bucket")
            mock_bucket.blob.assert_called_once_with("path/to/log.txt")

    @pytest.mark.asyncio
    async def test_fetch_gcs_log_exception(self):
        """Test handling of GCS fetch exceptions"""
        from unittest.mock import Mock

        from terra_mcp.server import _fetch_gcs_log

        mock_client = Mock()
        mock_client.bucket.side_effect = Exception("GCS error")

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            content, error = await _fetch_gcs_log("gs://my-bucket/path/to/log.txt", ctx)

            assert content is None
            assert "GCS error" in error  # the reason reaches the caller, not just the log
            # Verify error was logged
            ctx.error.assert_called()


# ===== GCS Read-Only Tools Tests =====


class TestParseGcsUri:
    """Test _parse_gcs_uri helper"""

    def test_valid_uri_with_path(self):
        from terra_mcp.server import _parse_gcs_uri

        assert _parse_gcs_uri("gs://my-bucket/path/to/file.txt") == (
            "my-bucket",
            "path/to/file.txt",
        )

    def test_valid_uri_with_single_segment(self):
        from terra_mcp.server import _parse_gcs_uri

        assert _parse_gcs_uri("gs://my-bucket/file.txt") == ("my-bucket", "file.txt")

    def test_valid_uri_bucket_only(self):
        from terra_mcp.server import _parse_gcs_uri

        assert _parse_gcs_uri("gs://my-bucket") == ("my-bucket", "")

    def test_valid_uri_bucket_trailing_slash(self):
        from terra_mcp.server import _parse_gcs_uri

        assert _parse_gcs_uri("gs://my-bucket/") == ("my-bucket", "")

    def test_missing_scheme(self):
        from fastmcp.exceptions import ToolError

        from terra_mcp.server import _parse_gcs_uri

        with pytest.raises(ToolError, match="must start with 'gs://'"):
            _parse_gcs_uri("http://bucket/file")

    def test_empty_string(self):
        from fastmcp.exceptions import ToolError

        from terra_mcp.server import _parse_gcs_uri

        with pytest.raises(ToolError):
            _parse_gcs_uri("")

    def test_non_string_input(self):
        from fastmcp.exceptions import ToolError

        from terra_mcp.server import _parse_gcs_uri

        with pytest.raises(ToolError):
            _parse_gcs_uri(None)  # type: ignore[arg-type]

    def test_missing_bucket(self):
        from fastmcp.exceptions import ToolError

        from terra_mcp.server import _parse_gcs_uri

        with pytest.raises(ToolError, match="missing bucket"):
            _parse_gcs_uri("gs://")

    def test_leading_slash_after_scheme(self):
        from fastmcp.exceptions import ToolError

        from terra_mcp.server import _parse_gcs_uri

        with pytest.raises(ToolError, match="missing bucket"):
            _parse_gcs_uri("gs:///path/file")


def _make_mock_blob(
    name="file.txt",
    size=100,
    content_type="text/plain",
    updated_iso="2026-01-01T00:00:00Z",
    md5="abc==",
    crc32c="def==",
    storage_class="STANDARD",
    metadata=None,
    generation=1,
    metageneration=1,
):
    """Build a MagicMock blob with typical fields used by GCS tools."""
    from datetime import datetime
    from unittest.mock import Mock

    blob = Mock()
    blob.name = name
    blob.size = size
    blob.content_type = content_type
    ts = datetime.fromisoformat(updated_iso.replace("Z", "+00:00"))
    blob.updated = ts
    blob.time_created = ts
    blob.md5_hash = md5
    blob.crc32c = crc32c
    blob.generation = generation
    blob.metageneration = metageneration
    blob.storage_class = storage_class
    blob.metadata = metadata
    return blob


class TestListGcsObjects:
    """Test list_gcs_objects tool"""

    @pytest.mark.asyncio
    async def test_list_success_multiple_objects(self):
        blob1 = _make_mock_blob(name="a.txt", size=100)
        blob2 = _make_mock_blob(name="b.txt", size=200, md5="xyz==")

        mock_iter = MagicMock()
        mock_iter.__iter__ = lambda self: iter([blob1, blob2])
        mock_iter.prefixes = set()

        mock_client = MagicMock()
        mock_client.list_blobs.return_value = mock_iter

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.list_gcs_objects(
                "gs://my-bucket/prefix/", ctx, max_results=10
            )

        assert result["uri"] == "gs://my-bucket/prefix/"
        assert result["bucket"] == "my-bucket"
        assert result["prefix"] == "prefix/"
        assert len(result["objects"]) == 2
        assert result["objects"][0]["name"] == "a.txt"
        assert result["objects"][0]["size"] == 100
        assert result["objects"][1]["md5_hash"] == "xyz=="
        assert result["truncated"] is False

    @pytest.mark.asyncio
    async def test_list_truncation_detection_boundary1(self):
        # Return max_results items - should mark truncated=False
        blobs = [_make_mock_blob(name=f"f{i}.txt") for i in range(5)]
        mock_iter = MagicMock()
        mock_iter.__iter__ = lambda self: iter(blobs)
        mock_iter.prefixes = set()

        mock_client = MagicMock()
        mock_client.list_blobs.return_value = mock_iter

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.list_gcs_objects("gs://my-bucket", ctx, max_results=5)

        assert len(result["objects"]) == 5
        assert result["truncated"] is False

    @pytest.mark.asyncio
    async def test_list_truncation_detection_boundary2(self):
        # Iterator yields max_results+1 items - tool returns max_results and marks truncated=True
        blobs = [_make_mock_blob(name=f"f{i}.txt") for i in range(6)]
        mock_iter = MagicMock()
        mock_iter.__iter__ = lambda self: iter(blobs)
        mock_iter.prefixes = set()

        mock_client = MagicMock()
        mock_client.list_blobs.return_value = mock_iter

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.list_gcs_objects("gs://my-bucket", ctx, max_results=5)

        assert len(result["objects"]) == 5
        assert result["truncated"] is True

    @pytest.mark.asyncio
    async def test_list_non_recursive_returns_prefixes(self):
        blob = _make_mock_blob(name="root.txt")
        mock_iter = MagicMock()
        mock_iter.__iter__ = lambda self: iter([blob])
        mock_iter.prefixes = {"subdir1/", "subdir2/"}

        mock_client = MagicMock()
        mock_client.list_blobs.return_value = mock_iter

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.list_gcs_objects("gs://my-bucket", ctx, recursive=False)

        # list_blobs was called with delimiter="/"
        kwargs = mock_client.list_blobs.call_args.kwargs
        assert kwargs["delimiter"] == "/"
        assert sorted(result["prefixes"]) == ["subdir1/", "subdir2/"]

    @pytest.mark.asyncio
    async def test_list_recursive_no_delimiter(self):
        mock_iter = MagicMock()
        mock_iter.__iter__ = lambda self: iter([])
        mock_iter.prefixes = set()

        mock_client = MagicMock()
        mock_client.list_blobs.return_value = mock_iter

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            await terra_server.list_gcs_objects("gs://my-bucket", ctx, recursive=True)

        kwargs = mock_client.list_blobs.call_args.kwargs
        assert kwargs["delimiter"] is None

    @pytest.mark.asyncio
    async def test_list_malformed_uri_raises(self):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        with pytest.raises(ToolError, match="must start with 'gs://'"):
            await terra_server.list_gcs_objects("http://bucket", ctx)

    @pytest.mark.asyncio
    async def test_list_not_found_maps_to_tool_error(self):
        from fastmcp.exceptions import ToolError
        from google.cloud.exceptions import NotFound

        mock_client = MagicMock()
        mock_client.list_blobs.side_effect = NotFound("no such bucket")

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="not found"):
                await terra_server.list_gcs_objects("gs://no-such-bucket", ctx)

    @pytest.mark.asyncio
    async def test_list_forbidden_maps_to_tool_error(self):
        from fastmcp.exceptions import ToolError
        from google.cloud.exceptions import Forbidden

        mock_client = MagicMock()
        mock_client.list_blobs.side_effect = Forbidden("access denied")

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="Access denied"):
                await terra_server.list_gcs_objects("gs://private-bucket", ctx)


class TestGetGcsObjectMetadata:
    """Test get_gcs_object_metadata tool"""

    @pytest.mark.asyncio
    async def test_metadata_success(self):
        blob = _make_mock_blob(
            name="path/file.bam",
            size=12345,
            content_type="application/octet-stream",
            metadata={"custom_key": "custom_val"},
        )
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.get_gcs_object_metadata("gs://my-bucket/path/file.bam", ctx)

        assert result["uri"] == "gs://my-bucket/path/file.bam"
        assert result["bucket"] == "my-bucket"
        assert result["name"] == "path/file.bam"
        assert result["size"] == 12345
        assert result["content_type"] == "application/octet-stream"
        assert result["custom_metadata"] == {"custom_key": "custom_val"}
        assert result["storage_class"] == "STANDARD"
        assert result["time_created"] is not None

    @pytest.mark.asyncio
    async def test_metadata_not_found(self):
        from fastmcp.exceptions import ToolError

        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = None
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="not found"):
                await terra_server.get_gcs_object_metadata("gs://my-bucket/missing.txt", ctx)

    @pytest.mark.asyncio
    async def test_metadata_bucket_only_uri_rejected(self):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        with pytest.raises(ToolError, match="refers to a bucket"):
            await terra_server.get_gcs_object_metadata("gs://my-bucket", ctx)

    @pytest.mark.asyncio
    async def test_metadata_forbidden(self):
        from fastmcp.exceptions import ToolError
        from google.cloud.exceptions import Forbidden

        mock_bucket = MagicMock()
        mock_bucket.get_blob.side_effect = Forbidden("access denied")
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="Access denied"):
                await terra_server.get_gcs_object_metadata("gs://my-bucket/restricted.txt", ctx)

    @pytest.mark.asyncio
    async def test_metadata_empty_custom_metadata(self):
        blob = _make_mock_blob(metadata=None)
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.get_gcs_object_metadata("gs://my-bucket/file.txt", ctx)

        assert result["custom_metadata"] == {}


class TestReadGcsObject:
    """Test read_gcs_object tool"""

    @pytest.mark.asyncio
    async def test_read_text_under_cap(self):
        text = "hello, world\n"
        blob = _make_mock_blob(size=len(text.encode()), content_type="text/plain")
        blob.download_as_bytes.return_value = text.encode("utf-8")
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.read_gcs_object("gs://my-bucket/hello.txt", ctx)

        assert result["encoding"] == "utf-8"
        assert result["content"] == text
        assert result["bytes_read"] == len(text.encode())
        assert result["truncated"] is False

    @pytest.mark.asyncio
    async def test_read_truncation_when_file_larger_than_cap(self):
        # File is 1000 bytes, cap at 100
        data = b"x" * 100  # what we'd "read"
        blob = _make_mock_blob(size=1000)
        blob.download_as_bytes.return_value = data
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.read_gcs_object(
                "gs://my-bucket/big.txt", ctx, max_bytes=100
            )

        assert result["bytes_read"] == 100
        assert result["truncated"] is True
        # download_as_bytes called with proper range
        kwargs = blob.download_as_bytes.call_args.kwargs
        assert kwargs["start"] == 0
        assert kwargs["end"] == 99  # inclusive

    @pytest.mark.asyncio
    async def test_read_offset_partial(self):
        # Read from middle of file
        blob = _make_mock_blob(size=500)
        blob.download_as_bytes.return_value = b"middle-bytes"
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.read_gcs_object(
                "gs://my-bucket/file.txt", ctx, max_bytes=50, offset=200
            )

        kwargs = blob.download_as_bytes.call_args.kwargs
        assert kwargs["start"] == 200
        assert kwargs["end"] == 249
        assert result["offset"] == 200

    @pytest.mark.asyncio
    async def test_read_binary_returned_as_base64(self):
        import base64

        # Bytes that are NOT valid utf-8 (e.g. gzip magic)
        raw = b"\x1f\x8b\x08\x00\x80\x81\xff\xfe"
        blob = _make_mock_blob(size=len(raw), content_type="application/gzip")
        blob.download_as_bytes.return_value = raw
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.read_gcs_object("gs://my-bucket/data.gz", ctx)

        assert result["encoding"] == "base64"
        assert "content" not in result
        assert base64.b64decode(result["content_base64"]) == raw

    @pytest.mark.asyncio
    async def test_read_offset_past_eof(self):
        blob = _make_mock_blob(size=100)
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.read_gcs_object("gs://my-bucket/small.txt", ctx, offset=500)

        assert result["bytes_read"] == 0
        assert result["content"] == ""
        # Should not have called download_as_bytes
        blob.download_as_bytes.assert_not_called()

    @pytest.mark.asyncio
    async def test_read_not_found(self):
        from fastmcp.exceptions import ToolError

        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = None
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="not found"):
                await terra_server.read_gcs_object("gs://my-bucket/missing.txt", ctx)

    @pytest.mark.asyncio
    async def test_read_bucket_only_uri_rejected(self):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        with pytest.raises(ToolError, match="refers to a bucket"):
            await terra_server.read_gcs_object("gs://my-bucket", ctx)

    @pytest.mark.asyncio
    async def test_read_negative_max_bytes_rejected(self):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        with pytest.raises(ToolError, match="max_bytes must be positive"):
            await terra_server.read_gcs_object("gs://my-bucket/file.txt", ctx, max_bytes=0)

    @pytest.mark.asyncio
    async def test_read_negative_offset_rejected(self):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        with pytest.raises(ToolError, match="offset must be non-negative"):
            await terra_server.read_gcs_object("gs://my-bucket/file.txt", ctx, offset=-1)

    @pytest.mark.asyncio
    async def test_read_forbidden(self):
        from fastmcp.exceptions import ToolError
        from google.cloud.exceptions import Forbidden

        mock_bucket = MagicMock()
        mock_bucket.get_blob.side_effect = Forbidden("access denied")
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="Access denied"):
                await terra_server.read_gcs_object("gs://my-bucket/restricted.txt", ctx)


class TestDownloadGcsFile:
    """Test download_gcs_file tool"""

    @pytest.mark.asyncio
    async def test_download_success(self, tmp_path):
        # Set up a mock blob whose download_to_filename writes 100 bytes
        data = b"x" * 100
        blob = _make_mock_blob(size=len(data), md5="hash==")

        def fake_download(path, **kwargs):
            with open(path, "wb") as f:
                f.write(data)

        blob.download_to_filename.side_effect = fake_download
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()
        local = str(tmp_path / "out.bin")

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.download_gcs_file(
                "gs://my-bucket/path/file.bin", local, ctx
            )

        assert result["local_path"] == local
        assert result["bytes_downloaded"] == 100
        assert result["md5_hash"] == "hash=="
        assert result["source_uri"] == "gs://my-bucket/path/file.bin"

    @pytest.mark.asyncio
    async def test_download_refuses_existing_without_overwrite(self, tmp_path):
        from fastmcp.exceptions import ToolError

        existing = tmp_path / "existing.bin"
        existing.write_bytes(b"original")

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client"):
            with pytest.raises(ToolError, match="already exists"):
                await terra_server.download_gcs_file("gs://my-bucket/file.bin", str(existing), ctx)

        # Original content untouched
        assert existing.read_bytes() == b"original"

    @pytest.mark.asyncio
    async def test_download_replaces_with_overwrite_true(self, tmp_path):
        existing = tmp_path / "existing.bin"
        existing.write_bytes(b"original")

        new_data = b"new-content"
        blob = _make_mock_blob(size=len(new_data))

        def fake_download(path, **kwargs):
            with open(path, "wb") as f:
                f.write(new_data)

        blob.download_to_filename.side_effect = fake_download
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.download_gcs_file(
                "gs://my-bucket/file.bin",
                str(existing),
                ctx,
                overwrite=True,
            )

        assert result["bytes_downloaded"] == len(new_data)
        assert existing.read_bytes() == new_data

    @pytest.mark.asyncio
    async def test_download_auto_creates_parent_dir(self, tmp_path):
        nested = tmp_path / "a" / "b" / "c" / "out.bin"
        data = b"hello"
        blob = _make_mock_blob(size=len(data))

        def fake_download(path, **kwargs):
            with open(path, "wb") as f:
                f.write(data)

        blob.download_to_filename.side_effect = fake_download
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()

        assert not nested.parent.exists()

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            result = await terra_server.download_gcs_file(
                "gs://my-bucket/file.bin", str(nested), ctx
            )

        assert nested.parent.exists()
        assert result["bytes_downloaded"] == len(data)

    @pytest.mark.asyncio
    async def test_download_disk_check_refuses_big_file(self, tmp_path):
        from collections import namedtuple

        from fastmcp.exceptions import ToolError

        # Pretend file is huge, free space is tiny
        blob = _make_mock_blob(size=10**12)  # 1 TB
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        small_free = DiskUsage(total=10**10, used=10**9, free=10**9)  # 1 GB free

        ctx = AsyncMock()
        local = str(tmp_path / "huge.bin")

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with patch("shutil.disk_usage", return_value=small_free):
                with pytest.raises(ToolError, match="free disk space"):
                    await terra_server.download_gcs_file("gs://my-bucket/huge.bin", local, ctx)

        # Nothing got downloaded
        blob.download_to_filename.assert_not_called()

    @pytest.mark.asyncio
    async def test_download_skip_disk_check_allows_huge(self, tmp_path):
        # skip_disk_check=True bypasses the safety check even when free space is low
        from collections import namedtuple

        data = b"x" * 1000
        blob = _make_mock_blob(size=len(data))

        def fake_download(path, **kwargs):
            with open(path, "wb") as f:
                f.write(data)

        blob.download_to_filename.side_effect = fake_download
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        small_free = DiskUsage(total=2000, used=1500, free=500)

        ctx = AsyncMock()
        local = str(tmp_path / "out.bin")

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with patch("shutil.disk_usage", return_value=small_free):
                result = await terra_server.download_gcs_file(
                    "gs://my-bucket/file.bin",
                    local,
                    ctx,
                    skip_disk_check=True,
                )

        assert result["bytes_downloaded"] == len(data)

    @pytest.mark.asyncio
    async def test_download_size_mismatch_deletes_partial(self, tmp_path):
        from fastmcp.exceptions import ToolError

        # Claim 100 bytes but write only 50 -> mismatch
        blob = _make_mock_blob(size=100)

        def fake_download(path, **kwargs):
            with open(path, "wb") as f:
                f.write(b"x" * 50)

        blob.download_to_filename.side_effect = fake_download
        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = blob
        mock_bucket.blob.return_value = blob
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()
        local = tmp_path / "partial.bin"

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="does not match"):
                await terra_server.download_gcs_file("gs://my-bucket/file.bin", str(local), ctx)

        # Partial file removed
        assert not local.exists()

    @pytest.mark.asyncio
    async def test_download_relative_path_rejected(self, tmp_path):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        with pytest.raises(ToolError, match="must be absolute"):
            await terra_server.download_gcs_file(
                "gs://my-bucket/file.bin", "relative/path.bin", ctx
            )

    @pytest.mark.asyncio
    async def test_download_not_found(self, tmp_path):
        from fastmcp.exceptions import ToolError

        mock_bucket = MagicMock()
        mock_bucket.get_blob.return_value = None
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()
        local = str(tmp_path / "out.bin")

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="not found"):
                await terra_server.download_gcs_file("gs://my-bucket/missing.bin", local, ctx)

    @pytest.mark.asyncio
    async def test_download_bucket_only_uri_rejected(self, tmp_path):
        from fastmcp.exceptions import ToolError

        ctx = AsyncMock()
        local = str(tmp_path / "out.bin")
        with pytest.raises(ToolError, match="refers to a bucket"):
            await terra_server.download_gcs_file("gs://my-bucket", local, ctx)

    @pytest.mark.asyncio
    async def test_download_forbidden(self, tmp_path):
        from fastmcp.exceptions import ToolError
        from google.cloud.exceptions import Forbidden

        mock_bucket = MagicMock()
        mock_bucket.get_blob.side_effect = Forbidden("access denied")
        mock_client = MagicMock()
        mock_client.bucket.return_value = mock_bucket

        ctx = AsyncMock()
        local = str(tmp_path / "out.bin")

        with patch("terra_mcp.gcs.storage.Client", return_value=mock_client):
            with pytest.raises(ToolError, match="Access denied"):
                await terra_server.download_gcs_file("gs://my-bucket/restricted.bin", local, ctx)


# ===== Phase 3: Workflow Management Tools Tests =====


def _entity_page(results, unfiltered=None, filtered=None, pages=None):
    """Build an entityQuery response: results plus resultMetadata."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    count = len(results) if unfiltered is None else unfiltered
    mock_response.json.return_value = {
        "results": results,
        "resultMetadata": {
            "unfilteredCount": count,
            "filteredCount": count if filtered is None else filtered,
            "filteredPageCount": 1 if pages is None else pages,
        },
        "parameters": {},
    }
    return mock_response


def _sample(name, **attributes):
    return {"name": name, "entityType": "sample", "attributes": attributes}


class TestGetEntities:
    """Test get_entities tool (paginated; see issue #15)"""

    @pytest.mark.asyncio
    async def test_get_entities_success(self):
        """Test successful entity retrieval"""
        mock_response = _entity_page(
            [
                _sample("sample_1", sample_id="S001", participant="P001", tissue_type="blood"),
                _sample("sample_2", sample_id="S002", participant="P002", tissue_type="tumor"),
            ]
        )

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            ctx = AsyncMock()
            result = await terra_server.get_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_type="sample",
                ctx=ctx,
            )

        assert len(result["entities"]) == 2
        assert result["entity_type"] == "sample"
        assert result["count"] == 2
        assert result["entities"][0]["name"] == "sample_1"
        assert result["entities"][0]["attributes"]["sample_id"] == "S001"
        assert result["has_more"] is False
        assert result["columns"] is None

    @pytest.mark.asyncio
    async def test_uses_the_paginated_endpoint_with_defaults(self):
        """The unpaginated endpoint is what timed out, so it must not be used."""
        mock_response = _entity_page([_sample("s1")])

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response) as query:
            await terra_server.get_entities("ns", "ws", "sample", AsyncMock())

        kwargs = query.call_args.kwargs
        assert kwargs["page"] == 1
        assert kwargs["page_size"] == 100
        assert kwargs["fields"] is None
        assert kwargs["filter_terms"] is None

    @pytest.mark.asyncio
    async def test_columns_are_passed_as_a_field_list(self):
        """Issue #15: 2 of 164 columns were needed."""
        mock_response = _entity_page([_sample("s1", cram_path="gs://b/s1.cram")])

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response) as query:
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), columns=["cram_path", "cram_index"]
            )

        assert query.call_args.kwargs["fields"] == "cram_path,cram_index"
        assert result["columns"] == ["cram_path", "cram_index"]

    @pytest.mark.asyncio
    async def test_filter_terms_are_forwarded(self):
        mock_response = _entity_page([_sample("NA12878")], unfiltered=3473, filtered=1, pages=1)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response) as query:
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), filter_terms="NA12878"
            )

        assert query.call_args.kwargs["filter_terms"] == "NA12878"
        assert result["total_entities"] == 3473
        assert result["matching_entities"] == 1
        assert result["count"] == 1

    @pytest.mark.asyncio
    async def test_reports_pagination_state_for_a_large_table(self):
        """The 3,473-row table from the issue, at the default page size."""
        rows = [_sample(f"s{i}") for i in range(100)]
        mock_response = _entity_page(rows, unfiltered=3473, filtered=3473, pages=35)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            result = await terra_server.get_entities("ns", "ws", "sample", AsyncMock(), page=2)

        assert result["count"] == 100
        assert result["page"] == 2
        assert result["total_pages"] == 35
        assert result["has_more"] is True
        assert result["total_entities"] == 3473

    @pytest.mark.asyncio
    async def test_last_page_reports_no_more(self):
        mock_response = _entity_page([_sample("s1")], unfiltered=3473, filtered=3473, pages=35)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            result = await terra_server.get_entities("ns", "ws", "sample", AsyncMock(), page=35)

        assert result["has_more"] is False

    @pytest.mark.asyncio
    async def test_total_pages_derived_when_terra_omits_it(self):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "results": [_sample("s1")],
            "resultMetadata": {"unfilteredCount": 250, "filteredCount": 250},
        }

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), page_size=100
            )

        assert result["total_pages"] == 3  # ceiling of 250/100
        assert result["has_more"] is True

    @pytest.mark.asyncio
    async def test_rejects_out_of_range_paging(self):
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError, match="page must be 1 or greater"):
            await terra_server.get_entities("ns", "ws", "sample", AsyncMock(), page=0)
        with pytest.raises(ToolError, match="page_size must be between 1 and 1000"):
            await terra_server.get_entities("ns", "ws", "sample", AsyncMock(), page_size=0)
        with pytest.raises(ToolError, match="page_size must be between 1 and 1000"):
            await terra_server.get_entities("ns", "ws", "sample", AsyncMock(), page_size=5000)

    @pytest.mark.asyncio
    async def test_bad_column_name_explains_how_to_find_valid_ones(self):
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.text = "Attribute nonexistent not found"

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            with pytest.raises(ToolError, match="get_workspace_data_tables"):
                await terra_server.get_entities(
                    "ns", "ws", "sample", AsyncMock(), columns=["nonexistent"]
                )

    @pytest.mark.asyncio
    async def test_oversized_page_is_refused_with_advice(self):
        """A real 163-column table returns ~1.08 MB per 100 rows; that must not land."""
        from fastmcp.exceptions import ToolError

        wide = [_sample(f"s{i}", **{f"col_{c}": "x" * 60 for c in range(163)}) for i in range(100)]
        mock_response = _entity_page(wide, unfiltered=3473, filtered=3473, pages=35)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.get_entities("ns", "ws", "sample", AsyncMock())

        message = str(exc_info.value)
        assert "over the 250,000 byte limit" in message
        assert "100 rows, 163 attributes on the first row" in message
        assert "columns=[...]" in message
        assert "get_workspace_data_tables" in message

    @pytest.mark.asyncio
    async def test_narrow_page_passes_the_size_guard(self):
        """The same table with two columns is ~28 KB and must come straight through."""
        narrow = [
            _sample(f"s{i}", aligned_bam="gs://bucket/" + "p" * 80, aligned_bai="gs://b/x.bai")
            for i in range(100)
        ]
        mock_response = _entity_page(narrow, unfiltered=3473, filtered=3473, pages=35)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), columns=["aligned_bam", "aligned_bai"]
            )

        assert result["count"] == 100

    @pytest.mark.asyncio
    async def test_size_guard_can_be_disabled_or_raised(self):
        wide = [_sample(f"s{i}", **{f"col_{c}": "x" * 60 for c in range(163)}) for i in range(100)]
        mock_response = _entity_page(wide, unfiltered=3473, filtered=3473, pages=35)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            disabled = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), max_response_bytes=0
            )
            raised = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), max_response_bytes=50_000_000
            )

        assert disabled["count"] == 100
        assert raised["count"] == 100

    @pytest.mark.asyncio
    async def test_get_entities_workspace_not_found(self):
        """Test handling of non-existent workspace"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await terra_server.get_entities(
                    workspace_namespace="nonexistent",
                    workspace_name="workspace",
                    entity_type="sample",
                    ctx=ctx,
                )

            assert "not found" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_get_entities_empty_table(self):
        """Test workspace with no entities of given type"""
        mock_response = _entity_page([], unfiltered=0, filtered=0, pages=0)

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response):
            ctx = AsyncMock()
            result = await terra_server.get_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_type="participant",
                ctx=ctx,
            )

        assert result["count"] == 0
        assert result["entities"] == []
        assert result["has_more"] is False


class TestGetMethodConfig:
    """Test get_method_config tool"""

    @pytest.mark.asyncio
    async def test_get_method_config_success(self):
        """Test successful method config retrieval"""
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "namespace": "broad-dsde-methods",
            "name": "my_workflow",
            "rootEntityType": "sample",
            "methodRepoMethod": {
                "methodNamespace": "broad",
                "methodName": "MyWorkflow",
                "methodVersion": 5,
            },
            "inputs": {
                "MyWorkflow.input_bam": "this.bam_file",
                "MyWorkflow.reference": "workspace.reference_genome",
            },
            "outputs": {
                "MyWorkflow.output_vcf": "this.output_vcf",
            },
        }

        with patch("terra_mcp.server.fapi.get_workspace_config", return_value=mock_response):
            get_method_config_fn = terra_server.get_method_config

            ctx = AsyncMock()
            result = await get_method_config_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                ctx=ctx,
            )

            assert result["name"] == "my_workflow"
            assert result["rootEntityType"] == "sample"
            assert result["methodRepoMethod"]["methodVersion"] == 5
            assert "MyWorkflow.input_bam" in result["inputs"]

    @pytest.mark.asyncio
    async def test_get_method_config_not_found(self):
        """Test handling of non-existent method config"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_workspace_config", return_value=mock_response):
            get_method_config_fn = terra_server.get_method_config

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await get_method_config_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad",
                    config_name="nonexistent",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg


class TestUpdateMethodConfig:
    """Test update_method_config tool.

    Terra's update endpoint replaces a configuration; it does not merge. The
    tool therefore reads the current configuration, applies the caller's
    updates to it and sends the whole thing (issue #24). These tests assert on
    the body that is sent.
    """

    CURRENT = {
        "namespace": "broad-dsde-methods",
        "name": "my_workflow",
        "rootEntityType": "sample",
        "methodRepoMethod": {
            "methodName": "MyWorkflow",
            "methodNamespace": "broad",
            "methodVersion": 5,
            "sourceRepo": "agora",
            "methodUri": "agora://broad/MyWorkflow/5",
        },
        "inputs": {
            "MyWorkflow.reads": "this.reads_bam",
            "MyWorkflow.reference": "workspace.reference_fasta",
        },
        "outputs": {"MyWorkflow.report": "this.report"},
        "prerequisites": {},
        "methodConfigVersion": 3,
        "deleted": False,
    }

    @staticmethod
    def _response(status_code, payload=None, text=""):
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = payload
        response.text = text
        return response

    @staticmethod
    def _wrapped(config, **problems):
        wrapped = {
            "methodConfiguration": config,
            "validInputs": [],
            "validOutputs": [],
            "invalidInputs": {},
            "invalidOutputs": {},
            "missingInputs": [],
            "extraInputs": [],
        }
        wrapped.update(problems)
        return wrapped

    async def _update(self, updates, put_response=None, ctx=None, **kwargs):
        """Run the tool against CURRENT; return (result, body sent, mocks)."""
        import copy

        current = copy.deepcopy(self.CURRENT)
        if put_response is None:
            put_response = self._response(200, self._wrapped(copy.deepcopy(self.CURRENT)))
        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, current),
            ) as mock_get,
            patch(
                "terra_mcp.server.fapi.update_workspace_config", return_value=put_response
            ) as mock_put,
        ):
            result = await terra_server.update_method_config(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                updates=updates,
                ctx=ctx or AsyncMock(),
                **kwargs,
            )
        body = mock_put.call_args.args[4] if mock_put.called else None
        return result, body, (mock_get, mock_put, current)

    @pytest.mark.asyncio
    async def test_update_sends_the_whole_config_not_just_the_updates(self, enable_writes):
        """The body must be a complete configuration, or Terra answers 400."""
        _, body, (mock_get, mock_put, _) = await self._update(
            {"inputs": {"MyWorkflow.reads": "this.cram"}}
        )

        mock_get.assert_called_once_with("test-ns", "test-ws", "broad-dsde-methods", "my_workflow")
        assert mock_put.call_args.args[:4] == (
            "test-ns",
            "test-ws",
            "broad-dsde-methods",
            "my_workflow",
        )
        assert set(body) == set(self.CURRENT)
        assert body["namespace"] == "broad-dsde-methods"
        assert body["name"] == "my_workflow"
        for untouched in ("rootEntityType", "methodRepoMethod", "outputs", "prerequisites"):
            assert body[untouched] == self.CURRENT[untouched], untouched

    @pytest.mark.asyncio
    async def test_update_merges_inputs_by_default(self, enable_writes):
        """Changing one input keeps the others."""
        _, body, _ = await self._update({"inputs": {"MyWorkflow.reads": "this.cram"}})

        assert body["inputs"] == {
            "MyWorkflow.reads": "this.cram",
            "MyWorkflow.reference": "workspace.reference_fasta",
        }

    @pytest.mark.asyncio
    async def test_update_merge_adds_a_new_key(self, enable_writes):
        """A key the config does not have yet is added alongside the rest."""
        _, body, _ = await self._update({"outputs": {"MyWorkflow.metrics": "this.metrics"}})

        assert body["outputs"] == {
            "MyWorkflow.report": "this.report",
            "MyWorkflow.metrics": "this.metrics",
        }

    @pytest.mark.asyncio
    async def test_update_merge_removes_a_key_set_to_none(self, enable_writes):
        """In merge mode, null is how a single mapping is deleted."""
        _, body, _ = await self._update({"inputs": {"MyWorkflow.reference": None}})

        assert body["inputs"] == {"MyWorkflow.reads": "this.reads_bam"}

    @pytest.mark.asyncio
    async def test_update_replace_mode_replaces_inputs_whole(self, enable_writes):
        """merge_nested=False: the passed dict becomes the field."""
        _, body, _ = await self._update(
            {"inputs": {"MyWorkflow.reads": "this.cram"}}, merge_nested=False
        )

        assert body["inputs"] == {"MyWorkflow.reads": "this.cram"}
        # Fields that were not passed are still carried over from the current config.
        assert body["outputs"] == self.CURRENT["outputs"]
        assert body["name"] == "my_workflow"

    @pytest.mark.asyncio
    async def test_update_version_change_drops_the_stale_method_uri(self, enable_writes):
        """A leftover methodUri would make Terra ignore the new methodVersion.

        Verified against live Terra: sent a new methodVersion together with the
        old methodUri, it answers 200 and keeps the old version. Without the
        URI it resolves the method from namespace/name/version.
        """
        _, body, _ = await self._update({"methodRepoMethod": {"methodVersion": 6}})

        method = body["methodRepoMethod"]
        assert method["methodVersion"] == 6
        assert "methodUri" not in method
        # The rest of the method reference is kept by the merge.
        assert method["methodName"] == "MyWorkflow"
        assert method["methodNamespace"] == "broad"
        assert method["sourceRepo"] == "agora"

    @pytest.mark.asyncio
    async def test_update_replace_mode_also_sends_no_stale_method_uri(self, enable_writes):
        """The docstring's own example must change the version in either mode."""
        _, body, _ = await self._update(
            {
                "methodRepoMethod": {
                    "methodNamespace": "broad",
                    "methodName": "MyWorkflow",
                    "methodVersion": 6,
                }
            },
            merge_nested=False,
        )

        assert body["methodRepoMethod"] == {
            "methodNamespace": "broad",
            "methodName": "MyWorkflow",
            "methodVersion": 6,
        }

    @pytest.mark.asyncio
    async def test_update_keeps_a_method_uri_the_caller_supplied(self, enable_writes):
        """Only a URI inherited from the old config is dropped."""
        _, body, _ = await self._update(
            {
                "methodRepoMethod": {
                    "methodVersion": 6,
                    "methodUri": "agora://broad/MyWorkflow/6",
                }
            }
        )

        assert body["methodRepoMethod"]["methodUri"] == "agora://broad/MyWorkflow/6"

    @pytest.mark.asyncio
    async def test_update_leaves_method_uri_alone_when_method_is_not_updated(self, enable_writes):
        """An inputs-only update must not disturb the method reference."""
        _, body, _ = await self._update({"inputs": {"MyWorkflow.reads": "this.cram"}})

        assert body["methodRepoMethod"] == self.CURRENT["methodRepoMethod"]

    @pytest.mark.asyncio
    async def test_update_replaces_a_scalar_field(self, enable_writes):
        """Non-dict fields are simply set."""
        _, body, _ = await self._update({"rootEntityType": "sample_set"})

        assert body["rootEntityType"] == "sample_set"
        assert body["inputs"] == self.CURRENT["inputs"]

    @pytest.mark.asyncio
    async def test_update_does_not_mutate_its_arguments_or_the_fetched_config(self, enable_writes):
        """Neither the caller's dict nor FISS's response is rewritten."""
        import copy

        updates = {
            "inputs": {"MyWorkflow.reference": None},
            "methodRepoMethod": {"methodVersion": 6},
        }
        snapshot = copy.deepcopy(updates)
        _, _, (_, _, fetched) = await self._update(updates)

        assert updates == snapshot
        assert fetched == self.CURRENT

    @pytest.mark.asyncio
    async def test_update_returns_the_config_with_a_clean_validation(self, enable_writes):
        """Terra wraps its answer; the config's fields come back top-level."""
        import copy

        updated = copy.deepcopy(self.CURRENT)
        updated["methodRepoMethod"]["methodVersion"] = 6
        ctx = AsyncMock()
        result, _, _ = await self._update(
            {"methodRepoMethod": {"methodVersion": 6}},
            put_response=self._response(200, self._wrapped(updated)),
            ctx=ctx,
        )

        assert result["methodRepoMethod"]["methodVersion"] == 6
        assert "methodConfiguration" not in result
        assert result["validation"] == {
            "ok": True,
            "invalidInputs": {},
            "missingInputs": [],
            "extraInputs": [],
            "invalidOutputs": {},
        }
        ctx.warning.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_surfaces_validation_problems(self, enable_writes):
        """An update that breaks a mapping is applied, and says so."""
        import copy

        ctx = AsyncMock()
        wrapped = self._wrapped(
            copy.deepcopy(self.CURRENT),
            invalidInputs={"MyWorkflow.reads": "Attribute cram does not exist"},
            missingInputs=["MyWorkflow.reference"],
        )
        result, _, _ = await self._update(
            {"inputs": {"MyWorkflow.reads": "this.cram"}},
            put_response=self._response(200, wrapped),
            ctx=ctx,
        )

        assert result["validation"]["ok"] is False
        assert result["validation"]["invalidInputs"] == {
            "MyWorkflow.reads": "Attribute cram does not exist"
        }
        assert result["validation"]["missingInputs"] == ["MyWorkflow.reference"]
        ctx.warning.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_config_not_found(self, enable_writes):
        """A missing configuration is reported from the read; nothing is sent."""
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(404),
            ),
            patch("terra_mcp.server.fapi.update_workspace_config") as mock_put,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.update_method_config(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad",
                    config_name="nonexistent",
                    updates={"inputs": {}},
                    ctx=AsyncMock(),
                )

        assert "not found" in str(exc_info.value)
        assert "broad/nonexistent" in str(exc_info.value)
        mock_put.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_access_denied_reading(self, enable_writes):
        """A 403 on the read is reported; nothing is sent."""
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(403),
            ),
            patch("terra_mcp.server.fapi.update_workspace_config") as mock_put,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.update_method_config(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad",
                    config_name="my_workflow",
                    updates={"inputs": {}},
                    ctx=AsyncMock(),
                )

        assert "Access denied" in str(exc_info.value)
        mock_put.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_method_snapshot_not_found_is_not_reported_as_missing_config(
        self, enable_writes
    ):
        """A 404 on the write means Terra could not find the *method*.

        The configuration was just read successfully, so calling it "not found"
        would send the caller looking in the wrong place. Terra's own message
        names the snapshot it could not get.
        """
        from fastmcp.exceptions import ToolError

        terra_says = {
            "message": "Cannot get agora://broad/MyWorkflow/999 from method repo.",
            "source": "rawls",
            "statusCode": 404,
        }
        with pytest.raises(ToolError) as exc_info:
            await self._update(
                {"methodRepoMethod": {"methodVersion": 999}},
                put_response=self._response(404, terra_says, text="{...}"),
            )

        message = str(exc_info.value)
        assert "Cannot get agora://broad/MyWorkflow/999 from method repo." in message
        assert "HTTP 404" in message

    @pytest.mark.asyncio
    async def test_update_rejection_includes_terras_reason(self, enable_writes):
        """A 400 must carry Terra's explanation, not just the status code."""
        from fastmcp.exceptions import ToolError

        terra_says = {
            "400 Bad Request": "The request content was malformed:\nObject is missing "
            "required member 'rootEntityType'",
            "timestamp": 1797110767018,
        }
        with pytest.raises(ToolError) as exc_info:
            await self._update(
                {"rootEntityType": "sample_set"},
                put_response=self._response(400, terra_says, text="{...}"),
            )

        message = str(exc_info.value)
        assert "missing required member 'rootEntityType'" in message
        assert "HTTP 400" in message

    @pytest.mark.asyncio
    async def test_update_access_denied_writing(self, enable_writes):
        """A 403 on the write is a permissions problem."""
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError) as exc_info:
            await self._update({"inputs": {}}, put_response=self._response(403))

        assert "Access denied" in str(exc_info.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("updates", [{}, None, ["inputs"], "inputs"])
    async def test_update_rejects_empty_or_non_dict_updates(self, enable_writes, updates):
        """Nothing to apply is an error before any API call."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.get_workspace_config") as mock_get,
            patch("terra_mcp.server.fapi.update_workspace_config") as mock_put,
        ):
            with pytest.raises(ToolError):
                await terra_server.update_method_config(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad",
                    config_name="my_workflow",
                    updates=updates,
                    ctx=AsyncMock(),
                )

        mock_get.assert_not_called()
        mock_put.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_blocked_in_read_only_mode(self):
        """Without --allow-writes nothing is read or sent."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.get_workspace_config") as mock_get,
            patch("terra_mcp.server.fapi.update_workspace_config") as mock_put,
        ):
            with pytest.raises(ToolError):
                await terra_server.update_method_config(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad",
                    config_name="my_workflow",
                    updates={"inputs": {}},
                    ctx=AsyncMock(),
                )

        mock_get.assert_not_called()
        mock_put.assert_not_called()


class TestCopyMethodConfig:
    """Test copy_method_config tool.

    The copy is a read of the source config followed by a create under the new
    name. These tests assert on what is sent to FISS, not only on the mocked
    return value: the previous implementation called fapi.copy_config_from_repo
    with one argument too few and raised TypeError on every call, which tests
    that only inspected the mock's return value could not see (issue #22).
    """

    SOURCE_CONFIG = {
        "namespace": "broad-dsde-methods",
        "name": "my_workflow",
        "rootEntityType": "sample",
        "methodRepoMethod": {
            "methodName": "my_workflow",
            "methodNamespace": "broad-dsde-methods",
            "methodVersion": 7,
            "sourceRepo": "agora",
            "methodUri": "agora://broad-dsde-methods/my_workflow/7",
        },
        "inputs": {"my_workflow.reads": "this.reads_bam"},
        "outputs": {"my_workflow.report": "this.report"},
        "prerequisites": {},
        "methodConfigVersion": 12,
        "deleted": False,
    }

    @staticmethod
    def _response(status_code, payload=None):
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = payload
        response.text = ""
        return response

    async def _copy(self, **overrides):
        kwargs = dict(
            workspace_namespace="test-ns",
            workspace_name="test-ws",
            from_config_namespace="broad-dsde-methods",
            from_config_name="my_workflow",
            to_config_namespace="dev",
            to_config_name="my_workflow_copy",
            ctx=AsyncMock(),
        )
        kwargs.update(overrides)
        return await terra_server.copy_method_config(**kwargs)

    @pytest.mark.asyncio
    async def test_copy_reads_source_and_creates_under_new_name(self, enable_writes):
        """The source is fetched, then created under the destination name."""
        import copy

        source = copy.deepcopy(self.SOURCE_CONFIG)
        created = {**copy.deepcopy(self.SOURCE_CONFIG), "namespace": "dev"}
        created["name"] = "my_workflow_copy"

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, source),
            ) as mock_get,
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(201, created),
            ) as mock_create,
        ):
            result = await self._copy()

        mock_get.assert_called_once_with("test-ns", "test-ws", "broad-dsde-methods", "my_workflow")
        mock_create.assert_called_once()
        namespace, workspace, body = mock_create.call_args.args
        assert (namespace, workspace) == ("test-ns", "test-ws")

        # Renamed to the destination...
        assert body["namespace"] == "dev"
        assert body["name"] == "my_workflow_copy"
        # ...with the content carried over unchanged.
        for key in ("rootEntityType", "methodRepoMethod", "inputs", "outputs", "prerequisites"):
            assert body[key] == self.SOURCE_CONFIG[key], key

        assert result["namespace"] == "dev"
        assert result["name"] == "my_workflow_copy"

    @pytest.mark.asyncio
    async def test_copy_starts_a_fresh_version_history(self, enable_writes):
        """A copy is a new config: it must not inherit the source's bookkeeping."""
        import copy

        source = copy.deepcopy(self.SOURCE_CONFIG)
        source["deleted"] = False
        source["deletedDate"] = None

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, source),
            ),
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(201, {}),
            ) as mock_create,
        ):
            await self._copy()

        body = mock_create.call_args.args[2]
        assert body["methodConfigVersion"] == 1
        assert body["deleted"] is False
        assert "deletedDate" not in body

    @pytest.mark.asyncio
    async def test_copy_does_not_mutate_the_fetched_source(self, enable_writes):
        """Building the new body must not rewrite the dict FISS handed back."""
        import copy

        source = copy.deepcopy(self.SOURCE_CONFIG)

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, source),
            ),
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(201, {}),
            ) as mock_create,
        ):
            await self._copy()

        assert source == self.SOURCE_CONFIG
        body = mock_create.call_args.args[2]
        assert body["inputs"] is not source["inputs"]

    def _wrapped(self, **problems):
        """A create response as Terra really sends it: config plus validation."""
        import copy

        created = {**copy.deepcopy(self.SOURCE_CONFIG), "namespace": "dev"}
        created["name"] = "my_workflow_copy"
        wrapped = {
            "methodConfiguration": created,
            "validInputs": ["my_workflow.reads"],
            "validOutputs": ["my_workflow.report"],
            "invalidInputs": {},
            "invalidOutputs": {},
            "missingInputs": [],
            "extraInputs": [],
        }
        wrapped.update(problems)
        return wrapped

    async def _copy_with_create_response(self, payload, ctx=None):
        import copy

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, copy.deepcopy(self.SOURCE_CONFIG)),
            ),
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(201, payload),
            ),
        ):
            return await self._copy(**({"ctx": ctx} if ctx is not None else {}))

    @pytest.mark.asyncio
    async def test_copy_unwraps_a_validated_response(self, enable_writes):
        """Terra wraps the created config; the config's fields stay top-level."""
        result = await self._copy_with_create_response(self._wrapped())

        assert result["name"] == "my_workflow_copy"
        assert result["namespace"] == "dev"
        assert result["inputs"] == self.SOURCE_CONFIG["inputs"]
        assert "methodConfiguration" not in result

    @pytest.mark.asyncio
    async def test_copy_reports_a_clean_validation(self, enable_writes):
        """A copy Terra validated without complaint says so."""
        ctx = AsyncMock()
        result = await self._copy_with_create_response(self._wrapped(), ctx=ctx)

        assert result["validation"] == {
            "ok": True,
            "invalidInputs": {},
            "missingInputs": [],
            "extraInputs": [],
            "invalidOutputs": {},
        }
        ctx.warning.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_copy_surfaces_validation_problems(self, enable_writes):
        """Terra's complaints about the copy reach the caller, and are logged."""
        ctx = AsyncMock()
        wrapped = self._wrapped(
            invalidInputs={"my_workflow.reads": "Attribute reads_bam does not exist"},
            missingInputs=["my_workflow.reference"],
            extraInputs=["my_workflow.removed_input"],
            invalidOutputs={"my_workflow.report": "Invalid attribute name"},
        )
        result = await self._copy_with_create_response(wrapped, ctx=ctx)

        validation = result["validation"]
        assert validation["ok"] is False
        assert validation["invalidInputs"] == {
            "my_workflow.reads": "Attribute reads_bam does not exist"
        }
        assert validation["missingInputs"] == ["my_workflow.reference"]
        assert validation["extraInputs"] == ["my_workflow.removed_input"]
        assert validation["invalidOutputs"] == {"my_workflow.report": "Invalid attribute name"}

        # The copy still succeeded: the config comes back, with a warning logged.
        assert result["name"] == "my_workflow_copy"
        ctx.warning.assert_awaited_once()
        assert "my_workflow_copy" in ctx.warning.await_args.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "problem",
        [
            {"invalidInputs": {"my_workflow.reads": "bad"}},
            {"missingInputs": ["my_workflow.reference"]},
            {"extraInputs": ["my_workflow.removed_input"]},
            {"invalidOutputs": {"my_workflow.report": "bad"}},
        ],
    )
    async def test_copy_any_single_problem_makes_validation_not_ok(self, enable_writes, problem):
        """Each of the four problem lists is enough on its own."""
        result = await self._copy_with_create_response(self._wrapped(**problem))

        assert result["validation"]["ok"] is False

    @pytest.mark.asyncio
    async def test_copy_bare_response_has_no_validation(self, enable_writes):
        """If Terra sends only the config, do not invent a validation verdict."""
        import copy

        created = {**copy.deepcopy(self.SOURCE_CONFIG), "name": "my_workflow_copy"}
        result = await self._copy_with_create_response(created)

        assert result["name"] == "my_workflow_copy"
        assert "validation" not in result

    @pytest.mark.asyncio
    async def test_copy_does_not_use_the_methods_repo_endpoint(self, enable_writes):
        """copy_config_from_repo copies from Agora, not within a workspace."""
        import copy

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, copy.deepcopy(self.SOURCE_CONFIG)),
            ),
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(201, {}),
            ),
            patch("terra_mcp.server.fapi.copy_config_from_repo") as mock_repo_copy,
        ):
            await self._copy()

        mock_repo_copy.assert_not_called()

    @pytest.mark.asyncio
    async def test_copy_source_not_found(self, enable_writes):
        """A missing source is reported, and nothing is created."""
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(404),
            ),
            patch("terra_mcp.server.fapi.create_workspace_config") as mock_create,
        ):
            with pytest.raises(ToolError) as exc_info:
                await self._copy(from_config_name="nonexistent")

        assert "not found" in str(exc_info.value)
        assert "nonexistent" in str(exc_info.value)
        mock_create.assert_not_called()

    @pytest.mark.asyncio
    async def test_copy_access_denied_reading_source(self, enable_writes):
        """A 403 on the read is reported, and nothing is created."""
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(403),
            ),
            patch("terra_mcp.server.fapi.create_workspace_config") as mock_create,
        ):
            with pytest.raises(ToolError) as exc_info:
                await self._copy()

        assert "Access denied" in str(exc_info.value)
        mock_create.assert_not_called()

    @pytest.mark.asyncio
    async def test_copy_destination_already_exists(self, enable_writes):
        """A 409 from the create names the destination that is taken."""
        import copy

        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, copy.deepcopy(self.SOURCE_CONFIG)),
            ),
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(409),
            ),
        ):
            with pytest.raises(ToolError) as exc_info:
                await self._copy()

        assert "already exists" in str(exc_info.value)
        assert "dev/my_workflow_copy" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_copy_access_denied_creating(self, enable_writes):
        """A 403 from the create is reported as a permissions problem."""
        import copy

        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace_config",
                return_value=self._response(200, copy.deepcopy(self.SOURCE_CONFIG)),
            ),
            patch(
                "terra_mcp.server.fapi.create_workspace_config",
                return_value=self._response(403),
            ),
        ):
            with pytest.raises(ToolError) as exc_info:
                await self._copy()

        assert "Access denied" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_copy_onto_itself_is_rejected_before_any_api_call(self, enable_writes):
        """Source and destination must differ; no request is made if they do not."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.get_workspace_config") as mock_get,
            patch("terra_mcp.server.fapi.create_workspace_config") as mock_create,
        ):
            with pytest.raises(ToolError) as exc_info:
                await self._copy(
                    to_config_namespace="broad-dsde-methods", to_config_name="my_workflow"
                )

        assert "same" in str(exc_info.value)
        mock_get.assert_not_called()
        mock_create.assert_not_called()

    @pytest.mark.asyncio
    async def test_copy_blocked_in_read_only_mode(self):
        """Without --allow-writes nothing is read or created."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.get_workspace_config") as mock_get,
            patch("terra_mcp.server.fapi.create_workspace_config") as mock_create,
        ):
            with pytest.raises(ToolError):
                await self._copy()

        mock_get.assert_not_called()
        mock_create.assert_not_called()


class TestSubmitWorkflow:
    """Test submit_workflow tool"""

    @pytest.mark.asyncio
    async def test_submit_workflow_success(self, enable_writes):
        """Test successful workflow submission"""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {
            "submissionId": "new-sub-123",
            "status": "Submitted",
            "submissionDate": "2024-01-01T10:00:00Z",
        }

        with patch("terra_mcp.server.fapi.create_submission", return_value=mock_response):
            submit_workflow_fn = terra_server.submit_workflow

            ctx = AsyncMock()
            result = await submit_workflow_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                entity_type="sample",
                entity_name="sample_1",
                ctx=ctx,
            )

            assert result["submissionId"] == "new-sub-123"
            assert result["status"] == "Submitted"

    @pytest.mark.asyncio
    async def test_submit_workflow_config_not_found(self, enable_writes):
        """Test handling of non-existent method config"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.create_submission", return_value=mock_response):
            submit_workflow_fn = terra_server.submit_workflow

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await submit_workflow_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad",
                    config_name="nonexistent",
                    entity_type="sample",
                    entity_name="sample_1",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg or "Failed to submit" in error_msg

    @pytest.mark.asyncio
    async def test_submit_workflow_with_expression(self, enable_writes):
        """Test workflow submission with entity expression"""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {
            "submissionId": "new-sub-456",
            "status": "Submitted",
        }

        with patch("terra_mcp.server.fapi.create_submission", return_value=mock_response):
            submit_workflow_fn = terra_server.submit_workflow

            ctx = AsyncMock()
            result = await submit_workflow_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                entity_type="sample_set",
                entity_name=None,
                expression="this.samples",
                ctx=ctx,
            )

            assert result["submissionId"] == "new-sub-456"

    @pytest.mark.asyncio
    async def test_submit_workflow_passes_entity_and_etype_by_keyword(self, enable_writes):
        """entity_name and entity_type must reach FISS the right way round.

        fapi.create_submission's signature is
        (wnamespace, workspace, cnamespace, config, entity=None, etype=None, ...),
        so the entity *name* comes before the entity *type*. Passing our
        entity_type, entity_name pair positionally inverts them, and Rawls
        rejects the submission with HTTP 400: "Method configuration expects an
        entity of type flowcell, but you gave us an entity of type <id>".
        See issue #20.
        """
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"submissionId": "sub-1", "status": "Submitted"}

        with patch(
            "terra_mcp.server.fapi.create_submission", return_value=mock_response
        ) as mock_create:
            ctx = AsyncMock()
            await terra_server.submit_workflow(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                entity_type="flowcell",
                entity_name="flowcell-abc",
                ctx=ctx,
            )

            kwargs = mock_create.call_args.kwargs
            assert kwargs["entity"] == "flowcell-abc", "the entity NAME must be passed as `entity`"
            assert kwargs["etype"] == "flowcell", "the entity TYPE must be passed as `etype`"

    @pytest.mark.asyncio
    async def test_submit_workflow_forwards_expression_and_callcache(self, enable_writes):
        """The batch-submission arguments must actually reach FISS."""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"submissionId": "sub-2", "status": "Submitted"}

        with patch(
            "terra_mcp.server.fapi.create_submission", return_value=mock_response
        ) as mock_create:
            ctx = AsyncMock()
            await terra_server.submit_workflow(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                entity_type="sample_set",
                entity_name=None,
                expression="this.samples",
                use_callcache=False,
                ctx=ctx,
            )

            kwargs = mock_create.call_args.kwargs
            assert kwargs["etype"] == "sample_set"
            assert kwargs["entity"] is None
            assert kwargs["expression"] == "this.samples"
            assert kwargs["use_callcache"] is False

    @pytest.mark.asyncio
    async def test_submit_workflow_forwards_optional_submission_settings(self, enable_writes):
        """The newly exposed FISS submission settings must be forwarded."""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"submissionId": "sub-3", "status": "Submitted"}

        with patch(
            "terra_mcp.server.fapi.create_submission", return_value=mock_response
        ) as mock_create:
            ctx = AsyncMock()
            await terra_server.submit_workflow(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                entity_type="sample",
                entity_name="sample_1",
                user_comment="regression run for PR 21",
                delete_intermediate_output_files=True,
                memory_retry_multiplier=1.5,
                per_workflow_cost_cap=20.0,
                ctx=ctx,
            )

            kwargs = mock_create.call_args.kwargs
            assert kwargs["user_comment"] == "regression run for PR 21"
            assert kwargs["delete_intermediate_output_files"] is True
            assert kwargs["memory_retry_multiplier"] == 1.5
            assert kwargs["per_workflow_cost_cap"] == 20.0

    @pytest.mark.asyncio
    async def test_submit_workflow_optional_settings_default_to_fiss_defaults(self, enable_writes):
        """Omitting the optional settings must not change what Terra receives.

        These values are forwarded on every call, so their defaults have to
        match fapi.create_submission's own or we would silently alter the
        behaviour of existing submissions.
        """
        import inspect

        from firecloud import api as fapi

        fiss_defaults = {
            name: param.default
            for name, param in inspect.signature(fapi.create_submission).parameters.items()
        }

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"submissionId": "sub-4", "status": "Submitted"}

        with patch(
            "terra_mcp.server.fapi.create_submission", return_value=mock_response
        ) as mock_create:
            ctx = AsyncMock()
            await terra_server.submit_workflow(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="my_workflow",
                entity_type="sample",
                entity_name="sample_1",
                ctx=ctx,
            )

            kwargs = mock_create.call_args.kwargs
            for name in (
                "user_comment",
                "delete_intermediate_output_files",
                "memory_retry_multiplier",
                "per_workflow_cost_cap",
            ):
                assert kwargs[name] == fiss_defaults[name], (
                    f"{name} default must match fapi.create_submission's "
                    f"({fiss_defaults[name]!r}), got {kwargs[name]!r}"
                )

    @pytest.mark.asyncio
    async def test_submit_workflow_without_a_root_entity(self, enable_writes):
        """A config with no root entity type is submitted with no entity at all."""
        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"submissionId": "sub-5", "status": "Submitted"}

        with patch(
            "terra_mcp.server.fapi.create_submission", return_value=mock_response
        ) as mock_create:
            result = await terra_server.submit_workflow(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                config_namespace="broad-dsde-methods",
                config_name="rootless_workflow",
                ctx=AsyncMock(),
            )

        kwargs = mock_create.call_args.kwargs
        assert kwargs["etype"] is None
        assert kwargs["entity"] is None
        assert kwargs["expression"] is None
        assert result["submissionId"] == "sub-5"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "entity_args",
        [
            {"entity_name": "sample_1"},
            {"expression": "this.samples"},
            {"entity_name": "set_1", "expression": "this.samples"},
            {"entity_type": "", "entity_name": "sample_1"},
        ],
    )
    async def test_submit_workflow_entity_without_type_is_rejected(
        self, enable_writes, entity_args
    ):
        """Naming an entity or expression without its type fails before any API call."""
        from fastmcp.exceptions import ToolError

        with patch("terra_mcp.server.fapi.create_submission") as mock_create:
            with pytest.raises(ToolError) as exc_info:
                await terra_server.submit_workflow(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="broad-dsde-methods",
                    config_name="my_workflow",
                    ctx=AsyncMock(),
                    **entity_args,
                )

        assert "entity_type" in str(exc_info.value)
        mock_create.assert_not_called()


class TestAbortSubmission:
    """Test abort_submission tool"""

    @pytest.mark.asyncio
    async def test_abort_submission_success(self, enable_writes):
        """Test successful submission abort"""
        mock_response = MagicMock()
        mock_response.status_code = 204  # No content - successful abort

        with patch("terra_mcp.server.fapi.abort_submission", return_value=mock_response):
            abort_submission_fn = terra_server.abort_submission

            ctx = AsyncMock()
            result = await abort_submission_fn(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                submission_id="sub-123",
                ctx=ctx,
            )

            assert result["submission_id"] == "sub-123"
            assert result["status"] == "abort_requested"

    @pytest.mark.asyncio
    async def test_abort_submission_not_found(self, enable_writes):
        """Test handling of non-existent submission"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 404

        with patch("terra_mcp.server.fapi.abort_submission", return_value=mock_response):
            abort_submission_fn = terra_server.abort_submission

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await abort_submission_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="nonexistent",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg

    @pytest.mark.asyncio
    async def test_abort_submission_already_completed(self, enable_writes):
        """Test aborting already completed submission"""
        from fastmcp.exceptions import ToolError

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.text = "Submission already completed"

        with patch("terra_mcp.server.fapi.abort_submission", return_value=mock_response):
            abort_submission_fn = terra_server.abort_submission

            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await abort_submission_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="completed-sub",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "Failed to abort" in error_msg or "400" in error_msg


# ===== Phase 4: Data Management Tools Tests =====


class TestUploadEntities:
    """Test upload_entities tool.

    upload_entities is an upsert built from two FISS calls per batch:

    1. One minimal one-column loadfile per entityType via
       fapi.upload_entities() with model="flexible" - creates rows that
       don't exist yet and is a safe no-op for rows that do (delete_empty
       defaults to False, so existing attributes survive).
    2. One fapi.update_entity() PATCH per entity to set attributes. PATCH
       carries arbitrary JSON, so entity references and entity-reference
       lists are expressible - the TSV path never had that.

    The original bug (#11): entity_data (a list of dicts) was passed
    straight to fapi.upload_entities(), which takes a TSV load-file
    *string*. urlencode() stringified the list into a Python repr and
    Firecloud rejected every call with 400 "Invalid first column header",
    regardless of payload.
    """

    @staticmethod
    def _ok(status_code=200):
        response = MagicMock()
        response.status_code = status_code
        return response

    @pytest.mark.asyncio
    async def test_upload_entities_precreate_tsv_runs_before_patches(self, enable_writes):
        """The one-column loadfile must be imported before any PATCH, so a
        brand-new entity exists by the time its attributes are set."""
        manager = MagicMock()

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()) as mock_create,
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()) as mock_update,
        ):
            manager.attach_mock(mock_create, "create")
            manager.attach_mock(mock_update, "update")

            entity_data = [
                {"name": "sample_1", "entityType": "sample", "attributes": {"a": "1"}},
                {"name": "sample_2", "entityType": "sample", "attributes": {"a": "2"}},
            ]

            await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=entity_data,
                ctx=AsyncMock(),
            )

            # header format per firecloud/fiss.py -> u'entity:%s_id' % entity_type
            mock_create.assert_called_once_with(
                "test-ns",
                "test-ws",
                "entity:sample_id\nsample_1\nsample_2",
                model="flexible",
            )
            # model="flexible" is required, not cosmetic: the default
            # "firecloud" model only accepts the six built-in entity types.
            assert mock_create.call_args.kwargs["model"] == "flexible"

            call_order = [name for name, _, _ in manager.mock_calls]
            assert call_order[0] == "create"
            assert call_order.count("create") == 1
            assert call_order.count("update") == 2

    @pytest.mark.asyncio
    async def test_upload_entities_one_tsv_per_entity_type(self, enable_writes):
        """A mixed-entityType batch must import one loadfile per type."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()) as mock_create,
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()),
        ):
            entity_data = [
                {"name": "p1", "entityType": "participant", "attributes": {"a": "1"}},
                {"name": "s1", "entityType": "sample", "attributes": {"a": "2"}},
                {"name": "p2", "entityType": "participant", "attributes": {"a": "3"}},
            ]

            await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=entity_data,
                ctx=AsyncMock(),
            )

            assert mock_create.call_count == 2
            payloads = {call.args[2] for call in mock_create.call_args_list}
            assert payloads == {
                "entity:participant_id\np1\np2",
                "entity:sample_id\ns1",
            }

    @pytest.mark.asyncio
    async def test_upload_entities_never_passes_non_str_to_upload_entities(self, enable_writes):
        """Regression test for #11: fapi.upload_entities() takes a TSV
        *string*. Passing entity_data (a list of dicts) is the original bug
        and must never happen again."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()) as mock_create,
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()),
        ):
            entity_data = [
                {"name": "s1", "entityType": "sample", "attributes": {"a": "1"}},
                {"name": "p1", "entityType": "participant", "attributes": {"a": "2"}},
            ]

            await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=entity_data,
                ctx=AsyncMock(),
            )

            assert mock_create.call_count == 2
            for call in mock_create.call_args_list:
                assert isinstance(call.args[2], str), (
                    f"upload_entities got a {type(call.args[2]).__name__}, not a TSV string"
                )

    @pytest.mark.asyncio
    async def test_upload_entities_success_single_entity(self, enable_writes):
        """A single entity's attributes become one PATCH with one
        _attr_set-shaped op per attribute."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()) as mock_update,
        ):
            entity_data = [
                {
                    "name": "sample_1",
                    "entityType": "sample",
                    "attributes": {"sample_id": "S001", "tissue_type": "blood"},
                }
            ]

            result = await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=entity_data,
                ctx=AsyncMock(),
            )

            assert result["success"] is True
            assert result["entity_count"] == 1

            mock_update.assert_called_once_with(
                "test-ns",
                "test-ws",
                "sample",
                "sample_1",
                [
                    {
                        "op": "AddUpdateAttribute",
                        "attributeName": "sample_id",
                        "addUpdateAttribute": "S001",
                    },
                    {
                        "op": "AddUpdateAttribute",
                        "attributeName": "tissue_type",
                        "addUpdateAttribute": "blood",
                    },
                ],
            )

    @pytest.mark.asyncio
    async def test_upload_entities_one_patch_per_entity_in_order(self, enable_writes):
        """Each entity gets its own PATCH, in order - not one batch call."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()) as mock_update,
        ):
            entity_data = [
                {"name": "sample_1", "entityType": "sample", "attributes": {"a": "1"}},
                {"name": "sample_2", "entityType": "sample", "attributes": {"a": "2"}},
            ]

            result = await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=entity_data,
                ctx=AsyncMock(),
            )

            assert result["entity_count"] == 2
            assert mock_update.call_count == 2
            first, second = mock_update.call_args_list
            assert first.args[:4] == ("test-ns", "test-ws", "sample", "sample_1")
            assert second.args[:4] == ("test-ns", "test-ws", "sample", "sample_2")

    @pytest.mark.asyncio
    async def test_upload_entities_returns_per_type_counts(self, enable_writes):
        """entity_types must report per-type counts, since mixed-type batches
        work and a single entity_type field would be misleading."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()),
        ):
            entity_data = [
                {"name": "p1", "entityType": "participant", "attributes": {"a": "1"}},
                {"name": "p2", "entityType": "participant", "attributes": {"a": "2"}},
                {"name": "s1", "entityType": "sample", "attributes": {"a": "3"}},
            ]

            result = await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=entity_data,
                ctx=AsyncMock(),
            )

            assert result["entity_count"] == 3
            assert result["entity_types"] == {"participant": 2, "sample": 1}

    @pytest.mark.asyncio
    async def test_upload_entities_entity_reference_passed_through(self, enable_writes):
        """A single-entity-reference value must reach the PATCH unchanged.

        This is the real shape Terra uses for reference attributes (confirmed
        against a live pair table's `participant` attribute)."""
        reference_value = {"entityType": "participant", "entityName": "17455_0001"}

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()) as mock_update,
        ):
            await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=[
                    {
                        "name": "17455_0001_BL_TN",
                        "entityType": "pair",
                        "attributes": {"participant": reference_value},
                    }
                ],
                ctx=AsyncMock(),
            )

            assert mock_update.call_args.args[4] == [
                {
                    "op": "AddUpdateAttribute",
                    "attributeName": "participant",
                    "addUpdateAttribute": reference_value,
                }
            ]

    @pytest.mark.asyncio
    async def test_upload_entities_entity_reference_list_passed_through(self, enable_writes):
        """An entity-reference-*list* value must reach the PATCH unchanged.

        This is the capability the TSV path never had: linking a participant
        to its list of pairs."""
        pairs_value = {
            "itemsType": "EntityReference",
            "items": [
                {"entityType": "pair", "entityName": "17455_0001_BL_TN"},
                {"entityType": "pair", "entityName": "17455_0001_C3_TN"},
            ],
        }

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok()) as mock_update,
        ):
            await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=[
                    {
                        "name": "17455_0001",
                        "entityType": "participant",
                        "attributes": {"pairs_": pairs_value},
                    }
                ],
                ctx=AsyncMock(),
            )

            mock_update.assert_called_once_with(
                "test-ns",
                "test-ws",
                "participant",
                "17455_0001",
                [
                    {
                        "op": "AddUpdateAttribute",
                        "attributeName": "pairs_",
                        "addUpdateAttribute": pairs_value,
                    }
                ],
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [200, 201, 204])
    async def test_upload_entities_accepts_success_status_codes(self, enable_writes, status_code):
        """200, 201 and 204 are all success - Rawls PATCH can answer 204."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok(status_code)),
            patch("terra_mcp.server.fapi.update_entity", return_value=self._ok(status_code)),
        ):
            result = await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=[{"name": "s1", "entityType": "sample", "attributes": {"a": "1"}}],
                ctx=AsyncMock(),
            )

            assert result["success"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status_code,expected",
        [
            (404, "verify the workspace namespace and name are correct"),
            (403, "may not have permission"),
        ],
    )
    async def test_upload_entities_precreate_failure_is_actionable(
        self, enable_writes, status_code, expected
    ):
        """The loadfile import is the FIRST API call, so a typo'd workspace or a
        missing write grant surfaces there, not on the PATCHes. Those two cases
        must keep their actionable guidance rather than falling through to the
        generic "HTTP 404" branch."""
        from fastmcp.exceptions import ToolError

        failed = MagicMock()
        failed.status_code = status_code
        failed.text = "denied"

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=failed),
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[{"name": "s1", "entityType": "sample", "attributes": {"a": "1"}}],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert expected in error_msg
            assert "test-ns/test-ws" in error_msg
            # nothing was created, and no PATCH should follow a failed import
            assert "No entities were created" in error_msg
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_entity", [123, None, "sample_1", ["sample_1"]])
    async def test_upload_entities_rejects_non_dict_entity(self, enable_writes, bad_entity):
        """A non-dict entity must produce a clear validation error rather than
        falling through to the generic handler. `"name" not in entity` raises
        TypeError for an int/None, and does a misleading substring check for a
        str, so the type has to be checked before the field checks."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.upload_entities") as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[bad_entity],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "index 0" in error_msg
            assert "not a dictionary" in error_msg
            assert type(bad_entity).__name__ in error_msg
            mock_create.assert_not_called()
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_upload_entities_precreate_failure_skips_patches(self, enable_writes):
        """If the loadfile import fails, no PATCH should be attempted."""
        from fastmcp.exceptions import ToolError

        failed = MagicMock()
        failed.status_code = 400
        failed.text = "bad loadfile"

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=failed),
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[{"name": "s1", "entityType": "sample", "attributes": {"a": "1"}}],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "sample" in error_msg
            assert "bad loadfile" in error_msg
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_upload_entities_workspace_not_found(self, enable_writes):
        """Test handling of a 404 from the PATCH"""
        from fastmcp.exceptions import ToolError

        not_found = MagicMock()
        not_found.status_code = 404

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=not_found),
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="nonexistent",
                    workspace_name="workspace",
                    entity_data=[
                        {
                            "name": "sample_1",
                            "entityType": "sample",
                            "attributes": {"sample_id": "S001"},
                        }
                    ],
                    ctx=AsyncMock(),
                )

            assert "not found" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_upload_entities_access_denied(self, enable_writes):
        """Test handling of permission errors"""
        from fastmcp.exceptions import ToolError

        denied = MagicMock()
        denied.status_code = 403

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=denied),
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="restricted",
                    workspace_name="workspace",
                    entity_data=[
                        {
                            "name": "sample_1",
                            "entityType": "sample",
                            "attributes": {"sample_id": "S001"},
                        }
                    ],
                    ctx=AsyncMock(),
                )

            assert "Access denied" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_upload_entities_bad_request_reports_which_entity(self, enable_writes):
        """A 400 from the PATCH must say which entity failed."""
        from fastmcp.exceptions import ToolError

        bad = MagicMock()
        bad.status_code = 400
        bad.text = "invalid attribute value"

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=bad),
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[
                        {"name": "sample_1", "entityType": "sample", "attributes": {"a": "1"}}
                    ],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "sample_1" in error_msg
            assert "400" in error_msg

    @pytest.mark.asyncio
    async def test_upload_entities_unexpected_status_code(self, enable_writes):
        """Test handling of a status code other than the known ones"""
        from fastmcp.exceptions import ToolError

        boom = MagicMock()
        boom.status_code = 500
        boom.text = "Internal Server Error"

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=boom),
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[
                        {"name": "sample_1", "entityType": "sample", "attributes": {"a": "1"}}
                    ],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "sample_1" in error_msg
            assert "500" in error_msg

    @pytest.mark.asyncio
    async def test_upload_entities_failure_names_already_written_entities(self, enable_writes):
        """N sequential PATCHes aren't atomic, so a mid-batch failure must name
        what already landed - otherwise an agent retrying re-applies them."""
        from fastmcp.exceptions import ToolError

        bad = MagicMock()
        bad.status_code = 400
        bad.text = "boom"

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch(
                "terra_mcp.server.fapi.update_entity",
                side_effect=[self._ok(), self._ok(), bad],
            ) as mock_update,
        ):
            entity_data = [
                {"name": "sample_1", "entityType": "sample", "attributes": {"a": "1"}},
                {"name": "sample_2", "entityType": "sample", "attributes": {"a": "2"}},
                {"name": "sample_3", "entityType": "sample", "attributes": {"a": "3"}},
                {"name": "sample_4", "entityType": "sample", "attributes": {"a": "4"}},
            ]

            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=entity_data,
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "sample_3" in error_msg
            # the two that landed must be named
            assert "sample_1" in error_msg
            assert "sample_2" in error_msg
            # all four rows exist though - step 1 created them up front
            assert "All 4 rows were created" in error_msg
            # and sample_4's attributes must never have been attempted
            assert mock_update.call_count == 3

    @pytest.mark.asyncio
    async def test_upload_entities_failure_on_first_entity_reports_rows_created(
        self, enable_writes
    ):
        """When the very first PATCH fails, the rows still exist - step 1
        created every row in the batch before any PATCH ran. Saying "nothing
        was written" would tell an agent the table is untouched when it isn't,
        so rows-created and attributes-written are reported separately."""
        from fastmcp.exceptions import ToolError

        bad = MagicMock()
        bad.status_code = 400
        bad.text = "boom"

        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()),
            patch("terra_mcp.server.fapi.update_entity", return_value=bad),
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[
                        {"name": "sample_1", "entityType": "sample", "attributes": {"a": "1"}}
                    ],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "All 1 rows were created" in error_msg
            assert "No attributes were written yet" in error_msg

    @pytest.mark.asyncio
    async def test_upload_entities_empty_attributes_only_precreates(self, enable_writes):
        """An entity with no attributes must not send an empty PATCH - Rawls
        rejects that with "No operations provided" - the loadfile import alone
        is enough to create the row."""
        with (
            patch("terra_mcp.server.fapi.upload_entities", return_value=self._ok()) as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            result = await terra_server.upload_entities(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                entity_data=[{"name": "bare_pair", "entityType": "pair", "attributes": {}}],
                ctx=AsyncMock(),
            )

            assert result["success"] is True
            mock_create.assert_called_once_with(
                "test-ns", "test-ws", "entity:pair_id\nbare_pair", model="flexible"
            )
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_name", ["with\ttab", "with\nnewline", "with\rcarriage"])
    async def test_upload_entities_rejects_tsv_breaking_names(self, enable_writes, bad_name):
        """Names are joined into a multi-row loadfile, so a tab or newline in
        one would inject extra columns or rows - a newline silently creates
        unintended extra entities (verified against a live workspace)."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.upload_entities") as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[
                        {"name": bad_name, "entityType": "pair", "attributes": {"a": "b"}}
                    ],
                    ctx=AsyncMock(),
                )

            assert "not allowed" in str(exc_info.value)
            # rejected during validation, before touching the API
            mock_create.assert_not_called()
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "entity",
        [
            {"name": "", "entityType": "pair", "attributes": {"a": "b"}},
            {"name": "   ", "entityType": "pair", "attributes": {"a": "b"}},
            {"name": "ok", "entityType": "", "attributes": {"a": "b"}},
            {"name": 123, "entityType": "pair", "attributes": {"a": "b"}},
        ],
    )
    async def test_upload_entities_rejects_blank_or_non_string_ids(self, enable_writes, entity):
        """Empty/blank/non-string name or entityType must be rejected up front."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.upload_entities") as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[entity],
                    ctx=AsyncMock(),
                )

            assert "non-empty string" in str(exc_info.value)
            mock_create.assert_not_called()
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_upload_entities_rejects_non_dict_attributes(self, enable_writes):
        """A non-dict 'attributes' must give a clear error, not an
        AttributeError swallowed by the generic handler."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.upload_entities") as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[
                        {"name": "sample_1", "entityType": "sample", "attributes": ["oops"]}
                    ],
                    ctx=AsyncMock(),
                )

            error_msg = str(exc_info.value)
            assert "attributes" in error_msg
            assert "dictionary" in error_msg
            mock_create.assert_not_called()
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_upload_entities_empty_data(self, enable_writes):
        """Test handling of empty entity data"""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.upload_entities") as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[],
                    ctx=AsyncMock(),
                )

            assert "cannot be empty" in str(exc_info.value)
            mock_create.assert_not_called()
            mock_update.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "invalid_entity,missing_field",
        [
            ({"name": "sample_1", "attributes": {"sample_id": "S001"}}, "entityType"),
            ({"entityType": "sample", "attributes": {"sample_id": "S001"}}, "name"),
            ({"name": "sample_1", "entityType": "sample"}, "attributes"),
        ],
    )
    async def test_upload_entities_missing_required_field(
        self, enable_writes, invalid_entity, missing_field
    ):
        """Each of name/entityType/attributes is required, and the error must
        name which field is missing."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.upload_entities") as mock_create,
            patch("terra_mcp.server.fapi.update_entity") as mock_update,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.upload_entities(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=[invalid_entity],
                    ctx=AsyncMock(),
                )

            assert missing_field in str(exc_info.value)
            mock_create.assert_not_called()
            mock_update.assert_not_called()


class TestUpdateWorkspaceAttributes:
    """Test update_workspace_attributes, the writer for the Workspace Data table.

    Workspace Data rows are workspace attributes, not entities, so
    upload_entities cannot reach them. Terra stores a row's Description column
    as a separate attribute named `__DESCRIPTION__<key>` (seen on live
    workspaces), and keeps its own metadata in `description` (the dashboard) and
    in prefixed attributes such as `tag:tags` and `system:columnSettings`.

    The tool reads the current attributes first, so it can report previous
    values, skip no-ops and tidy up a removed key's description. These tests
    assert on the operations sent to FISS, not only on the mock's return value.
    """

    CURRENT = {
        "description": "# Dashboard\n\nSome markdown.",
        "tag:tags": {"itemsType": "AttributeValue", "items": ["malaria"]},
        "system:columnSettings": {"tables": {}},
        "ref_fasta": "gs://bucket/old.fasta",
        "__DESCRIPTION__ref_fasta": "Reference genome",
        "threads": 4,
        "intervals": {"itemsType": "AttributeValue", "items": ["chr1", "chr2"]},
        "old_key": "stale",
    }

    @staticmethod
    def _response(status_code, payload=None, text=""):
        response = MagicMock()
        response.status_code = status_code
        response.json.return_value = payload
        response.text = text
        return response

    @staticmethod
    def _set(name, value):
        return {"op": "AddUpdateAttribute", "attributeName": name, "addUpdateAttribute": value}

    @staticmethod
    def _rem(name):
        return {"op": "RemoveAttribute", "attributeName": name}

    async def _run(self, updates, read_response=None, write_response=None, **kwargs):
        """Run the tool against CURRENT; return (result, ops sent or None, mocks)."""
        import copy

        if read_response is None:
            read_response = self._response(
                200, {"workspace": {"attributes": copy.deepcopy(self.CURRENT)}}
            )
        if write_response is None:
            write_response = self._response(200, {})
        with (
            patch("terra_mcp.server.fapi.get_workspace", return_value=read_response) as mock_get,
            patch(
                "terra_mcp.server.fapi.update_workspace_attributes", return_value=write_response
            ) as mock_patch,
        ):
            result = await terra_server.update_workspace_attributes(
                workspace_namespace="test-ns",
                workspace_name="test-ws",
                updates=updates,
                ctx=AsyncMock(),
                **kwargs,
            )
        ops = mock_patch.call_args.kwargs["attrs"] if mock_patch.called else None
        return result, ops, (mock_get, mock_patch)

    async def _refused(self, updates, **kwargs):
        """Run the tool expecting a ToolError before any FISS call; return the message."""
        from fastmcp.exceptions import ToolError

        with (
            patch("terra_mcp.server.fapi.get_workspace") as mock_get,
            patch("terra_mcp.server.fapi.update_workspace_attributes") as mock_patch,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.update_workspace_attributes(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    updates=updates,
                    ctx=AsyncMock(),
                    **kwargs,
                )
        mock_get.assert_not_called()
        mock_patch.assert_not_called()
        return str(exc_info.value)

    @pytest.mark.asyncio
    async def test_reads_attributes_then_sends_one_set_op_per_key(self, enable_writes):
        """Existing keys are updated, new ones added, and previous values reported."""
        result, ops, (mock_get, mock_patch) = await self._run(
            {"ref_fasta": "gs://bucket/new.fasta", "new_key": "hello"}
        )

        mock_get.assert_called_once_with("test-ns", "test-ws", fields="workspace.attributes")
        assert mock_patch.call_args.args == ("test-ns", "test-ws")
        assert ops == [
            self._set("ref_fasta", "gs://bucket/new.fasta"),
            self._set("new_key", "hello"),
        ]
        assert result["workspace"] == "test-ns/test-ws"
        assert result["changes"] == {
            "ref_fasta": {
                "action": "updated",
                "previous": "gs://bucket/old.fasta",
                "value": "gs://bucket/new.fasta",
            },
            "new_key": {"action": "added", "value": "hello"},
        }

    @pytest.mark.asyncio
    async def test_calls_match_the_real_fiss_signatures(self, enable_writes):
        """A MagicMock accepts any arguments; bind them to FISS's real signatures.

        Two write tools shipped with arguments that did not fit the FISS call
        (issues #20 and #22) because their tests never checked this.
        """
        import inspect

        from firecloud import api as real_fapi

        get_sig = inspect.signature(real_fapi.get_workspace)
        patch_sig = inspect.signature(real_fapi.update_workspace_attributes)

        _, _, (mock_get, mock_patch) = await self._run({"new_key": "hello"})

        bound_get = get_sig.bind(*mock_get.call_args.args, **mock_get.call_args.kwargs)
        assert bound_get.arguments["namespace"] == "test-ns"
        assert bound_get.arguments["workspace"] == "test-ws"
        assert bound_get.arguments["fields"] == "workspace.attributes"

        bound_patch = patch_sig.bind(*mock_patch.call_args.args, **mock_patch.call_args.kwargs)
        assert bound_patch.arguments["namespace"] == "test-ns"
        assert bound_patch.arguments["workspace"] == "test-ws"
        assert bound_patch.arguments["attrs"] == [self._set("new_key", "hello")]

    @pytest.mark.asyncio
    async def test_null_removes_the_key_and_its_description(self, enable_writes):
        """Deleting a row deletes its Description too, as Terra's table shows them as one."""
        result, ops, _ = await self._run({"ref_fasta": None})

        assert ops == [self._rem("ref_fasta"), self._rem("__DESCRIPTION__ref_fasta")]
        assert result["changes"] == {
            "ref_fasta": {"action": "removed", "previous": "gs://bucket/old.fasta"}
        }
        assert result["description_changes"] == {
            "ref_fasta": {"action": "removed", "previous": "Reference genome"}
        }

    @pytest.mark.asyncio
    async def test_removing_a_key_without_a_description_sends_only_its_removal(self, enable_writes):
        result, ops, _ = await self._run({"old_key": None})

        assert ops == [self._rem("old_key")]
        assert result["changes"] == {"old_key": {"action": "removed", "previous": "stale"}}
        assert result.get("description_changes", {}) == {}

    @pytest.mark.asyncio
    async def test_removing_an_absent_key_sends_nothing(self, enable_writes):
        """With nothing to change, the tool does not write at all."""
        result, ops, (_, mock_patch) = await self._run({"ghost": None})

        mock_patch.assert_not_called()
        assert ops is None
        assert result["changes"] == {"ghost": {"action": "not_present"}}
        assert "nothing" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_unchanged_value_is_not_resent(self, enable_writes):
        result, ops, _ = await self._run({"threads": 4, "new_key": 1})

        assert ops == [self._set("new_key", 1)]
        assert result["changes"]["threads"] == {"action": "unchanged", "previous": 4, "value": 4}

    @pytest.mark.asyncio
    async def test_plain_list_becomes_a_typed_value_list(self, enable_writes):
        """Terra stores and returns lists typed; send them the same way."""
        result, ops, _ = await self._run({"intervals": ["chr1", "chr2", "chr3"]})

        typed = {"itemsType": "AttributeValue", "items": ["chr1", "chr2", "chr3"]}
        assert ops == [self._set("intervals", typed)]
        assert result["changes"]["intervals"]["action"] == "updated"
        assert result["changes"]["intervals"]["value"] == typed

    @pytest.mark.asyncio
    async def test_plain_list_equal_to_the_stored_one_is_unchanged(self, enable_writes):
        """The comparison is made after typing, so a plain list can match a typed one."""
        result, ops, (_, mock_patch) = await self._run({"intervals": ["chr1", "chr2"]})

        mock_patch.assert_not_called()
        assert result["changes"]["intervals"]["action"] == "unchanged"

    @pytest.mark.asyncio
    async def test_empty_list_becomes_an_empty_value_list(self, enable_writes):
        _, ops, _ = await self._run({"intervals": []})

        assert ops == [self._set("intervals", {"itemsType": "AttributeValue", "items": []})]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "value",
        [
            {"entityType": "sample", "entityName": "S1"},
            # Rawls reads any object with both keys as a reference (verified live).
            {"entityType": "sample", "entityName": "S1", "extra": 1},
            {
                "itemsType": "EntityReference",
                "items": [{"entityType": "sample", "entityName": "S1"}],
            },
            {"itemsType": "EntityReference", "items": []},
            [
                {"entityType": "sample", "entityName": "S1"},
                {"entityType": "sample", "entityName": "S2"},
            ],
        ],
    )
    async def test_entity_references_are_refused(self, enable_writes, value):
        """Terra answers these with 400 "Workspace attributes cannot reference entities".

        Verified live for a single reference and a typed reference list. A plain
        list of references is refused too: Terra would store it as a JSON array
        of objects, which is not the reference list it looks like.
        """
        message = await self._refused({"ref_fasta": "gs://bucket/new.fasta", "controls": value})

        assert "controls" in message
        assert "cannot reference entities" in message
        assert "ref_fasta" not in message

    @pytest.mark.asyncio
    async def test_reference_shaped_objects_inside_json_are_stored_as_json(self, enable_writes):
        """Terra stores these as raw JSON (verified live), so they are not refused."""
        ref = {"entityType": "sample", "entityName": "S1"}
        updates = {"nested": {"control": ref}, "mixed": [ref, "x"]}
        _, ops, _ = await self._run(updates)

        assert ops == [self._set(name, value) for name, value in updates.items()]

    @pytest.mark.asyncio
    async def test_other_values_pass_through_unchanged(self, enable_writes):
        """Typed value lists, raw JSON objects and scalars go to Terra as given."""
        updates = {
            "typed": {"itemsType": "AttributeValue", "items": [1, 2]},
            "raw_json": {"any": {"nested": ["thing"]}},
            "flag": True,
            "ratio": 0.25,
        }
        _, ops, _ = await self._run(updates)

        assert ops == [self._set(name, value) for name, value in updates.items()]

    @pytest.mark.asyncio
    async def test_caller_updates_are_not_mutated(self, enable_writes):
        import copy

        updates = {"intervals": ["chr9"], "ref_fasta": None}
        descriptions = {"intervals": "Contigs to call"}
        before = copy.deepcopy((updates, descriptions))

        await self._run(updates, descriptions=descriptions)

        assert (updates, descriptions) == before

    @pytest.mark.asyncio
    async def test_descriptions_for_a_new_key_and_an_existing_key(self, enable_writes):
        result, ops, _ = await self._run(
            {"new_key": "v"},
            descriptions={"new_key": "What it is", "threads": "CPU count"},
        )

        assert ops == [
            self._set("new_key", "v"),
            self._set("__DESCRIPTION__new_key", "What it is"),
            self._set("__DESCRIPTION__threads", "CPU count"),
        ]
        assert result["description_changes"] == {
            "new_key": {"action": "added", "value": "What it is"},
            "threads": {"action": "added", "value": "CPU count"},
        }

    @pytest.mark.asyncio
    async def test_description_update_and_removal(self, enable_writes):
        result, ops, _ = await self._run({}, descriptions={"ref_fasta": "GRCh38"})
        assert ops == [self._set("__DESCRIPTION__ref_fasta", "GRCh38")]
        assert result["description_changes"]["ref_fasta"] == {
            "action": "updated",
            "previous": "Reference genome",
            "value": "GRCh38",
        }

        result, ops, _ = await self._run({}, descriptions={"ref_fasta": None})
        assert ops == [self._rem("__DESCRIPTION__ref_fasta")]
        assert result["description_changes"]["ref_fasta"] == {
            "action": "removed",
            "previous": "Reference genome",
        }

    @pytest.mark.asyncio
    async def test_description_for_a_missing_key_is_refused_before_writing(self, enable_writes):
        """A description with no row to describe would be invisible in Terra."""
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError) as exc_info:
            await self._run({}, descriptions={"ghost": "Orphan"})

        message = str(exc_info.value)
        assert "ghost" in message
        assert "updates" in message

    @pytest.mark.asyncio
    async def test_description_for_a_missing_key_never_writes(self, enable_writes):
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace",
                return_value=self._response(200, {"workspace": {"attributes": {}}}),
            ),
            patch("terra_mcp.server.fapi.update_workspace_attributes") as mock_patch,
        ):
            with pytest.raises(ToolError):
                await terra_server.update_workspace_attributes(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    updates={},
                    descriptions={"ghost": "Orphan"},
                    ctx=AsyncMock(),
                )
        mock_patch.assert_not_called()

    @pytest.mark.asyncio
    async def test_description_for_a_key_removed_in_the_same_call_is_refused(self, enable_writes):
        message = await self._refused({"ref_fasta": None}, descriptions={"ref_fasta": "x"})
        assert "ref_fasta" in message

    @pytest.mark.asyncio
    async def test_non_string_description_is_refused(self, enable_writes):
        message = await self._refused({}, descriptions={"threads": 5})
        assert "threads" in message

    @pytest.mark.asyncio
    async def test_description_prefixed_keys_in_updates_are_refused(self, enable_writes):
        """Descriptions go through `descriptions`, so removal can tidy them up."""
        message = await self._refused({"__DESCRIPTION__threads": "CPU count"})
        assert "descriptions" in message

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "name", ["description", "tag:tags", "system:columnSettings", "library:datasetName"]
    )
    async def test_reserved_names_are_refused_by_default(self, enable_writes, name):
        message = await self._refused({name: "x"})
        assert name in message
        assert "allow_reserved" in message

    @pytest.mark.asyncio
    @pytest.mark.parametrize("allow_reserved", [False, True])
    @pytest.mark.parametrize("name", ["tag:tags", "description", "system:columnSettings"])
    async def test_reserved_names_cannot_be_described(self, enable_writes, name, allow_reserved):
        """They are not Workspace Data rows, so there is no Description column to set.

        allow_reserved does not change that: it would write an attribute such as
        `__DESCRIPTION__tag:tags`, which nothing reads.
        """
        message = await self._refused({}, descriptions={name: "x"}, allow_reserved=allow_reserved)
        assert name in message
        assert "allow_reserved" not in message

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", ["CPU count", None])
    async def test_description_prefixed_keys_in_descriptions_are_refused(self, enable_writes, text):
        """`descriptions` is keyed by the row's own name; the prefix would be doubled."""
        message = await self._refused({}, descriptions={"__DESCRIPTION__threads": text})
        assert "'threads'" in message

    @pytest.mark.asyncio
    async def test_reserved_names_are_allowed_with_the_flag(self, enable_writes):
        result, ops, _ = await self._run({"tag:tags": ["malaria", "wgs"]}, allow_reserved=True)

        typed = {"itemsType": "AttributeValue", "items": ["malaria", "wgs"]}
        assert ops == [self._set("tag:tags", typed)]
        assert result["changes"]["tag:tags"]["previous"] == self.CURRENT["tag:tags"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["updates", "descriptions"])
    async def test_default_namespace_prefix_is_refused_with_the_plain_name(
        self, enable_writes, field
    ):
        """Terra reports `default:foo` as `foo`, so the prefixed name would miss it.

        Removing `default:ref_fasta` would find no such key, report it absent
        and skip the write, so the prefix is refused rather than half-supported.
        """
        if field == "updates":
            message = await self._refused({"default:ref_fasta": None})
        else:
            message = await self._refused({}, descriptions={"default:ref_fasta": "x"})
        assert "'ref_fasta'" in message

    @pytest.mark.asyncio
    async def test_removal_with_an_explicit_null_description_sends_one_removal(self, enable_writes):
        """Asking for the description's removal as well must not send it twice."""
        result, ops, _ = await self._run({"ref_fasta": None}, descriptions={"ref_fasta": None})

        assert ops == [self._rem("ref_fasta"), self._rem("__DESCRIPTION__ref_fasta")]
        assert result["description_changes"] == {
            "ref_fasta": {"action": "removed", "previous": "Reference genome"}
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored, requested", [(1, True), (0, False), (True, 1)])
    async def test_booleans_and_numbers_are_different_values(
        self, enable_writes, stored, requested
    ):
        """Python says True == 1; Terra stores them as different types."""
        result, ops, _ = await self._run(
            {"flag": requested},
            read_response=self._response(200, {"workspace": {"attributes": {"flag": stored}}}),
        )

        assert ops == [self._set("flag", requested)]
        assert result["changes"]["flag"]["action"] == "updated"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stored, requested",
        [
            (3, 3.0),
            (3.0, 3),
            (100000000000000000000, 1e20),
            ({"itemsType": "AttributeValue", "items": [3, 1.5]}, [3.0, 1.5]),
            ({"a": [1, {"b": 2}]}, {"a": [1.0, {"b": 2.0}]}),
        ],
    )
    async def test_equal_numbers_are_unchanged_whatever_their_type(
        self, enable_writes, stored, requested
    ):
        """Terra stores 3.0 as 3 (verified live), so resending it would change nothing."""
        result, ops, _ = await self._run(
            {"n": requested},
            read_response=self._response(200, {"workspace": {"attributes": {"n": stored}}}),
        )

        assert ops is None
        assert result["changes"]["n"]["action"] == "unchanged"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored, requested", [(3, 3.5), (3, "3"), (1, 1.0000001), (1.0, True)])
    async def test_different_numbers_are_still_updated(self, enable_writes, stored, requested):
        result, ops, _ = await self._run(
            {"n": requested},
            read_response=self._response(200, {"workspace": {"attributes": {"n": stored}}}),
        )

        assert ops == [self._set("n", requested)]
        assert result["changes"]["n"]["action"] == "updated"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "updates, descriptions",
        [({}, None), ({}, {})],
    )
    async def test_empty_request_is_refused(self, enable_writes, updates, descriptions):
        await self._refused(updates, descriptions=descriptions)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_name", ["", "   ", 5])
    async def test_invalid_key_names_are_refused(self, enable_writes, bad_name):
        await self._refused({bad_name: "x"})

    @pytest.mark.asyncio
    async def test_non_dict_updates_are_refused(self, enable_writes):
        await self._refused([("ref_fasta", "x")])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status, expected",
        [(404, "not found"), (403, "Access denied")],
    )
    async def test_read_failure_stops_before_writing(self, enable_writes, status, expected):
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError) as exc_info:
            await self._run(
                {"new_key": "x"}, read_response=self._response(status, {"message": "nope"})
            )

        assert expected in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_read_failure_never_writes(self, enable_writes):
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace",
                return_value=self._response(500, {"message": "Rawls is down"}),
            ),
            patch("terra_mcp.server.fapi.update_workspace_attributes") as mock_patch,
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.update_workspace_attributes(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    updates={"new_key": "x"},
                    ctx=AsyncMock(),
                )
        mock_patch.assert_not_called()
        assert "Rawls is down" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_write_403_explains_access_and_locking(self, enable_writes):
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError) as exc_info:
            await self._run(
                {"new_key": "x"},
                write_response=self._response(403, {"message": "Workspace is locked"}),
            )

        message = str(exc_info.value)
        assert "WRITER" in message
        assert "locked" in message
        assert "Workspace is locked" in message

    @pytest.mark.asyncio
    async def test_write_rejection_carries_terras_message(self, enable_writes):
        from fastmcp.exceptions import ToolError

        with pytest.raises(ToolError) as exc_info:
            await self._run(
                {"new_key": "x"},
                write_response=self._response(400, {"message": "Invalid attribute name"}),
            )

        message = str(exc_info.value)
        assert "HTTP 400" in message
        assert "Invalid attribute name" in message
        assert "get_workspace_metadata" in message

    # Terra's front API decodes the workspace name and forwards it to Rawls
    # without re-encoding it, so this PATCH fails for a name with a space
    # (seen live: HTTP 500, source FireCloud). The name encoded twice arrives
    # at Rawls encoded once, which works (also verified live).
    ILLEGAL_URI = {
        "causes": [],
        "message": (
            "Illegal URI reference: Invalid input ' ', expected '/', 'EOI', '#', '?' or "
            "pchar (line 1, column 89): https://rawls.example/api/workspaces/test-ns/my ws"
        ),
        "source": "FireCloud",
        "stackTrace": [],
    }

    async def _write(self, workspace_name, write_responses):
        """Run one update against `workspace_name`; return (result or error, PATCH calls)."""
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace",
                return_value=self._response(200, {"workspace": {"attributes": {}}}),
            ) as mock_get,
            patch(
                "terra_mcp.server.fapi.update_workspace_attributes", side_effect=write_responses
            ) as mock_patch,
        ):
            try:
                outcome = await terra_server.update_workspace_attributes(
                    workspace_namespace="test-ns",
                    workspace_name=workspace_name,
                    updates={"new_key": "x"},
                    ctx=AsyncMock(),
                )
            except ToolError as e:
                outcome = e
        # The read is unaffected by the bug and always takes the plain name.
        assert mock_get.call_args.args == ("test-ns", workspace_name)
        return outcome, mock_patch.call_args_list

    @pytest.mark.asyncio
    async def test_name_with_a_space_is_retried_double_encoded(self, enable_writes):
        outcome, calls = await self._write(
            "my dev ws",
            [self._response(500, self.ILLEGAL_URI), self._response(200, {})],
        )

        assert [call.args for call in calls] == [
            ("test-ns", "my dev ws"),
            ("test-ns", "my%2520dev%2520ws"),
        ]
        # Both attempts carry the same operations.
        assert calls[0].kwargs == calls[1].kwargs == {"attrs": [self._set("new_key", "x")]}
        assert outcome["changes"] == {"new_key": {"action": "added", "value": "x"}}
        assert outcome["workspace"] == "test-ns/my dev ws"

    @pytest.mark.asyncio
    async def test_name_with_a_space_that_works_first_time_is_not_retried(self, enable_writes):
        """If Terra fixes its side, the plain name succeeds and nothing else is sent."""
        outcome, calls = await self._write("my dev ws", [self._response(200, {})])

        assert [call.args for call in calls] == [("test-ns", "my dev ws")]
        assert outcome["changes"]["new_key"]["action"] == "added"

    @pytest.mark.asyncio
    async def test_plain_name_is_not_retried(self, enable_writes):
        """Encoding leaves such a name as it is, so a retry would repeat the request."""
        outcome, calls = await self._write("test-ws", [self._response(500, self.ILLEGAL_URI)])

        assert len(calls) == 1
        assert "HTTP 500" in str(outcome)

    @pytest.mark.asyncio
    async def test_other_500_is_not_retried(self, enable_writes):
        outcome, calls = await self._write(
            "my dev ws", [self._response(500, {"message": "Internal server error"})]
        )

        assert len(calls) == 1
        assert "Internal server error" in str(outcome)

    @pytest.mark.asyncio
    async def test_failed_retry_reports_the_retrys_answer(self, enable_writes):
        outcome, calls = await self._write(
            "my dev ws",
            [
                self._response(500, self.ILLEGAL_URI),
                self._response(403, {"message": "Workspace is locked"}),
            ],
        )

        assert len(calls) == 2
        assert "Workspace is locked" in str(outcome)

    @pytest.mark.asyncio
    async def test_retry_call_matches_the_real_fiss_signature(self, enable_writes):
        import inspect

        from firecloud import api as real_fapi

        _, calls = await self._write(
            "my dev ws", [self._response(500, self.ILLEGAL_URI), self._response(200, {})]
        )

        assert len(calls) == 2
        for call in calls:
            inspect.signature(real_fapi.update_workspace_attributes).bind(*call.args, **call.kwargs)

    @pytest.mark.asyncio
    async def test_unexpected_exception_is_reported_with_its_cause(self, enable_writes):
        from fastmcp.exceptions import ToolError

        with (
            patch(
                "terra_mcp.server.fapi.get_workspace",
                return_value=self._response(200, {"workspace": {"attributes": {}}}),
            ),
            patch(
                "terra_mcp.server.fapi.update_workspace_attributes",
                side_effect=RuntimeError("boom"),
            ),
        ):
            with pytest.raises(ToolError) as exc_info:
                await terra_server.update_workspace_attributes(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    updates={"new_key": "x"},
                    ctx=AsyncMock(),
                )

        assert "Underlying error: RuntimeError: boom" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_success_message_counts_the_changes(self, enable_writes):
        result, _, _ = await self._run(
            {"ref_fasta": "gs://bucket/new.fasta", "new_key": "x", "old_key": None}
        )

        message = result["message"]
        assert "1 added" in message
        assert "1 updated" in message
        assert "1 removed" in message


class TestReadOnlyMode:
    """Test read-only mode safety feature"""

    @pytest.mark.asyncio
    async def test_update_method_config_blocked_in_readonly_mode(self):
        """Test that update_method_config is blocked in read-only mode"""
        from fastmcp.exceptions import ToolError

        import terra_mcp.server as server_module

        # Save original value
        original_allow_writes = server_module.ALLOW_WRITES

        try:
            # Set read-only mode
            server_module.ALLOW_WRITES = False

            update_method_config_fn = terra_server.update_method_config
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await update_method_config_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="config-ns",
                    config_name="config-name",
                    updates={"methodRepoMethod": {"methodVersion": 5}},
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "read-only mode" in error_msg
            assert "--allow-writes" in error_msg

        finally:
            # Restore original value
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_copy_method_config_blocked_in_readonly_mode(self):
        """Test that copy_method_config is blocked in read-only mode"""
        from fastmcp.exceptions import ToolError

        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            server_module.ALLOW_WRITES = False

            copy_method_config_fn = terra_server.copy_method_config
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await copy_method_config_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    from_config_namespace="config-ns",
                    from_config_name="config-name",
                    to_config_namespace="new-ns",
                    to_config_name="new-name",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "read-only mode" in error_msg
            assert "--allow-writes" in error_msg

        finally:
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_submit_workflow_blocked_in_readonly_mode(self):
        """Test that submit_workflow is blocked in read-only mode"""
        from fastmcp.exceptions import ToolError

        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            server_module.ALLOW_WRITES = False

            submit_workflow_fn = terra_server.submit_workflow
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await submit_workflow_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="config-ns",
                    config_name="config-name",
                    entity_type="sample",
                    entity_name="sample_1",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "read-only mode" in error_msg
            assert "--allow-writes" in error_msg

        finally:
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_abort_submission_blocked_in_readonly_mode(self):
        """Test that abort_submission is blocked in read-only mode"""
        from fastmcp.exceptions import ToolError

        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            server_module.ALLOW_WRITES = False

            abort_submission_fn = terra_server.abort_submission
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await abort_submission_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "read-only mode" in error_msg
            assert "--allow-writes" in error_msg

        finally:
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_upload_entities_blocked_in_readonly_mode(self):
        """Test that upload_entities is blocked in read-only mode"""
        from fastmcp.exceptions import ToolError

        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            server_module.ALLOW_WRITES = False

            upload_entities_fn = terra_server.upload_entities
            ctx = AsyncMock()

            entity_data = [
                {
                    "name": "sample_1",
                    "entityType": "sample",
                    "attributes": {"sample_id": "S001"},
                }
            ]

            with pytest.raises(ToolError) as exc_info:
                await upload_entities_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    entity_data=entity_data,
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "read-only mode" in error_msg
            assert "--allow-writes" in error_msg

        finally:
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_update_workspace_attributes_blocked_in_readonly_mode(self):
        """Blocked before any FISS call, including the read that precedes the write."""
        from fastmcp.exceptions import ToolError

        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            server_module.ALLOW_WRITES = False

            with (
                patch("terra_mcp.server.fapi.get_workspace") as mock_get,
                patch("terra_mcp.server.fapi.update_workspace_attributes") as mock_patch,
            ):
                with pytest.raises(ToolError) as exc_info:
                    await terra_server.update_workspace_attributes(
                        workspace_namespace="test-ns",
                        workspace_name="test-ws",
                        updates={"ref_fasta": "gs://bucket/ref.fasta"},
                        ctx=AsyncMock(),
                    )

            error_msg = str(exc_info.value)
            assert "read-only mode" in error_msg
            assert "--allow-writes" in error_msg
            mock_get.assert_not_called()
            mock_patch.assert_not_called()

        finally:
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_write_tools_allowed_when_writes_enabled(self):
        """Test that write tools work when ALLOW_WRITES is True"""
        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            # Enable writes
            server_module.ALLOW_WRITES = True

            # Test update_method_config passes the write check
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "namespace": "config-ns",
                "name": "config-name",
                "methodRepoMethod": {"methodVersion": 5},
            }

            # The tool reads the current config before writing, so mock both calls.
            with (
                patch("terra_mcp.server.fapi.get_workspace_config", return_value=mock_response),
                patch("terra_mcp.server.fapi.update_workspace_config", return_value=mock_response),
            ):
                update_method_config_fn = terra_server.update_method_config
                ctx = AsyncMock()

                result = await update_method_config_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    config_namespace="config-ns",
                    config_name="config-name",
                    updates={"methodRepoMethod": {"methodVersion": 5}},
                    ctx=ctx,
                )

                # Should succeed without ToolError
                assert result["namespace"] == "config-ns"
                assert result["name"] == "config-name"

        finally:
            server_module.ALLOW_WRITES = original_allow_writes

    @pytest.mark.asyncio
    async def test_read_tools_always_work(self):
        """Test that read-only tools work regardless of ALLOW_WRITES setting"""
        import terra_mcp.server as server_module

        original_allow_writes = server_module.ALLOW_WRITES

        try:
            # Test with writes disabled
            server_module.ALLOW_WRITES = False

            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = [
                {
                    "workspace": {
                        "namespace": "test-ns",
                        "name": "test-ws",
                        "createdBy": "user@example.com",
                        "createdDate": "2024-01-01T00:00:00Z",
                    }
                }
            ]

            with patch("terra_mcp.server.fapi.list_workspaces", return_value=mock_response):
                list_workspaces_fn = terra_server.list_workspaces
                ctx = AsyncMock()

                result = await list_workspaces_fn(ctx)

                # Should succeed even with writes disabled
                assert result["count"] == 1
                assert result["workspaces"][0]["namespace"] == "test-ns"

        finally:
            server_module.ALLOW_WRITES = original_allow_writes


# ===== Tests for get_batch_job_status Tool =====


class TestBatchHelperFunctions:
    """Test helper functions for Batch API integration"""

    def test_extract_batch_job_id_success(self):
        """Test extraction of job ID from execution metadata"""
        from terra_mcp.server import _extract_batch_job_id

        execution = {
            "jobId": "projects/my-project/locations/us-central1/jobs/job-abc123",
            "executionStatus": "Failed",
        }

        result = _extract_batch_job_id(execution)
        assert result == "projects/my-project/locations/us-central1/jobs/job-abc123"

    def test_extract_batch_job_id_not_found(self):
        """Test handling when job ID is not present"""
        from terra_mcp.server import _extract_batch_job_id

        execution = {
            "executionStatus": "Failed",
            "backendStatus": "Unknown",
        }

        result = _extract_batch_job_id(execution)
        assert result is None

    def test_detect_batch_issues_docker_pull_failure(self):
        """Test detection of Docker pull failures"""
        from terra_mcp.server import _detect_batch_issues

        status_events = [
            {
                "time": "2024-01-01T10:00:00Z",
                "type": "TASK_FAILED",
                "description": "Failed to pull image 'gcr.io/my-project/my-image:v1': image not found",
            }
        ]

        issues = _detect_batch_issues(status_events)
        assert len(issues) == 1
        assert issues[0]["issue_type"] == "docker_pull_failure"
        assert issues[0]["severity"] == "error"
        assert "image name" in issues[0]["suggestion"].lower()

    def test_detect_batch_issues_preemption(self):
        """Test detection of VM preemption"""
        from terra_mcp.server import _detect_batch_issues

        status_events = [
            {
                "time": "2024-01-01T10:00:00Z",
                "type": "STATUS_CHANGED",
                "description": "VM was PREEMPTED before task completed",
            }
        ]

        issues = _detect_batch_issues(status_events)
        assert len(issues) == 1
        assert issues[0]["issue_type"] == "preemption"
        assert issues[0]["severity"] == "warning"

    def test_detect_batch_issues_oom_killed(self):
        """Test detection of OOM kills"""
        from terra_mcp.server import _detect_batch_issues

        status_events = [
            {
                "time": "2024-01-01T10:00:00Z",
                "type": "TASK_FAILED",
                "description": "Task exited with exit code 137",
            }
        ]

        issues = _detect_batch_issues(status_events)
        assert len(issues) == 1
        assert issues[0]["issue_type"] == "oom_killed"
        assert "memory" in issues[0]["suggestion"].lower()

    def test_detect_batch_issues_rate_limit(self):
        """Test detection of registry rate limits"""
        from terra_mcp.server import _detect_batch_issues

        status_events = [
            {
                "time": "2024-01-01T10:00:00Z",
                "type": "TASK_FAILED",
                "description": "Error 429: Too Many Requests when pulling image",
            }
        ]

        issues = _detect_batch_issues(status_events)
        assert len(issues) == 1
        assert issues[0]["issue_type"] == "docker_pull_rate_limit"

    def test_detect_batch_issues_multiple(self):
        """Test detection of multiple issues (should only report one per type)"""
        from terra_mcp.server import _detect_batch_issues

        status_events = [
            {
                "time": "2024-01-01T10:00:00Z",
                "type": "STATUS_CHANGED",
                "description": "VM was PREEMPTED",
            },
            {
                "time": "2024-01-01T10:01:00Z",
                "type": "STATUS_CHANGED",
                "description": "VM was PREEMPTED again",
            },
        ]

        issues = _detect_batch_issues(status_events)
        # Should only have one preemption issue, not two
        assert len(issues) == 1
        assert issues[0]["issue_type"] == "preemption"

    def test_detect_batch_issues_none(self):
        """Test when no issues are detected (successful job)"""
        from terra_mcp.server import _detect_batch_issues

        status_events = [
            {
                "time": "2024-01-01T10:00:00Z",
                "type": "STATUS_CHANGED",
                "description": "Job state changed to RUNNING",
            },
            {
                "time": "2024-01-01T10:05:00Z",
                "type": "STATUS_CHANGED",
                "description": "Job state changed to SUCCEEDED",
            },
        ]

        issues = _detect_batch_issues(status_events)
        assert len(issues) == 0


class TestGetBatchJobStatus:
    """Test get_batch_job_status tool"""

    @pytest.mark.asyncio
    async def test_get_batch_job_status_success(self):
        """Test successful Batch job status retrieval"""
        from unittest.mock import Mock

        from google.cloud import batch_v1

        # Mock FISS API response with Cromwell metadata
        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "status": "Failed",
            "calls": {
                "TestWorkflow.failing_task": [
                    {
                        "shardIndex": -1,
                        "attempt": 1,
                        "executionStatus": "Failed",
                        "jobId": "projects/test-project/locations/us-central1/jobs/job-abc123",
                    }
                ]
            },
        }

        # Mock Batch API response
        mock_batch_job = Mock(spec=batch_v1.Job)
        mock_batch_job.name = "projects/test-project/locations/us-central1/jobs/job-abc123"
        mock_batch_job.uid = "uid-xyz789"
        mock_batch_job.create_time = None
        mock_batch_job.update_time = None

        mock_status = Mock()
        mock_status.state = batch_v1.JobStatus.State.FAILED
        mock_status.run_duration = None
        mock_status.status_events = []
        mock_status.task_groups = {}
        mock_batch_job.status = mock_status

        # Mock allocation policy with machine type and boot disk
        mock_boot_disk = Mock()
        mock_boot_disk.size_gb = 50
        mock_instance_policy = Mock()
        mock_instance_policy.machine_type = "n1-standard-4"
        mock_instance_policy.boot_disk = mock_boot_disk
        mock_instance = Mock()
        mock_instance.policy = mock_instance_policy
        mock_instance.instance_template = None
        mock_allocation_policy = Mock()
        mock_allocation_policy.instances = [mock_instance]
        mock_batch_job.allocation_policy = mock_allocation_policy

        # Mock task groups with compute resources
        mock_compute_resource = Mock()
        mock_compute_resource.cpu_milli = 4000
        mock_compute_resource.memory_mib = 15360
        mock_task_spec = Mock()
        mock_task_spec.compute_resource = mock_compute_resource
        mock_task_spec.volumes = []
        mock_task_group = Mock()
        mock_task_group.task_spec = mock_task_spec
        mock_batch_job.task_groups = [mock_task_group]

        mock_batch_client = Mock()
        mock_batch_client.get_job.return_value = mock_batch_job

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                result = await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="failing_task",
                    ctx=ctx,
                )

                assert result["workflow_id"] == "wf-123"
                assert result["task_name"] == "TestWorkflow.failing_task"
                assert result["batch_job"]["status"] == "FAILED"
                assert result["batch_job"]["job_uid"] == "uid-xyz789"
                assert "cloud_logging_query" in result
                assert "gcloud logging read" in result["cloud_logging_query"]
                # Verify resources are returned
                resources = result["batch_job"]["resources"]
                assert resources["machine_type"] == "n1-standard-4"
                assert resources["cpu"] == 4
                assert resources["memory_mib"] == 15360
                assert resources["boot_disk_mib"] == 51200  # 50 GB * 1024

    @pytest.mark.asyncio
    async def test_get_batch_job_status_with_shard(self):
        """Test Batch status for specific shard in scattered task"""
        from unittest.mock import Mock

        from google.cloud import batch_v1

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "status": "Failed",
            "calls": {
                "TestWorkflow.scattered_task": [
                    {"shardIndex": 0, "attempt": 1, "jobId": "jobs/shard0"},
                    {"shardIndex": 1, "attempt": 1, "jobId": "jobs/shard1"},
                    {"shardIndex": 2, "attempt": 1, "jobId": "jobs/shard2"},
                ]
            },
        }

        mock_batch_job = Mock(spec=batch_v1.Job)
        mock_batch_job.name = "jobs/shard1"
        mock_batch_job.uid = "uid-shard1"
        mock_batch_job.create_time = None
        mock_batch_job.update_time = None
        mock_batch_job.allocation_policy = None
        mock_batch_job.task_groups = None
        mock_status = Mock()
        mock_status.state = batch_v1.JobStatus.State.SUCCEEDED
        mock_status.run_duration = None
        mock_status.status_events = []
        mock_status.task_groups = {}
        mock_batch_job.status = mock_status

        mock_batch_client = Mock()
        mock_batch_client.get_job.return_value = mock_batch_job

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                result = await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="scattered_task",
                    shard_index=1,
                    ctx=ctx,
                )

                assert result["shard_index"] == 1
                assert result["batch_job"]["job_uid"] == "uid-shard1"
                # Verify resources are present (with None values when not mocked)
                assert "resources" in result["batch_job"]

    @pytest.mark.asyncio
    async def test_get_batch_job_status_specific_attempt(self):
        """Test Batch status for specific attempt number"""
        from unittest.mock import Mock

        from google.cloud import batch_v1

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "status": "Succeeded",
            "calls": {
                "TestWorkflow.retried_task": [
                    {"shardIndex": -1, "attempt": 1, "jobId": "jobs/attempt1"},
                    {"shardIndex": -1, "attempt": 2, "jobId": "jobs/attempt2"},
                    {"shardIndex": -1, "attempt": 3, "jobId": "jobs/attempt3"},
                ]
            },
        }

        mock_batch_job = Mock(spec=batch_v1.Job)
        mock_batch_job.name = "jobs/attempt2"
        mock_batch_job.uid = "uid-attempt2"
        mock_batch_job.create_time = None
        mock_batch_job.update_time = None
        mock_batch_job.allocation_policy = None
        mock_batch_job.task_groups = None
        mock_status = Mock()
        mock_status.state = batch_v1.JobStatus.State.FAILED
        mock_status.run_duration = None
        mock_status.status_events = []
        mock_status.task_groups = {}
        mock_batch_job.status = mock_status

        mock_batch_client = Mock()
        mock_batch_client.get_job.return_value = mock_batch_job

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                result = await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="retried_task",
                    attempt=2,
                    ctx=ctx,
                )

                assert result["attempt"] == 2
                assert result["batch_job"]["job_uid"] == "uid-attempt2"

    @pytest.mark.asyncio
    async def test_get_batch_job_status_detects_issues(self):
        """Test that issues are detected from status events"""
        from unittest.mock import Mock

        from google.cloud import batch_v1

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "status": "Failed",
            "calls": {
                "TestWorkflow.failing_task": [
                    {"shardIndex": -1, "attempt": 1, "jobId": "jobs/test"}
                ]
            },
        }

        # Create a mock event with description
        mock_event = Mock()
        mock_event.event_time = None
        mock_event.type_ = "TASK_FAILED"
        mock_event.description = "Failed to pull image 'gcr.io/test/image': manifest unknown"

        mock_batch_job = Mock(spec=batch_v1.Job)
        mock_batch_job.name = "jobs/test"
        mock_batch_job.uid = "uid-test"
        mock_batch_job.create_time = None
        mock_batch_job.update_time = None
        mock_batch_job.allocation_policy = None
        mock_batch_job.task_groups = None
        mock_status = Mock()
        mock_status.state = batch_v1.JobStatus.State.FAILED
        mock_status.run_duration = None
        mock_status.status_events = [mock_event]
        mock_status.task_groups = {}
        mock_batch_job.status = mock_status

        mock_batch_client = Mock()
        mock_batch_client.get_job.return_value = mock_batch_job

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                result = await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="failing_task",
                    ctx=ctx,
                )

                assert len(result["detected_issues"]) == 1
                assert result["detected_issues"][0]["issue_type"] == "docker_pull_failure"
                assert "docker_pull_failure" in result["summary"]

    @pytest.mark.asyncio
    async def test_get_batch_job_status_workflow_not_found(self):
        """Test handling of non-existent workflow"""
        from fastmcp.exceptions import ToolError

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 404

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            tool_fn = terra_server.get_batch_job_status
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-nonexistent",
                    task_name="some_task",
                    ctx=ctx,
                )

            assert "not found" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_get_batch_job_status_task_not_found(self):
        """Test handling when task name doesn't exist"""
        from fastmcp.exceptions import ToolError

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "calls": {"TestWorkflow.real_task": [{"shardIndex": -1, "attempt": 1}]},
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            tool_fn = terra_server.get_batch_job_status
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="nonexistent_task",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "not found" in error_msg.lower()
            assert "real_task" in error_msg  # Should list available tasks

    @pytest.mark.asyncio
    async def test_get_batch_job_status_no_job_id(self):
        """Test handling when Batch job ID cannot be extracted from metadata"""
        from fastmcp.exceptions import ToolError

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "calls": {
                "TestWorkflow.task_without_jobid": [
                    {
                        "shardIndex": -1,
                        "attempt": 1,
                        "executionStatus": "Failed",
                        # No jobId field
                    }
                ]
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            tool_fn = terra_server.get_batch_job_status
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="task_without_jobid",
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "no batch job id" in error_msg.lower()

    @pytest.mark.asyncio
    async def test_get_batch_job_status_batch_api_permission_denied(self):
        """Test handling of Batch API permission errors"""
        from fastmcp.exceptions import ToolError

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "calls": {
                "TestWorkflow.task": [{"shardIndex": -1, "attempt": 1, "jobId": "jobs/test"}]
            },
        }

        mock_batch_client = MagicMock()
        mock_batch_client.get_job.side_effect = Exception("403 Permission denied")

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                with pytest.raises(ToolError) as exc_info:
                    await tool_fn(
                        workspace_namespace="test-ns",
                        workspace_name="test-ws",
                        submission_id="sub-123",
                        workflow_id="wf-123",
                        task_name="task",
                        ctx=ctx,
                    )

                assert "permission denied" in str(exc_info.value).lower()

    @pytest.mark.asyncio
    async def test_get_batch_job_status_batch_job_not_found(self):
        """Test handling when Batch job has been deleted"""
        from fastmcp.exceptions import ToolError

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "calls": {
                "TestWorkflow.task": [{"shardIndex": -1, "attempt": 1, "jobId": "jobs/deleted-job"}]
            },
        }

        mock_batch_client = MagicMock()
        mock_batch_client.get_job.side_effect = Exception("404 Not found")

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                with pytest.raises(ToolError) as exc_info:
                    await tool_fn(
                        workspace_namespace="test-ns",
                        workspace_name="test-ws",
                        submission_id="sub-123",
                        workflow_id="wf-123",
                        task_name="task",
                        ctx=ctx,
                    )

                error_msg = str(exc_info.value).lower()
                assert "not found" in error_msg
                assert "60 days" in error_msg  # Mention retention period

    @pytest.mark.asyncio
    async def test_get_batch_job_status_short_task_name(self):
        """Test that short task names are resolved correctly"""
        from unittest.mock import Mock

        from google.cloud import batch_v1

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "MyLongWorkflowName",
            "calls": {
                "MyLongWorkflowName.short_task": [
                    {"shardIndex": -1, "attempt": 1, "jobId": "jobs/test"}
                ]
            },
        }

        mock_batch_job = Mock(spec=batch_v1.Job)
        mock_batch_job.name = "jobs/test"
        mock_batch_job.uid = "uid-test"
        mock_batch_job.create_time = None
        mock_batch_job.update_time = None
        mock_batch_job.allocation_policy = None
        mock_batch_job.task_groups = None
        mock_status = Mock()
        mock_status.state = batch_v1.JobStatus.State.SUCCEEDED
        mock_status.run_duration = None
        mock_status.status_events = []
        mock_status.task_groups = {}
        mock_batch_job.status = mock_status

        mock_batch_client = Mock()
        mock_batch_client.get_job.return_value = mock_batch_job

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            with patch("terra_mcp.server._get_batch_client", return_value=mock_batch_client):
                tool_fn = terra_server.get_batch_job_status
                ctx = AsyncMock()

                # Use short name instead of fully qualified
                result = await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="short_task",  # Short name
                    ctx=ctx,
                )

                # Should resolve to fully qualified name
                assert result["task_name"] == "MyLongWorkflowName.short_task"

    @pytest.mark.asyncio
    async def test_get_batch_job_status_shard_not_found(self):
        """Test handling when specified shard doesn't exist"""
        from fastmcp.exceptions import ToolError

        mock_fiss_response = MagicMock()
        mock_fiss_response.status_code = 200
        mock_fiss_response.json.return_value = {
            "id": "wf-123",
            "workflowName": "TestWorkflow",
            "calls": {
                "TestWorkflow.task": [
                    {"shardIndex": 0, "attempt": 1, "jobId": "jobs/s0"},
                    {"shardIndex": 1, "attempt": 1, "jobId": "jobs/s1"},
                ]
            },
        }

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=mock_fiss_response):
            tool_fn = terra_server.get_batch_job_status
            ctx = AsyncMock()

            with pytest.raises(ToolError) as exc_info:
                await tool_fn(
                    workspace_namespace="test-ns",
                    workspace_name="test-ws",
                    submission_id="sub-123",
                    workflow_id="wf-123",
                    task_name="task",
                    shard_index=99,  # Non-existent shard
                    ctx=ctx,
                )

            error_msg = str(exc_info.value)
            assert "shard" in error_msg.lower()
            assert "0" in error_msg and "1" in error_msg  # Should list available shards


class TestSkills:
    """Test MCP Skills directory and SKILL.md files"""

    def test_skills_directory_exists(self):
        """Verify the skills directory exists"""
        from pathlib import Path

        skills_dir = Path(__file__).parent.parent / "src" / "terra_mcp" / "skills"
        assert skills_dir.exists(), f"Skills directory not found at {skills_dir}"
        assert skills_dir.is_dir(), f"{skills_dir} is not a directory"

    def test_all_expected_skills_exist(self):
        """Verify all expected skill directories are present"""
        from pathlib import Path

        skills_dir = Path(__file__).parent.parent / "src" / "terra_mcp" / "skills"

        expected_skills = [
            "debug-workflow-failure",
            "extract-workflow-data",
            "submit-workflow-safely",
            "navigate-subworkflows",
            "manage-context-size",
        ]

        for skill_name in expected_skills:
            skill_dir = skills_dir / skill_name
            assert skill_dir.exists(), f"Skill directory not found: {skill_name}"
            assert skill_dir.is_dir(), f"{skill_name} is not a directory"

            skill_md = skill_dir / "SKILL.md"
            assert skill_md.exists(), f"SKILL.md not found in {skill_name}"

    def test_skills_have_valid_frontmatter(self):
        """Verify all SKILL.md files have valid YAML frontmatter with description"""
        import re
        from pathlib import Path

        skills_dir = Path(__file__).parent.parent / "src" / "terra_mcp" / "skills"

        for skill_dir in skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue

            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue

            content = skill_md.read_text()

            # Check for YAML frontmatter
            assert content.startswith("---"), (
                f"{skill_dir.name}/SKILL.md must start with YAML frontmatter (---)"
            )

            # Extract frontmatter
            match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
            assert match, f"{skill_dir.name}/SKILL.md has malformed frontmatter"

            frontmatter = match.group(1)
            assert "description:" in frontmatter, (
                f"{skill_dir.name}/SKILL.md frontmatter must contain 'description:'"
            )

    def test_skills_satisfy_agent_skill_spec(self):
        """Every skill must pass FastMCP's own Agent Skill validation.

        FastMCP's newer SkillsDirectoryProvider validates each folder against
        the Agent Skill specification and refuses to start the server if one
        is invalid, so a skill that fails here is a startup failure rather
        than a cosmetic gap.

        This defers to `Skill.from_directory`, the same public API the
        provider uses, instead of hand-rolling a subset of the spec: a local
        regex would quietly accept uppercase or doubled-hyphen names, an
        over-long description, or a quoted YAML value it did not expect.
        """
        from pathlib import Path

        from fastmcp.skills import Skill

        skills_dir = Path(__file__).parent.parent / "src" / "terra_mcp" / "skills"

        # rglob, not iterdir: the provider discovers skills recursively, so a
        # skill nested one folder down must be validated too.
        skill_files = sorted(skills_dir.rglob("SKILL.md"))
        assert skill_files, f"No SKILL.md files found under {skills_dir}"

        for skill_md in skill_files:
            skill_dir = skill_md.parent
            try:
                skill = Skill.from_directory(skill_dir)
            except ValueError as e:
                raise AssertionError(
                    f"{skill_dir.name}/SKILL.md is not a valid Agent Skill: {e}"
                ) from e

            # from_directory enforces the spec; pin the directory match too,
            # since that is the part a rename is most likely to break.
            assert skill.name == skill_dir.name, (
                f"{skill_dir.name}/SKILL.md declares name '{skill.name}', "
                f"which must match its directory"
            )

    def test_skill_descriptions_not_empty(self):
        """Verify skill descriptions are non-empty and meaningful"""
        import re
        from pathlib import Path

        skills_dir = Path(__file__).parent.parent / "src" / "terra_mcp" / "skills"

        for skill_dir in skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue

            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue

            content = skill_md.read_text()

            # Extract description from frontmatter
            match = re.search(r"description:\s*(.+?)(?:\n---|\n[a-z]+:)", content, re.DOTALL)
            if match:
                description = match.group(1).strip()
                # Remove any quotes around the description
                description = description.strip("\"'")

                assert len(description) > 20, (
                    f"{skill_dir.name}/SKILL.md description is too short: '{description}'"
                )

    def test_skills_have_meaningful_content(self):
        """Verify SKILL.md files have content beyond just frontmatter"""
        import re
        from pathlib import Path

        skills_dir = Path(__file__).parent.parent / "src" / "terra_mcp" / "skills"

        for skill_dir in skills_dir.iterdir():
            if not skill_dir.is_dir():
                continue

            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue

            content = skill_md.read_text()

            # Remove frontmatter
            content_without_fm = re.sub(r"^---.*?---\s*", "", content, flags=re.DOTALL)

            # Check there's meaningful content
            assert len(content_without_fm.strip()) > 100, (
                f"{skill_dir.name}/SKILL.md has too little content after frontmatter"
            )

            # Check for at least one heading
            assert "#" in content_without_fm, (
                f"{skill_dir.name}/SKILL.md should have at least one heading"
            )


# ===== Hardening from PR review round 2 =====


class TestDownloadPublishing:
    """How the finished file lands at local_path (PR #17 review)."""

    def _info(self, size=100):
        return {
            "name": "f.bin",
            "size": size,
            "content_type": "application/octet-stream",
            "md5_hash": "abc==",
            "crc32c": "def==",
            "time_created": None,
            "updated": None,
            "generation": 7,
            "metageneration": 1,
            "storage_class": "STANDARD",
            "custom_metadata": {},
        }

    def _stub_download(self, monkeypatch, payload=b"y" * 100):
        from terra_mcp import gcs as gcs_module

        def write_all(bucket, key, path, generation=None):
            with open(path, "wb") as handle:
                handle.write(payload)

        monkeypatch.setitem(gcs_module._IMPL["xml"], "stat_object", lambda b, k: self._info())
        monkeypatch.setitem(gcs_module._IMPL["xml"], "download", write_all)
        gcs_module.set_backend("xml")

    @pytest.mark.asyncio
    async def test_published_file_honours_the_umask(self, tmp_path, monkeypatch):
        """mkstemp creates 0600; a download used to honour the umask, and must again."""
        import stat

        self._stub_download(monkeypatch)
        dest = tmp_path / "out.bin"

        await terra_server.download_gcs_file("gs://fc-bucket/f.bin", str(dest), AsyncMock())

        umask = os.umask(0)
        os.umask(umask)
        assert stat.S_IMODE(dest.stat().st_mode) == 0o666 & ~umask

    @pytest.mark.asyncio
    async def test_destination_appearing_mid_download_is_not_clobbered(self, tmp_path, monkeypatch):
        """The existence check happens before the transfer, so this is a real race."""
        from fastmcp.exceptions import ToolError

        from terra_mcp import gcs as gcs_module

        dest = tmp_path / "out.bin"

        def write_then_race(bucket, key, path, generation=None):
            with open(path, "wb") as handle:
                handle.write(b"y" * 100)
            dest.write_bytes(b"someone else got here first")

        monkeypatch.setitem(gcs_module._IMPL["xml"], "stat_object", lambda b, k: self._info())
        monkeypatch.setitem(gcs_module._IMPL["xml"], "download", write_then_race)
        gcs_module.set_backend("xml")

        with pytest.raises(ToolError, match="created while the download was in progress"):
            await terra_server.download_gcs_file("gs://fc-bucket/f.bin", str(dest), AsyncMock())

        assert dest.read_bytes() == b"someone else got here first"
        assert [p.name for p in tmp_path.iterdir()] == ["out.bin"]  # no temp left

    @pytest.mark.asyncio
    async def test_overwrite_true_still_replaces(self, tmp_path, monkeypatch):
        self._stub_download(monkeypatch)
        dest = tmp_path / "out.bin"
        dest.write_bytes(b"old")

        result = await terra_server.download_gcs_file(
            "gs://fc-bucket/f.bin", str(dest), AsyncMock(), overwrite=True
        )

        assert dest.read_bytes() == b"y" * 100
        assert result["bytes_downloaded"] == 100


class TestPublishWithoutHardLinks:
    """SMB, exFAT and some FUSE mounts reject os.link; publishing must still work."""

    def _info(self):
        return TestDownloadPublishing()._info()

    def _stub(self, monkeypatch, payload=b"y" * 100):
        from terra_mcp import gcs as gcs_module

        def write_all(bucket, key, path, generation=None):
            with open(path, "wb") as handle:
                handle.write(payload)

        monkeypatch.setitem(gcs_module._IMPL["xml"], "stat_object", lambda b, k: self._info())
        monkeypatch.setitem(gcs_module._IMPL["xml"], "download", write_all)
        gcs_module.set_backend("xml")

    @pytest.mark.asyncio
    async def test_falls_back_to_an_exclusive_create(self, tmp_path, monkeypatch):
        import stat

        self._stub(monkeypatch)
        monkeypatch.setattr(
            os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(1, "Operation not permitted"))
        )
        dest = tmp_path / "out.bin"

        result = await terra_server.download_gcs_file(
            "gs://fc-bucket/f.bin", str(dest), AsyncMock()
        )

        assert dest.read_bytes() == b"y" * 100
        assert result["bytes_downloaded"] == 100
        umask = os.umask(0)
        os.umask(umask)
        assert stat.S_IMODE(dest.stat().st_mode) == 0o666 & ~umask
        assert [p.name for p in tmp_path.iterdir()] == ["out.bin"]

    @pytest.mark.asyncio
    async def test_fallback_still_refuses_an_existing_destination(self, tmp_path, monkeypatch):
        from fastmcp.exceptions import ToolError

        from terra_mcp import gcs as gcs_module

        dest = tmp_path / "out.bin"

        def write_then_race(bucket, key, path, generation=None):
            with open(path, "wb") as handle:
                handle.write(b"y" * 100)
            dest.write_bytes(b"first")

        monkeypatch.setitem(gcs_module._IMPL["xml"], "stat_object", lambda b, k: self._info())
        monkeypatch.setitem(gcs_module._IMPL["xml"], "download", write_then_race)
        gcs_module.set_backend("xml")
        monkeypatch.setattr(
            os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError(1, "Operation not permitted"))
        )

        with pytest.raises(ToolError, match="created while the download was in progress"):
            await terra_server.download_gcs_file("gs://fc-bucket/f.bin", str(dest), AsyncMock())

        assert dest.read_bytes() == b"first"
        assert [p.name for p in tmp_path.iterdir()] == ["out.bin"]


class TestLogErrorReachesStderrFirst:
    @pytest.mark.asyncio
    async def test_stderr_record_survives_a_dead_client(self, caplog):
        """The helper exists because Claude Science shows only stderr."""
        ctx = AsyncMock()
        ctx.error.side_effect = RuntimeError("session closed")

        with caplog.at_level("ERROR", logger="terra_mcp.server"):
            await terra_server._log_error(ctx, "the real failure")

        assert "the real failure" in caplog.text  # not lost to the dead client

    @pytest.mark.asyncio
    async def test_client_is_still_notified_when_it_is_alive(self):
        ctx = AsyncMock()
        await terra_server._log_error(ctx, "boom")
        ctx.error.assert_awaited_once_with("boom")


class TestEmptyColumnsIsHonest:
    @pytest.mark.asyncio
    async def test_empty_column_list_reports_no_selection(self):
        mock_response = _entity_page([_sample("s1", a="1")])

        with patch("terra_mcp.server.fapi.get_entities_query", return_value=mock_response) as query:
            result = await terra_server.get_entities("ns", "ws", "sample", AsyncMock(), columns=[])

        assert query.call_args.kwargs["fields"] is None
        assert result["columns"] is None  # not [], which would claim a selection


class TestSingleModuleCopy:
    """A script launch must not load server.py twice (PR #17 review, must-fix).

    server.py imports terra_mcp.gcs, which loads the package. If the package
    re-exported `mcp`, the module would also be imported as terra_mcp.server,
    giving two FastMCP instances, two skills providers, and an imported copy
    whose ALLOW_WRITES never sees --allow-writes. Module state is global, so
    these run in subprocesses.
    """

    @staticmethod
    def _run(code):
        import os as _os
        import subprocess
        import sys

        env = dict(_os.environ, PYTHONPATH="src")
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        assert result.returncode == 0, result.stderr[-2000:]
        return result.stdout.strip()

    def test_importing_the_package_does_not_import_the_server(self):
        out = self._run("import sys, terra_mcp; print('terra_mcp.server' in sys.modules)")
        assert out == "False"

    def test_script_launch_loads_one_copy_and_honours_the_flag(self):
        out = self._run(
            "import contextlib, io, runpy, sys\n"
            "sys.argv = ['server.py', '--allow-writes']\n"
            "import fastmcp\n"
            "fastmcp.FastMCP.run = lambda self, *a, **k: None\n"
            "with contextlib.redirect_stderr(io.StringIO()):\n"
            "    g = runpy.run_path('src/terra_mcp/server.py', run_name='__main__')\n"
            "print('terra_mcp.server' in sys.modules, g['ALLOW_WRITES'])"
        )
        # no second copy, and the instance that serves saw the flag
        assert out == "False True"


class TestExactEntityLookup:
    """entity_name is the definitive existence check (PR #17 live testing)."""

    @pytest.mark.asyncio
    async def test_uses_the_single_entity_endpoint_not_a_text_search(self):
        row = MagicMock(status_code=200)
        row.json.return_value = _sample("3D7", aligned_bam="gs://b/3D7.bam", tissue="blood")

        with (
            patch("terra_mcp.server.fapi.get_entity", return_value=row) as one,
            patch("terra_mcp.server.fapi.get_entities_query") as query,
        ):
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), entity_name="3D7"
            )

        one.assert_called_once_with("ns", "ws", "sample", "3D7")
        query.assert_not_called()  # a substring search cannot answer "does it exist"
        assert result["count"] == 1
        assert result["matching_entities"] == 1
        assert result["entities"][0]["name"] == "3D7"
        assert result["has_more"] is False

    @pytest.mark.asyncio
    async def test_missing_row_is_an_empty_result_not_an_error(self):
        """An existence check needs a clean no, not an exception."""
        missing = MagicMock(status_code=404)

        with patch("terra_mcp.server.fapi.get_entity", return_value=missing):
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), entity_name="not-a-sample"
            )

        assert result["count"] == 0
        assert result["entities"] == []
        assert result["matching_entities"] == 0
        assert "get_workspace_data_tables" in result["note"]

    @pytest.mark.asyncio
    async def test_columns_narrow_the_single_row(self):
        row = MagicMock(status_code=200)
        row.json.return_value = _sample(
            "3D7", aligned_bam="gs://b/3D7.bam", aligned_bai="gs://b/3D7.bai", tissue="blood"
        )

        with patch("terra_mcp.server.fapi.get_entity", return_value=row):
            result = await terra_server.get_entities(
                "ns", "ws", "sample", AsyncMock(), entity_name="3D7", columns=["aligned_bam"]
            )

        assert result["entities"][0]["attributes"] == {"aligned_bam": "gs://b/3D7.bam"}
        assert result["columns"] == ["aligned_bam"]

    @pytest.mark.asyncio
    async def test_access_denied_is_still_an_error(self):
        from fastmcp.exceptions import ToolError

        denied = MagicMock(status_code=403)

        with patch("terra_mcp.server.fapi.get_entity", return_value=denied):
            with pytest.raises(ToolError, match="Access denied"):
                await terra_server.get_entities(
                    "ns", "ws", "sample", AsyncMock(), entity_name="3D7"
                )


class TestLogFetchFailureIsVisible:
    """A purged log must not look like content that was never requested."""

    @staticmethod
    def _metadata():
        mock_response = MagicMock(status_code=200)
        mock_response.json.return_value = {
            "id": "wf-1",
            "workflowName": "FilterVcfForHmmIBD",
            "status": "Failed",
            "calls": {
                "FilterVcfForHmmIBD.t_01_Filter": [
                    {
                        "shardIndex": -1,
                        "attempt": 1,
                        "executionStatus": "Failed",
                        "stderr": "gs://fc-bucket/submissions/intermediates/x/stderr",
                        "stdout": "gs://fc-bucket/submissions/intermediates/x/stdout",
                    }
                ]
            },
        }
        return mock_response

    @pytest.mark.asyncio
    async def test_purged_logs_report_the_reason(self):
        from google.cloud.exceptions import NotFound

        from terra_mcp import gcs as gcs_module

        def gone(*_args, **_kwargs):
            raise NotFound("gs://fc-bucket/... not found")

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=self._metadata()):
            with patch.dict(gcs_module._IMPL["xml"], {"read_text": gone}):
                gcs_module.set_backend("xml")
                result = await terra_server.get_workflow_logs(
                    "ns", "ws", "sub-1", "wf-1", AsyncMock(), fetch_content=True
                )

        entry = next(iter(result["logs"].values()))
        assert entry["stderr"] is None
        assert "NotFound" in entry["stderr_error"]
        assert entry["stdout"] is None
        assert "NotFound" in entry["stdout_error"]
        assert result["fetch_content"] is True

    @pytest.mark.asyncio
    async def test_successful_fetch_has_no_error_key(self):
        from terra_mcp import gcs as gcs_module

        with patch("terra_mcp.server.fapi.get_workflow_metadata", return_value=self._metadata()):
            with patch.dict(gcs_module._IMPL["xml"], {"read_text": lambda *a, **k: "boom\n"}):
                gcs_module.set_backend("xml")
                result = await terra_server.get_workflow_logs(
                    "ns", "ws", "sub-1", "wf-1", AsyncMock(), fetch_content=True
                )

        entry = next(iter(result["logs"].values()))
        assert entry["stderr"] == "boom\n"
        assert "stderr_error" not in entry
