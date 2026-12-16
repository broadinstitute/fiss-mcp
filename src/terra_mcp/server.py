"""Terra.Bio MCP Server

MCP server for interacting with Terra.Bio workspaces via the FISS API.
Provides tools for listing workspaces, querying data tables, and monitoring workflow submissions.
"""

import argparse
import base64
import copy
import json
import logging
import re
import sys
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.skills.provider import SkillsDirectoryProvider
from firecloud import api as fapi
from google.cloud import batch_v1
from google.cloud.exceptions import Forbidden, NotFound

from terra_mcp import gcs

logger = logging.getLogger(__name__)

# Entity pages are fetched one at a time; Terra will accept more, but a page
# large enough to swamp the caller is the bug this limit exists to prevent.
MAX_ENTITY_PAGE_SIZE = 1000

# Measured against a real table: 100 rows x 163 attributes is 1.08 MB, roughly
# 270k tokens of JSON. Terra returns it in a fraction of a second, so size, not
# latency, is what makes a wide table unusable. Pages above this are refused
# with instructions rather than returned.
DEFAULT_MAX_ENTITY_RESPONSE_BYTES = 250_000

# Global flag to control write access (default: read-only mode)
ALLOW_WRITES = False

# Initialize MCP server
mcp = FastMCP(
    "Terra.Bio MCP Server",
    instructions=(
        "Interact with Terra.Bio workspaces and workflows via FISS API. "
        "Monitor WDL pipeline runs, query data tables, and check submission status."
    ),
    mask_error_details=True,  # Hide internal errors in production
)

# Add skills provider for procedural knowledge
# Skills are discovered from SKILL.md files in the skills directory
skills_dir = Path(__file__).parent / "skills"
if skills_dir.exists():
    mcp.add_provider(SkillsDirectoryProvider(roots=skills_dir))


# ===== Helper Functions =====


async def _log_error(ctx: Context, message: str) -> None:
    """Report an error to the MCP client and mirror it to the server's stderr.

    MCP log notifications are not shown by every client - Claude Science, for
    one, surfaces only the server's stderr - so an exception reported through
    ctx.error() alone is invisible there. When called from an except block this
    also logs the traceback.

    stderr comes first, and the client call cannot raise past it: ctx.error()
    fails on a dead session (a client that timed out mid-download, or no active
    request context), and losing the stderr record in exactly that case would
    defeat the point of this helper.
    """
    logger.error(message, exc_info=sys.exc_info()[0] is not None)
    try:
        await ctx.error(message)
    except Exception as exc:  # a dead client must not become a second failure
        logger.debug("could not deliver the error to the MCP client: %s", exc)


def _gcs_denied_message(gcs_uri: str) -> str:
    """Access-denied text for a GCS URI, with the sandbox hint when it applies."""
    message = f"Access denied to {gcs_uri}. Check bucket permissions."
    if gcs.active_backend() == "xml":
        bucket, _ = _parse_gcs_uri(gcs_uri)
        message += (
            f" Running under Claude Science, also confirm '{bucket}.storage.googleapis.com' "
            "is on this connector's allowed-domains list."
        )
    return message


async def _check_write_access(ctx: Context) -> None:
    """Check if write operations are allowed.

    Raises ToolError if the server is in read-only mode (ALLOW_WRITES=False).
    This safety feature prevents accidental modifications to Terra workspaces.

    Args:
        ctx: FastMCP context for logging

    Raises:
        ToolError: If write operations are disabled
    """
    if not ALLOW_WRITES:
        await ctx.warning("Write operation blocked: server is in read-only mode")
        raise ToolError(
            "This server is running in read-only mode. Write operations are disabled for safety. "
            "To enable write operations, restart the server with the --allow-writes flag."
        )


# The four fields this tool returns. Without `fields`, Terra builds and sends the
# complete object for every workspace an account can see (thousands), and the
# tool then throws nearly all of it away.
WORKSPACE_LIST_FIELDS = (
    "workspace.namespace,workspace.name,workspace.createdBy,workspace.createdDate"
)


def _list_workspaces_response():
    """Request only the fields list_workspaces returns, tolerating older Terra.

    `fields` is supported by the current API; fall back to an unfiltered request
    rather than failing outright if a deployment rejects it.
    """
    response = fapi.list_workspaces(fields=WORKSPACE_LIST_FIELDS)
    if response.status_code == 400:
        return fapi.list_workspaces()
    return response


def _truncate_log_content(content: str, max_chars: int = 25000) -> tuple[str, bool]:
    """Apply smart truncation to log content.

    Keeps the first ~5K characters and last ~20K characters for context.
    This ensures error messages (which appear at the end) are preserved while
    providing some initial context.

    Args:
        content: The log content to truncate
        max_chars: Maximum total characters to return (default: 25000)

    Returns:
        Tuple of (truncated_content, was_truncated)
    """
    if len(content) <= max_chars:
        return content, False

    # Smart truncation: first 5K + last 20K chars
    head_chars = min(5000, max_chars // 5)
    tail_chars = max_chars - head_chars - 100  # Reserve 100 chars for truncation message

    head = content[:head_chars]
    tail = content[-tail_chars:]

    truncation_msg = (
        f"\n\n... [Truncated {len(content) - max_chars:,} characters. "
        f"Total log size: {len(content):,} characters] ...\n\n"
    )

    return head + truncation_msg + tail, True


async def _fetch_gcs_log(gcs_url: str, ctx: Context) -> tuple[str | None, str | None]:
    """Fetch log content from Google Cloud Storage.

    Args:
        gcs_url: GCS URL in format gs://bucket/path/to/file
        ctx: FastMCP context for logging

    Returns:
        (content, error) with exactly one of them set. A caller must be able to
        tell a failed fetch from one that was never asked for; an omitted key
        cannot express that, and a reader seeing only URLs reasonably concludes
        the fetch was ignored rather than that the object is gone. Terra purges
        workflow intermediates, so a 404 here is ordinary on old submissions.
    """
    if not gcs_url or not gcs_url.startswith("gs://"):
        return None, f"not a gs:// URL: {gcs_url!r}"

    try:
        # Parse GCS URL: gs://bucket/path/to/file
        url_parts = gcs_url[5:].split("/", 1)
        if len(url_parts) != 2:
            await _log_error(ctx, f"Invalid GCS URL format: {gcs_url}")
            return None, f"malformed GCS URL: {gcs_url}"

        bucket_name, blob_name = url_parts

        content = gcs.read_text(bucket_name, blob_name)
        await ctx.info(f"Successfully fetched log from {gcs_url} ({len(content)} chars)")
        return content, None

    except Exception as e:
        await _log_error(ctx, f"Failed to fetch log from {gcs_url}: {type(e).__name__}: {e}")
        return None, f"{type(e).__name__}: {e}"


def _build_metadata_summary(metadata: dict[str, Any]) -> dict[str, Any]:
    """Build a structured summary from Cromwell workflow metadata.

    Extracts the most relevant information for LLM agents, including:
    - Workflow status and timing
    - Task execution counts by status
    - Failed task details with errors and log URLs
    - Execution summary

    Args:
        metadata: Raw Cromwell workflow metadata

    Returns:
        Structured summary dictionary optimized for LLM context efficiency
    """
    # Basic workflow info
    workflow_id = metadata.get("id", "unknown")
    workflow_name = metadata.get("workflowName", "unknown")
    status = metadata.get("status", "Unknown")

    # Timing information
    start_time = metadata.get("start", "")
    end_time = metadata.get("end", "")

    # Analyze tasks/calls
    calls = metadata.get("calls", {})
    task_summary: dict[str, int] = {}
    failed_tasks: list[dict[str, Any]] = []

    for task_name, task_executions in calls.items():
        for execution in task_executions:
            exec_status = execution.get("executionStatus", "Unknown")
            task_summary[exec_status] = task_summary.get(exec_status, 0) + 1

            # Collect failed task details
            if exec_status == "Failed":
                # Extract error information
                failures = execution.get("failures", [])
                error_msg = ""
                if failures:
                    # Get first failure message
                    error_msg = failures[0].get("message", "No error message available")

                failed_task_info = {
                    "name": task_name,
                    "shard": execution.get("shardIndex", -1),
                    "attempt": execution.get("attempt", 1),
                    "error": error_msg,
                    "stderr_url": execution.get("stderr", ""),
                    "stdout_url": execution.get("stdout", ""),
                }

                # Add runtime info if available
                if "start" in execution and "end" in execution:
                    failed_task_info["runtime_info"] = {
                        "start": execution["start"],
                        "end": execution["end"],
                    }

                failed_tasks.append(failed_task_info)

    # Build summary
    summary = {
        "workflow_id": workflow_id,
        "workflow_name": workflow_name,
        "status": status,
        "tasks": {
            "total": sum(task_summary.values()),
            "by_status": task_summary,
        },
        "execution_summary": {
            "start": start_time,
            "end": end_time,
        },
    }

    # Add failed tasks if any
    if failed_tasks:
        summary["failed_tasks"] = failed_tasks

    # Add failures from top level if present
    if "failures" in metadata and metadata["failures"]:
        summary["workflow_failures"] = [
            {"message": f.get("message", ""), "causedBy": f.get("causedBy", [])}
            for f in metadata["failures"]
        ]

    return summary


def _extract_field_by_path(data: Any, path: str, ctx: Context) -> Any:
    """Extract data from nested dict/list using dot-path notation.

    Supports:
    - Dot notation: "calls.taskName.outputs"
    - Array indexing: "calls.taskName[0].outputs"
    - Wildcards: "calls.*.runtimeAttributes" (returns dict mapping task names to values)

    Args:
        data: The data structure to extract from
        path: Dot-separated path (e.g., "calls.task1.outputs.file")
        ctx: FastMCP context for logging

    Returns:
        Extracted value(s)

    Raises:
        ToolError: If path is invalid or data not found
    """
    if not path:
        return data

    parts = []
    current = ""
    i = 0
    while i < len(path):
        char = path[i]
        if char == ".":
            if current:
                parts.append(current)
                current = ""
        elif char == "[":
            if current:
                parts.append(current)
                current = ""
            # Find matching ]
            j = path.find("]", i)
            if j == -1:
                raise ToolError(f"Invalid path: unmatched '[' at position {i}")
            index_str = path[i + 1 : j]
            parts.append(f"[{index_str}]")
            i = j
        else:
            current += char
        i += 1

    if current:
        parts.append(current)

    result = data
    path_so_far = []

    for part in parts:
        path_so_far.append(part)

        # Handle array indexing
        if part.startswith("[") and part.endswith("]"):
            index_str = part[1:-1]
            try:
                index = int(index_str)
            except ValueError:
                raise ToolError(f"Invalid array index: {index_str} in path {'.'.join(path_so_far)}")

            if not isinstance(result, list):
                raise ToolError(
                    f"Cannot index non-list at path {'.'.join(path_so_far[:-1])}. "
                    f"Got {type(result).__name__}"
                )

            try:
                result = result[index]
            except IndexError:
                raise ToolError(
                    f"Index {index} out of range at path {'.'.join(path_so_far)}. "
                    f"List has {len(result)} elements"
                )

        # Handle wildcard
        elif part == "*":
            if not isinstance(result, dict):
                raise ToolError(
                    f"Cannot use wildcard on non-dict at path {'.'.join(path_so_far[:-1])}. "
                    f"Got {type(result).__name__}"
                )

            # Apply remaining path to each value
            remaining_path = (
                ".".join(parts[parts.index(part) + 1 :])
                if parts.index(part) < len(parts) - 1
                else ""
            )

            wildcard_results = {}
            for key, value in result.items():
                if remaining_path:
                    try:
                        wildcard_results[key] = _extract_field_by_path(value, remaining_path, ctx)
                    except ToolError:
                        # Skip items that don't match remaining path
                        pass
                else:
                    wildcard_results[key] = value

            return wildcard_results

        # Handle regular key
        else:
            if isinstance(result, dict):
                if part not in result:
                    available_keys = list(result.keys())[:10]  # Show first 10 keys
                    raise ToolError(
                        f"Key '{part}' not found at path {'.'.join(path_so_far)}. "
                        f"Available keys: {available_keys}{'...' if len(result) > 10 else ''}"
                    )
                result = result[part]
            else:
                raise ToolError(
                    f"Cannot access key '{part}' on non-dict at path {'.'.join(path_so_far[:-1])}. "
                    f"Got {type(result).__name__}"
                )

    return result


# ===== Google Batch API Helper Functions =====


# Lazily initialized Batch client
_batch_client: batch_v1.BatchServiceClient | None = None


def _get_batch_client() -> batch_v1.BatchServiceClient:
    """Get or create Google Batch API client.

    Uses lazy initialization to avoid creating the client until needed.
    Uses default application credentials for authentication.

    Returns:
        Configured BatchServiceClient
    """
    global _batch_client
    if _batch_client is None:
        _batch_client = batch_v1.BatchServiceClient()
    return _batch_client


def _extract_batch_job_id(execution: dict[str, Any]) -> str | None:
    """Extract Google Batch job ID from Cromwell execution metadata.

    The job ID is stored in the 'jobId' field of the execution metadata
    and contains the full Batch job path like:
    projects/<project>/locations/<region>/jobs/<job-name>

    Args:
        execution: Task execution metadata from Cromwell

    Returns:
        Batch job ID string, or None if not found
    """
    # Primary location based on real Cromwell metadata
    if "jobId" in execution:
        return execution["jobId"]
    return None


def _parse_batch_job_status(job: batch_v1.Job) -> dict[str, Any]:
    """Parse Google Batch Job object into structured dictionary.

    Converts the protobuf Job object into a JSON-serializable dict
    with relevant status information.

    Args:
        job: Google Batch Job object

    Returns:
        Dictionary containing:
        - job_name: Full resource name
        - job_uid: Unique identifier (for Cloud Logging queries)
        - status: Current state (QUEUED, RUNNING, SUCCEEDED, FAILED, etc.)
        - create_time: Job creation timestamp
        - update_time: Last update timestamp
        - timing: {run_duration, pre_run_duration}
        - resources: {machine_type, cpu, memory_mib, boot_disk_mib, data_disks_mib}
        - status_events: List of status events with type, description, time
        - task_counts: Summary of task states
    """
    # Parse status events
    status_events = []
    running_start_time = None
    first_event_time = None

    if job.status and job.status.status_events:
        for event in job.status.status_events:
            event_time = None
            if event.event_time:
                event_time = (
                    event.event_time.isoformat()
                    if hasattr(event.event_time, "isoformat")
                    else str(event.event_time)
                )

                # Track first event time for pre_run_duration calculation
                if first_event_time is None:
                    first_event_time = event.event_time

                # Check if this event marks transition to RUNNING
                desc_lower = event.description.lower() if event.description else ""
                if "running" in desc_lower and "-> running" in desc_lower:
                    running_start_time = event.event_time

            status_events.append(
                {
                    "time": event_time,
                    "type": event.type_ if hasattr(event, "type_") else str(event.type),
                    "description": event.description,
                }
            )

    # Calculate timing
    run_duration = None
    if job.status and job.status.run_duration:
        # Format duration as string (e.g., "62.925s")
        total_seconds = job.status.run_duration.total_seconds()
        run_duration = f"{total_seconds:.3f}s"

    pre_run_duration = None
    if first_event_time and running_start_time:
        try:
            # Calculate time from first event to RUNNING state
            if hasattr(first_event_time, "timestamp") and hasattr(running_start_time, "timestamp"):
                pre_run_seconds = running_start_time.timestamp() - first_event_time.timestamp()
                if pre_run_seconds >= 0:
                    pre_run_duration = f"{pre_run_seconds:.3f}s"
        except (AttributeError, TypeError):
            pass  # Skip if timestamps can't be compared

    # Parse task counts from task groups
    task_counts: dict[str, int] = {}
    if job.status and job.status.task_groups:
        for task_group_id, task_group_status in job.status.task_groups.items():
            if task_group_status.counts:
                for state, count in task_group_status.counts.items():
                    task_counts[state] = task_counts.get(state, 0) + count

    # Get state name
    state_name = "UNKNOWN"
    if job.status and job.status.state:
        state_name = batch_v1.JobStatus.State(job.status.state).name

    # Format timestamps
    create_time = None
    if job.create_time:
        create_time = (
            job.create_time.isoformat()
            if hasattr(job.create_time, "isoformat")
            else str(job.create_time)
        )

    update_time = None
    if job.update_time:
        update_time = (
            job.update_time.isoformat()
            if hasattr(job.update_time, "isoformat")
            else str(job.update_time)
        )

    # Extract resource allocation information
    resources: dict[str, Any] = {
        "machine_type": None,
        "cpu": None,
        "memory_mib": None,
        "boot_disk_mib": None,
        "data_disks_mib": None,
    }

    # Get machine type from allocation policy
    if job.allocation_policy and job.allocation_policy.instances:
        for instance in job.allocation_policy.instances:
            if instance.policy and instance.policy.machine_type:
                resources["machine_type"] = instance.policy.machine_type
                break
            # Also check instance_template for machine type
            if instance.instance_template:
                resources["machine_type"] = f"template:{instance.instance_template}"
                break

    # Get CPU and memory from task groups
    if job.task_groups:
        for task_group in job.task_groups:
            if task_group.task_spec and task_group.task_spec.compute_resource:
                compute = task_group.task_spec.compute_resource
                if compute.cpu_milli:
                    # Convert millicores to whole CPUs
                    resources["cpu"] = compute.cpu_milli // 1000
                if compute.memory_mib:
                    resources["memory_mib"] = compute.memory_mib
                break  # Use first task group's resources

    # Get disk information from allocation policy and task spec
    boot_disk_mib = None
    data_disks_mib = 0

    # Check allocation policy for boot disk
    if job.allocation_policy and job.allocation_policy.instances:
        for instance in job.allocation_policy.instances:
            if instance.policy and instance.policy.boot_disk:
                boot_disk = instance.policy.boot_disk
                if boot_disk.size_gb:
                    boot_disk_mib = boot_disk.size_gb * 1024
                break

    # Check task spec volumes for additional disks
    if job.task_groups:
        for task_group in job.task_groups:
            if task_group.task_spec and task_group.task_spec.volumes:
                for volume in task_group.task_spec.volumes:
                    # Check for persistent disk or local SSD
                    disk_size_gb = None
                    is_boot = False

                    if hasattr(volume, "device_name") and volume.device_name:
                        # Boot disk typically has specific device names
                        is_boot = "boot" in volume.device_name.lower()

                    # Get disk size from various possible locations
                    if hasattr(volume, "disk") and volume.disk:
                        if hasattr(volume.disk, "size_gb") and volume.disk.size_gb:
                            disk_size_gb = volume.disk.size_gb

                    if disk_size_gb:
                        if is_boot and boot_disk_mib is None:
                            boot_disk_mib = disk_size_gb * 1024
                        elif not is_boot:
                            data_disks_mib += disk_size_gb * 1024

    if boot_disk_mib is not None:
        resources["boot_disk_mib"] = boot_disk_mib
    if data_disks_mib > 0:
        resources["data_disks_mib"] = data_disks_mib

    return {
        "job_name": job.name,
        "job_uid": job.uid,
        "status": state_name,
        "create_time": create_time,
        "update_time": update_time,
        "timing": {
            "run_duration": run_duration,
            "pre_run_duration": pre_run_duration,
        },
        "resources": resources,
        "status_events": status_events,
        "task_counts": task_counts,
    }


def _detect_batch_issues(status_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Analyze status events to detect common infrastructure issues.

    Scans status event descriptions for patterns that indicate
    specific infrastructure problems.

    Args:
        status_events: List of parsed status events from _parse_batch_job_status

    Returns:
        List of detected issues, each containing:
        - issue_type: Category (docker_pull, preemption, oom_killed, etc.)
        - description: Human-readable description
        - severity: "error", "warning", or "info"
        - suggestion: Recommended action
        - event_description: The original event description that triggered detection
    """
    issues: list[dict[str, Any]] = []
    seen_types: set[str] = set()  # Avoid duplicate issue types

    for event in status_events:
        desc = event.get("description", "") or ""
        desc_lower = desc.lower()

        # Docker pull failures
        if "docker_pull" not in seen_types:
            if any(
                pattern in desc_lower
                for pattern in [
                    "failed to pull image",
                    "image not found",
                    "manifest unknown",
                    "pull access denied",
                ]
            ):
                issues.append(
                    {
                        "issue_type": "docker_pull_failure",
                        "description": "Docker image pull failed",
                        "severity": "error",
                        "suggestion": "Check image name/tag spelling, verify registry access, "
                        "and ensure service account has pull permissions",
                        "event_description": desc,
                    }
                )
                seen_types.add("docker_pull")

            elif "429" in desc or "too many requests" in desc_lower or "rate limit" in desc_lower:
                issues.append(
                    {
                        "issue_type": "docker_pull_rate_limit",
                        "description": "Docker registry rate limit exceeded",
                        "severity": "error",
                        "suggestion": "Wait and retry, or use authenticated pulls to increase limits",
                        "event_description": desc,
                    }
                )
                seen_types.add("docker_pull")

            elif "unauthorized" in desc_lower and "pull" in desc_lower:
                issues.append(
                    {
                        "issue_type": "docker_pull_unauthorized",
                        "description": "Unauthorized to pull Docker image",
                        "severity": "error",
                        "suggestion": "Check service account permissions for the container registry",
                        "event_description": desc,
                    }
                )
                seen_types.add("docker_pull")

        # Preemption
        if "preemption" not in seen_types and "preempted" in desc_lower:
            issues.append(
                {
                    "issue_type": "preemption",
                    "description": "VM was preempted before task completed",
                    "severity": "warning",
                    "suggestion": "Task will be automatically retried. Consider using non-preemptible "
                    "VMs for time-sensitive workloads",
                    "event_description": desc,
                }
            )
            seen_types.add("preemption")

        # OOM killed (exit code 137)
        if "oom" not in seen_types:
            if (
                "exit code 137" in desc_lower
                or "oom" in desc_lower
                or "out of memory" in desc_lower
            ):
                issues.append(
                    {
                        "issue_type": "oom_killed",
                        "description": "Task was killed due to out-of-memory",
                        "severity": "error",
                        "suggestion": "Increase memory allocation in WDL runtime section",
                        "event_description": desc,
                    }
                )
                seen_types.add("oom")

        # Resource/quota exhaustion
        if "quota" not in seen_types:
            if any(
                pattern in desc_lower
                for pattern in [
                    "quota",
                    "insufficient",
                    "resource exhausted",
                    "exceeded",
                ]
            ):
                issues.append(
                    {
                        "issue_type": "resource_exhaustion",
                        "description": "Resource quota or limit exceeded",
                        "severity": "error",
                        "suggestion": "Request quota increase or reduce resource requirements",
                        "event_description": desc,
                    }
                )
                seen_types.add("quota")

        # Network issues
        if "network" not in seen_types:
            if any(
                pattern in desc_lower
                for pattern in [
                    "network",
                    "connection refused",
                    "connection timeout",
                    "dns",
                ]
            ):
                issues.append(
                    {
                        "issue_type": "network_error",
                        "description": "Network connectivity issue",
                        "severity": "error",
                        "suggestion": "Check VPC configuration, firewall rules, and network connectivity",
                        "event_description": desc,
                    }
                )
                seen_types.add("network")

        # Generic exit code errors (only if no other issues detected)
        if not seen_types:
            exit_code_match = re.search(r"exit code (\d+)", desc_lower)
            if exit_code_match:
                exit_code = int(exit_code_match.group(1))
                if exit_code != 0:
                    issues.append(
                        {
                            "issue_type": f"exit_code_{exit_code}",
                            "description": f"Task exited with code {exit_code}",
                            "severity": "error",
                            "suggestion": "Check stderr logs for application-level errors",
                            "event_description": desc,
                        }
                    )

    return issues


# ===== Phase 1: Read-Only Tools =====


@mcp.tool()
async def list_workspaces(
    ctx: Context,
    name_contains: Annotated[
        str | None, "Case-insensitive substring to match against the workspace name"
    ] = None,
    namespace: Annotated[
        str | None, "Only workspaces in this billing namespace (exact, case-insensitive)"
    ] = None,
    limit: Annotated[
        int | None, "Maximum workspaces to return (default 100, use None for all)"
    ] = 100,
) -> dict[str, Any]:
    """List Terra workspaces accessible to the authenticated user.

    An account can see thousands of workspaces, so this returns a filtered,
    capped slice rather than everything. Pass `name_contains` or `namespace`
    when you are looking for a particular workspace; the counts in the response
    tell you whether the filter was narrow enough.

    Only four fields are requested from Terra (namespace, name, creator,
    creation date), which is what the tool returns. Use get_workspace_metadata
    for the full detail of one workspace.

    Args:
        name_contains: Case-insensitive substring match on the workspace name
        namespace: Exact, case-insensitive billing namespace
        limit: Maximum rows to return (default 100; None or 0 returns all matches)

    Returns:
        Dictionary containing:
        - workspaces: List of dicts with namespace, name, created_by, created_date,
          sorted by namespace then name
        - count: Number returned
        - matching: Number matching the filters, before the limit
        - total_accessible: Number of workspaces visible to the account
        - truncated: True if matching exceeded the limit
        - filters: The filters applied
    """
    try:
        await ctx.info(
            "Fetching accessible Terra workspaces"
            + (f" matching name~{name_contains!r}" if name_contains else "")
            + (f" in namespace {namespace!r}" if namespace else "")
        )
        response = _list_workspaces_response()

        if response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch workspaces (HTTP {response.status_code}). "
                "Please check your Google credentials and Terra access permissions."
            )

        workspaces = response.json()
        total_accessible = len(workspaces)

        rows = [
            {
                "namespace": ws["workspace"]["namespace"],
                "name": ws["workspace"]["name"],
                "created_by": ws["workspace"].get("createdBy"),
                "created_date": ws["workspace"].get("createdDate"),
            }
            for ws in workspaces
        ]

        # Terra has no server-side name filter on this endpoint, so filter here.
        # The payload is small now that only four fields are requested.
        if namespace:
            wanted = namespace.casefold()
            rows = [r for r in rows if (r["namespace"] or "").casefold() == wanted]
        if name_contains:
            needle = name_contains.casefold()
            rows = [r for r in rows if needle in (r["name"] or "").casefold()]

        rows.sort(key=lambda r: ((r["namespace"] or ""), (r["name"] or "")))
        matching = len(rows)

        if limit:
            rows = rows[:limit]

        await ctx.info(
            f"Returning {len(rows)} of {matching} matching workspaces "
            f"({total_accessible} accessible)"
        )

        return {
            "workspaces": rows,
            "count": len(rows),
            "matching": matching,
            "total_accessible": total_accessible,
            "truncated": bool(limit) and matching > limit,
            "filters": {"name_contains": name_contains, "namespace": namespace},
        }

    except ToolError:
        # Re-raise ToolErrors as-is
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error listing workspaces: {type(e).__name__}: {e}")
        raise ToolError(
            "Failed to list workspaces. Please verify your Google credentials are configured "
            "correctly and you have access to Terra.Bio."
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_workspace_metadata(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    ctx: Context,
) -> dict[str, Any]:
    """Get workspace metadata and attributes for dashboard documentation.

    Returns the workspace's dashboard description, custom attributes, and core
    metadata (bucket name, Google project, access level, owners, authorization
    domain, timestamps). This is the read-only equivalent of the Terra
    workspace dashboard view.

    `attributes` also holds the Workspace Data table (the keys method configs
    reference as `workspace.<key>`), each row's Description under
    `__DESCRIPTION__<key>`. To change those rows, use update_workspace_attributes.

    Common use cases:
    - Read the dashboard description (markdown) for a workspace
    - Inspect workspace tags and custom attributes
    - Verify bucket name / Google project for downstream data access
    - Check authorization domain and access level before running workflows

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace

    Returns:
        Dictionary containing:
        - workspace: Full workspace identifier (namespace/name)
        - description: Dashboard description text (from attributes.description),
          or empty string if unset
        - attributes: All workspace attributes including tags and custom fields
          (raw dict as returned by FISS, with "description" included)
        - bucket_name: GCS bucket associated with this workspace
        - google_project: Google Cloud project ID
        - workspace_id: Workspace UUID
        - created_by: Email of workspace creator
        - created_date: Creation timestamp (ISO 8601)
        - last_modified: Last modification timestamp (ISO 8601)
        - is_locked: Whether workspace is locked against modification
        - authorization_domain: List of authorization domain group names
        - access_level: Caller's access level (OWNER, WRITER, READER, etc.)
    """
    try:
        await ctx.info(f"Fetching workspace metadata for {workspace_namespace}/{workspace_name}")

        response = fapi.get_workspace(workspace_namespace, workspace_name)

        if response.status_code == 404:
            raise ToolError(
                f"Workspace '{workspace_namespace}/{workspace_name}' not found. "
                "Please verify the workspace namespace and name are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workspace."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch workspace metadata (HTTP {response.status_code}). "
                "Please check the workspace exists and you have access."
            )

        data = response.json()
        ws = data.get("workspace", {})
        attributes = ws.get("attributes", {}) or {}

        # Normalize authorization domain to a list of group names
        auth_domain_raw = ws.get("authorizationDomain", []) or []
        auth_domain = [
            entry.get("membersGroupName", entry) if isinstance(entry, dict) else entry
            for entry in auth_domain_raw
        ]

        await ctx.info(
            f"Successfully retrieved metadata for {workspace_namespace}/{workspace_name} "
            f"({len(attributes)} attributes)"
        )

        return {
            "workspace": f"{workspace_namespace}/{workspace_name}",
            "description": attributes.get("description", ""),
            "attributes": attributes,
            "bucket_name": ws.get("bucketName"),
            "google_project": ws.get("googleProject"),
            "workspace_id": ws.get("workspaceId"),
            "created_by": ws.get("createdBy"),
            "created_date": ws.get("createdDate"),
            "last_modified": ws.get("lastModified"),
            "is_locked": ws.get("isLocked", False),
            "authorization_domain": auth_domain,
            "access_level": data.get("accessLevel"),
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error fetching workspace metadata: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to fetch workspace metadata for {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_workspace_data_tables(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    ctx: Context,
) -> dict[str, Any]:
    """List all data tables in a Terra workspace.

    Data tables (also called entity types) store structured data used as workflow inputs.
    Returns table names and row counts for each table in the workspace.

    The Workspace Data table (workspace-level keys referenced as `workspace.<key>`)
    is not an entity table and is not listed here: read it from
    get_workspace_metadata's `attributes`, and change it with
    update_workspace_attributes.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace

    Returns:
        Dictionary containing:
        - workspace: Full workspace identifier (namespace/name)
        - tables: List of tables, each with:
          - name: Table (entity type) name
          - count: Number of rows
          - columns: Attribute names available on that table, which are the
            values to pass to get_entities(columns=[...])
          - column_count: Number of attributes
    """
    try:
        await ctx.info(f"Fetching data tables for workspace {workspace_namespace}/{workspace_name}")

        response = fapi.list_entity_types(workspace_namespace, workspace_name)

        if response.status_code == 404:
            raise ToolError(
                f"Workspace '{workspace_namespace}/{workspace_name}' not found. "
                "Please verify the workspace namespace and name are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workspace."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch data tables (HTTP {response.status_code}). "
                "Please check the workspace exists and you have access."
            )

        entity_types = response.json()
        await ctx.info(f"Successfully retrieved {len(entity_types)} data tables")

        return {
            "workspace": f"{workspace_namespace}/{workspace_name}",
            "tables": [
                {
                    "name": name,
                    "count": details["count"],
                    # Needed to pass `columns` to get_entities on a wide table
                    # without fetching a row first just to learn the names.
                    "columns": details.get("attributeNames", []),
                    "column_count": len(details.get("attributeNames", [])),
                }
                for name, details in entity_types.items()
            ],
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error fetching data tables: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to fetch data tables for workspace {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_submission_status(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Unique submission identifier (UUID)"],
    ctx: Context,
    max_workflows: Annotated[
        int | None,
        "Maximum number of workflows to return (default: 10, use 0 or None for all workflows)",
    ] = 10,
    include_inputs: Annotated[
        bool,
        "Whether to include inputResolutions in workflow details (default: False to reduce response size)",
    ] = False,
) -> dict[str, Any]:
    """Get the current status of a workflow submission.

    A submission represents a workflow run in Terra, which can contain multiple workflows.
    Returns detailed status information including overall submission status, workflow counts,
    and a summary of workflow states (Succeeded, Failed, Running, etc.).

    **EFFICIENT DEBUGGING SEQUENCE (prevents context exhaustion):**
    1. get_submission_status → identify failed workflow IDs from status_summary
    2. get_job_metadata (summary mode) → see failed tasks with error messages (~1-2K tokens)
    3. get_workflow_logs (URLs only) → locate log file paths without fetching content
    4. get_workflow_logs (fetch specific) → fetch content only for failed tasks you need

    By default, returns the first 10 workflows for readability. Use max_workflows=0 or
    max_workflows=None to retrieve all workflows if needed for detailed analysis.

    By default, omits inputResolutions from workflow details to reduce response size significantly
    (typically 70-80% smaller). Set include_inputs=True to see full workflow input values.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The unique identifier (UUID) of the submission
        max_workflows: Maximum workflows to return (default: 10, use 0/None for all)
        include_inputs: Whether to include inputResolutions (default: False for smaller responses)

    Returns:
        Dictionary containing:
        - submission_id: The submission UUID
        - status: Overall submission status (Submitted, Running, Succeeded, Failed, Aborted)
        - submission_date: When the submission was created
        - workflow_count: Total number of workflows in this submission
        - status_summary: Count of workflows by status
        - workflows: List of workflows with details (limited by max_workflows)
        - note: Indication if workflow list was truncated
    """
    try:
        await ctx.info(f"Fetching status for submission {submission_id}")

        response = fapi.get_submission(
            workspace_namespace,
            workspace_name,
            submission_id,
        )

        if response.status_code == 404:
            raise ToolError(
                f"Submission '{submission_id}' not found in workspace "
                f"'{workspace_namespace}/{workspace_name}'. "
                "Please verify the submission ID and workspace are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this submission."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch submission status (HTTP {response.status_code}). "
                "Please check the workspace and submission ID."
            )

        submission = response.json()

        # Calculate workflow status summary
        workflows = submission.get("workflows", [])
        status_counts: dict[str, int] = {}
        for workflow in workflows:
            status = workflow.get("status", "Unknown")
            status_counts[status] = status_counts.get(status, 0) + 1

        await ctx.info(
            f"Retrieved submission with {len(workflows)} workflows, "
            f"status: {submission.get('status')}"
        )

        # Determine workflow limit (0 or None means return all)
        if max_workflows is None or max_workflows <= 0:
            limited_workflows = workflows
            note = None
        else:
            limited_workflows = workflows[:max_workflows]
            note = (
                f"Showing first {max_workflows} of {len(workflows)} workflows"
                if len(workflows) > max_workflows
                else None
            )

        # Filter out inputResolutions if not requested to reduce response size
        if not include_inputs:
            filtered_workflows = []
            for workflow in limited_workflows:
                # Create a copy of the workflow dict without inputResolutions
                filtered_workflow = {k: v for k, v in workflow.items() if k != "inputResolutions"}
                filtered_workflows.append(filtered_workflow)
            limited_workflows = filtered_workflows
            await ctx.info(
                f"Filtered out inputResolutions from {len(limited_workflows)} workflows "
                "to reduce response size"
            )

        return {
            "submission_id": submission_id,
            "status": submission.get("status"),
            "submission_date": submission.get("submissionDate"),
            "workflow_count": len(workflows),
            "status_summary": status_counts,
            "workflows": limited_workflows,
            "note": note,
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error fetching submission status: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to fetch status for submission {submission_id} in workspace "
            f"{workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_job_metadata(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Submission identifier (UUID)"],
    workflow_id: Annotated[str, "Workflow identifier (UUID)"],
    ctx: Context,
    mode: Annotated[
        Literal["summary", "extract"],
        'Mode: "summary" (default) or "extract" (specific fields)',
    ] = "summary",
    task_name: Annotated[
        str | None,
        "Filter to specific task name (e.g., 'illumina_demux')",
    ] = None,
    shard_index: Annotated[
        int | None,
        "Filter to specific shard/scatter index (use with task_name)",
    ] = None,
    output_name: Annotated[
        str | None,
        "Extract specific output variable (e.g., 'commonBarcodes'). Use with task_name.",
    ] = None,
    field_path: Annotated[
        str | None,
        "Extract field using dot-path notation (e.g., 'calls.*.runtimeAttributes' or 'calls.task1[0].outputs.file')",
    ] = None,
) -> dict[str, Any]:
    """Get workflow execution metadata from Cromwell.

    **RECOMMENDED USAGE PATTERN FOR LLM AGENTS:**

    1. START HERE - summary mode (default):
       Returns structured, context-efficient summary (~1-2K tokens vs 100K+)
       - Workflow status, failed tasks with errors, timing
       - Use this to understand workflow state and identify issues

    2. EXTRACT SPECIFIC DATA - extract mode with semantic parameters:
       Get exactly what you need without loading full metadata into context

       Examples:
       - Get specific output: task_name="illumina_demux", output_name="commonBarcodes"
       - Get shard output: task_name="task1", shard_index=5, output_name="result"
       - Get all runtimes: field_path="calls.*.runtimeAttributes"
       - Get all costs: field_path="calls.*.runtimeAttributes.preemptible"
       - Get task outputs: field_path="calls.taskName[0].outputs"

       Dot-path syntax:
       - Use dots for nesting: "calls.task1.outputs"
       - Use [N] for array indexing: "calls.task1[0].outputs"
       - Use * for wildcards: "calls.*.executionStatus"

       If you need multiple pieces of data, make multiple extract calls rather than
       trying to get everything at once. This prevents context exhaustion.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The submission UUID containing this workflow
        workflow_id: The workflow UUID to get metadata for
        mode: "summary" | "extract" (default: "summary")
        task_name: Filter to specific task (required for output_name)
        shard_index: Specific scatter shard (optional, use with task_name)
        output_name: Specific output variable name (requires task_name)
        field_path: Dot-path for flexible extraction (e.g., "calls.*.runtimeAttributes")

    Returns:
        Dictionary with mode-specific structure:
        - summary: Structured summary with workflow status, task counts, failures
        - extract: Extracted data with size info

    **SUBWORKFLOWS:**
    When a WDL workflow calls a subworkflow, the subworkflow gets its own workflow ID
    (visible in parent metadata under `calls.<subworkflow_name>[*].subWorkflowId`).
    You can use subworkflow IDs directly as the `workflow_id` parameter to inspect
    or debug subworkflows independently.
    """
    try:
        # Validate parameters
        if mode == "extract":
            if output_name and not task_name:
                raise ToolError(
                    "output_name requires task_name. "
                    "Example: task_name='illumina_demux', output_name='commonBarcodes'"
                )
            if shard_index is not None and not task_name:
                raise ToolError("shard_index requires task_name")
            if not output_name and not field_path:
                raise ToolError(
                    'mode="extract" requires either output_name (with task_name) or field_path. '
                    'Examples: output_name="file" or field_path="calls.*.runtimeAttributes"'
                )

        await ctx.info(
            f"Fetching metadata for workflow {workflow_id} in submission {submission_id} "
            f"(mode={mode})"
        )

        # Fetch full metadata (we need it for all modes)
        # Exclude very verbose fields that are rarely useful
        response = fapi.get_workflow_metadata(
            workspace_namespace,
            workspace_name,
            submission_id,
            workflow_id,
            exclude_key=[
                "submittedFiles",  # WDL source files, not needed for debugging
                "workflowProcessingEvents",  # Internal Cromwell events
            ],
        )

        if response.status_code == 404:
            raise ToolError(
                f"Workflow '{workflow_id}' not found in submission '{submission_id}' "
                f"for workspace '{workspace_namespace}/{workspace_name}'. "
                "Please verify the workflow ID and submission ID are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workflow."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch workflow metadata (HTTP {response.status_code}). "
                "Please check the workspace and workflow IDs."
            )

        metadata = response.json()

        # Process based on mode
        if mode == "summary":
            await ctx.info("Building structured summary from metadata")
            summary = _build_metadata_summary(metadata)
            await ctx.info(
                f"Built summary: {summary['tasks']['total']} tasks, status={summary['status']}"
            )
            return summary

        elif mode == "extract":
            # Build extraction path from semantic parameters
            if output_name:
                # Semantic extraction: task_name + optional shard_index + output_name
                calls = metadata.get("calls", {})
                if task_name not in calls:
                    available_tasks = list(calls.keys())
                    raise ToolError(
                        f"Task '{task_name}' not found. Available tasks: {available_tasks}"
                    )

                task_executions = calls[task_name]

                # Select shard
                if shard_index is not None:
                    matching_exec = None
                    for execution in task_executions:
                        if execution.get("shardIndex", -1) == shard_index:
                            matching_exec = execution
                            break
                    if not matching_exec:
                        shard_indices = [e.get("shardIndex", -1) for e in task_executions]
                        raise ToolError(
                            f"Shard {shard_index} not found for task '{task_name}'. "
                            f"Available shards: {shard_indices}"
                        )
                    execution = matching_exec
                else:
                    # Use first execution (most common case)
                    if len(task_executions) > 1:
                        await ctx.warning(
                            f"Task '{task_name}' has {len(task_executions)} executions. "
                            "Using first one. Specify shard_index to select a specific one."
                        )
                    execution = task_executions[0]

                # Extract output
                outputs = execution.get("outputs", {})
                if output_name not in outputs:
                    available_outputs = list(outputs.keys())
                    raise ToolError(
                        f"Output '{output_name}' not found for task '{task_name}'. "
                        f"Available outputs: {available_outputs}"
                    )

                extracted_data = outputs[output_name]
                extraction_path = (
                    f"calls.{task_name}[{execution.get('shardIndex', 0)}].outputs.{output_name}"
                )

            elif field_path:
                # Dot-path extraction
                await ctx.info(f"Extracting field path: {field_path}")
                extracted_data = _extract_field_by_path(metadata, field_path, ctx)
                extraction_path = field_path

            # Calculate size of extracted data
            extracted_json = json.dumps(extracted_data, indent=2)
            size_chars = len(extracted_json)
            size_tokens = size_chars // 4

            await ctx.info(f"Extracted data: {size_chars} chars (~{size_tokens} tokens)")

            return {
                "mode": "extract",
                "extracted_data": extracted_data,
                "path_used": extraction_path,
                "size_chars": size_chars,
                "estimated_tokens": size_tokens,
            }

        else:
            # Should never reach here due to Literal type, but just in case
            raise ToolError(f"Invalid mode: {mode}. Must be 'summary' or 'extract'")

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error fetching workflow metadata: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to fetch metadata for workflow {workflow_id} in submission {submission_id}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_workflow_logs(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Submission identifier (UUID)"],
    workflow_id: Annotated[str, "Workflow identifier (UUID)"],
    ctx: Context,
    fetch_content: Annotated[
        bool,
        "Whether to fetch actual log content from GCS (default: False, returns URLs only)",
    ] = False,
    truncate: Annotated[
        bool,
        "Whether to truncate log content (default: True when fetch_content=True)",
    ] = True,
    max_chars: Annotated[
        int,
        "Maximum characters per log file when truncating (default: 25000)",
    ] = 25000,
) -> dict[str, Any]:
    """Get workflow execution logs and task status.

    By default, returns stderr and stdout log file locations (Google Cloud Storage URLs)
    from the workflow metadata for each task execution.

    With fetch_content=True, fetches the actual log content from GCS. Logs are truncated
    by default using a smart strategy (first 5K + last 20K chars) to keep error messages
    while providing context. Set truncate=False to get full logs.

    **CONTEXT WARNING FOR SCATTERED WORKFLOWS:**
    If the workflow uses scatter/gather with many shards (50+), fetching all log content
    can quickly exhaust LLM context. Recommended approach:
    1. First call with fetch_content=False to get URLs only (fast, small response)
    2. Use get_job_metadata in summary mode to identify which tasks/shards failed
    3. Then fetch content only for the specific failed tasks you need to debug

    This tool is useful for:
    - Debugging workflow failures (fetch stderr with truncation)
    - Getting GCS paths to log files for external analysis
    - Seeing execution status and retry attempts for each task

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The submission UUID containing this workflow
        workflow_id: The workflow UUID to get logs for
        fetch_content: Whether to fetch actual log content from GCS
        truncate: Whether to apply smart truncation to logs (ignored if fetch_content=False)
        max_chars: Maximum characters per log when truncating

    Returns:
        Dictionary containing:
        - workflow_id: The workflow UUID
        - workflow_name: Name of the workflow
        - status: Workflow execution status
        - logs: Dictionary mapping task names to their log info. Each entry has
          stderr_url / stdout_url, and when fetch_content=True also stderr /
          stdout. A fetch that failed sets those to null and adds
          stderr_error / stdout_error with the reason, so "the content is gone"
          is distinguishable from "content was not requested". Terra purges
          workflow intermediates, so a 404 is ordinary on old submissions.
        - fetch_content: Whether content was fetched (for clarity)

    **SUBWORKFLOWS:**
    When a WDL workflow calls a subworkflow, the subworkflow gets its own workflow ID
    (visible in parent metadata under `calls.<subworkflow_name>[*].subWorkflowId`).
    You can use subworkflow IDs directly as the `workflow_id` parameter to inspect
    or debug subworkflows independently.
    """
    try:
        await ctx.info(f"Fetching log locations for workflow {workflow_id}")

        # Get workflow metadata, excluding verbose fields we don't need for logs
        # Note: include_key doesn't work as expected in FISS API (returns empty calls dict)
        # so we use exclude_key instead
        response = fapi.get_workflow_metadata(
            workspace_namespace,
            workspace_name,
            submission_id,
            workflow_id,
            exclude_key=[
                "commandLine",
                "submittedFiles",
                "callCaching",
                "executionEvents",
                "workflowProcessingEvents",
                "backendLabels",
            ],
        )

        if response.status_code == 404:
            raise ToolError(
                f"Workflow '{workflow_id}' not found in submission '{submission_id}' "
                f"for workspace '{workspace_namespace}/{workspace_name}'. "
                "Please verify the workflow ID and submission ID are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workflow."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch workflow logs (HTTP {response.status_code}). "
                "Please check the workspace and workflow IDs."
            )

        metadata = response.json()
        calls = metadata.get("calls", {})

        # Extract log URLs and execution info from each task/call
        logs_by_task: dict[str, Any] = {}

        for task_name, task_executions in calls.items():
            for i, execution in enumerate(task_executions):
                # Get stderr and stdout URLs
                stderr_url = execution.get("stderr", "")
                stdout_url = execution.get("stdout", "")

                # Create unique task key for multiple attempts
                task_key = f"{task_name}[{i}]" if len(task_executions) > 1 else task_name

                log_entry: dict[str, Any] = {
                    "stderr_url": stderr_url,
                    "stdout_url": stdout_url,
                    "status": execution.get("executionStatus", "Unknown"),
                    "attempt": execution.get("attempt", 1),
                    "shard": execution.get("shardIndex", -1),
                }

                # Fetch actual log content if requested
                if fetch_content:
                    await ctx.info(f"Fetching log content for task {task_key}")

                    # Fetch stderr
                    if stderr_url:
                        stderr_content, stderr_error = await _fetch_gcs_log(stderr_url, ctx)
                        if stderr_content is not None:
                            if truncate:
                                stderr_content, was_truncated = _truncate_log_content(
                                    stderr_content, max_chars
                                )
                                log_entry["stderr_truncated"] = was_truncated
                            log_entry["stderr"] = stderr_content
                        else:
                            # Say so explicitly: an absent key reads as "content
                            # was never requested", a different problem entirely.
                            log_entry["stderr"] = None
                            log_entry["stderr_error"] = stderr_error

                    # Fetch stdout
                    if stdout_url:
                        stdout_content, stdout_error = await _fetch_gcs_log(stdout_url, ctx)
                        if stdout_content is not None:
                            if truncate:
                                stdout_content, was_truncated = _truncate_log_content(
                                    stdout_content, max_chars
                                )
                                log_entry["stdout_truncated"] = was_truncated
                            log_entry["stdout"] = stdout_content
                        else:
                            log_entry["stdout"] = None
                            log_entry["stdout_error"] = stdout_error

                logs_by_task[task_key] = log_entry

        await ctx.info(f"Successfully retrieved log information for {len(logs_by_task)} tasks")

        return {
            "workflow_id": workflow_id,
            "workflow_name": metadata.get("workflowName", ""),
            "status": metadata.get("status", "Unknown"),
            "task_count": len(logs_by_task),
            "logs": logs_by_task,
            "fetch_content": fetch_content,
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error fetching workflow logs: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to fetch logs for workflow {workflow_id} in submission {submission_id}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


# ===== GCS Read-Only Tools =====


async def _get_one_entity(
    workspace_namespace: str,
    workspace_name: str,
    entity_type: str,
    entity_name: str,
    columns: list[str] | None,
    ctx: Context,
) -> dict[str, Any]:
    """Fetch exactly one entity by id, shaped like a one-row get_entities page.

    Uses the single-entity endpoint rather than entityQuery's filterTerms,
    because "does this row exist" must not depend on a substring search: a
    filter that does not match the id would report a present row as missing,
    which is how a pre-submission safety check turns into a wrong answer.
    """
    await ctx.info(
        f"Fetching entity '{entity_name}' of type '{entity_type}' from "
        f"{workspace_namespace}/{workspace_name}"
    )
    response = fapi.get_entity(workspace_namespace, workspace_name, entity_type, entity_name)

    if response.status_code == 404:
        # Absent, not an error: the caller asked whether it is there.
        await ctx.info(f"No entity '{entity_name}' of type '{entity_type}'")
        return {
            "entity_type": entity_type,
            "count": 0,
            "entities": [],
            "page": 1,
            "page_size": 1,
            "total_pages": 0,
            "has_more": False,
            "total_entities": None,
            "matching_entities": 0,
            "columns": columns,
            "entity_name": entity_name,
            "note": (
                f"No row named '{entity_name}' in table '{entity_type}'. A wrong "
                "entity_type or workspace reports the same way; "
                "get_workspace_data_tables lists the tables that exist."
            ),
        }
    if response.status_code == 403:
        raise ToolError(
            f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
            "You may not have permission to view this workspace."
        )
    if response.status_code != 200:
        await _log_error(ctx, f"FISS API returned status {response.status_code}: {response.text}")
        raise ToolError(
            f"Failed to fetch entity '{entity_name}' (HTTP {response.status_code}). "
            f"Details: {response.text}"
        )

    entity = response.json()
    if columns:
        wanted = set(columns)
        entity["attributes"] = {
            name: value
            for name, value in (entity.get("attributes") or {}).items()
            if name in wanted
        }

    return {
        "entity_type": entity_type,
        "count": 1,
        "entities": [entity],
        "page": 1,
        "page_size": 1,
        "total_pages": 1,
        "has_more": False,
        "total_entities": None,
        "matching_entities": 1,
        "columns": columns,
        "entity_name": entity_name,
    }


def _parse_gcs_uri(uri: str) -> tuple[str, str]:
    """Parse a gs:// URI into (bucket, blob_name).

    Args:
        uri: GCS URI like gs://bucket/path/to/file or gs://bucket

    Returns:
        Tuple of (bucket_name, blob_name). blob_name is "" for bucket-only URIs.

    Raises:
        ToolError: If URI is malformed
    """
    if not uri or not isinstance(uri, str):
        raise ToolError(f"Invalid GCS URI: must be a non-empty string, got {type(uri).__name__}")
    if not uri.startswith("gs://"):
        raise ToolError(f"Invalid GCS URI '{uri}': must start with 'gs://'")

    rest = uri[5:]
    if not rest or rest.startswith("/"):
        raise ToolError(f"Invalid GCS URI '{uri}': missing bucket name")

    parts = rest.split("/", 1)
    bucket = parts[0]
    blob_name = parts[1] if len(parts) == 2 else ""

    if not bucket:
        raise ToolError(f"Invalid GCS URI '{uri}': missing bucket name")

    try:
        gcs.validate_bucket(bucket)
    except ValueError as exc:
        raise ToolError(f"Invalid GCS URI '{uri}': {exc}") from exc

    return bucket, blob_name


@mcp.tool()
async def list_gcs_objects(
    gcs_uri: Annotated[str, "GCS URI to list. Format: gs://bucket or gs://bucket/prefix"],
    ctx: Context,
    max_results: Annotated[int, "Maximum number of objects to return"] = 100,
    recursive: Annotated[
        bool,
        "If True, list recursively. If False, list only immediate children (treats / as delimiter)",
    ] = True,
) -> dict[str, Any]:
    """List objects in a GCS bucket or under a prefix.

    Lists objects (files) in a Google Cloud Storage bucket, optionally filtered
    by a prefix. This is the GCS equivalent of `ls` on a directory.

    Authentication uses Google Application Default Credentials (ADC) - same as
    the FISS API. The caller must have read access to the target bucket.

    Common use cases:
    - Explore a workspace bucket to find workflow outputs
    - List input files in a reference data bucket before launching a workflow
    - Verify expected files were produced by a workflow run

    Cost note: GCS list operations are cheap (~$0.05 per 10,000 requests) but
    egress costs apply if the bucket is in a different region.

    Args:
        gcs_uri: GCS URI like gs://my-bucket or gs://my-bucket/some/prefix/
        max_results: Maximum number of objects to return (default: 100)
        recursive: If True (default), list all objects recursively. If False,
            list only immediate children (uses / as a delimiter, similar to ls).

    Returns:
        Dictionary with:
        - uri: The queried URI
        - bucket: Bucket name
        - prefix: Prefix used for filtering (empty if listing whole bucket)
        - objects: List of object dicts (name, size, content_type, updated, md5_hash)
        - prefixes: List of "subdirectory" prefixes (only populated when recursive=False)
        - truncated: True if more objects exist beyond max_results
    """
    try:
        bucket_name, prefix = _parse_gcs_uri(gcs_uri)
        await ctx.info(
            f"Listing objects in gs://{bucket_name}/{prefix} "
            f"(max {max_results}, recursive={recursive})"
        )

        listing = gcs.list_objects(bucket_name, prefix, max_results, None if recursive else "/")
        objects = listing["objects"]
        prefixes = listing["prefixes"]

        await ctx.info(f"Listed {len(objects)} objects, {len(prefixes)} prefixes")

        return {
            "uri": gcs_uri,
            "bucket": bucket_name,
            "prefix": prefix,
            "objects": objects,
            "prefixes": prefixes,
            "truncated": listing["truncated"],
        }

    except ToolError:
        raise
    except NotFound:
        raise ToolError(f"Bucket or prefix not found: {gcs_uri}")
    except Forbidden:
        raise ToolError(_gcs_denied_message(gcs_uri))
    except Exception as e:
        err_name = type(e).__name__
        err_msg = str(e)
        print_msg = (
            f"Failed to list GCS objects in {gcs_uri} "
            f"({gcs.active_backend()} backend): {err_name}: {err_msg}"
        )
        await _log_error(ctx, print_msg)
        raise ToolError(print_msg)


@mcp.tool()
async def get_gcs_object_metadata(
    gcs_uri: Annotated[str, "GCS URI like gs://bucket/path/to/file"],
    ctx: Context,
) -> dict[str, Any]:
    """Get metadata for a single GCS object.

    Returns size, content type, hashes, timestamps, and other metadata for a
    file in Google Cloud Storage. Does NOT download the file content.

    Common use cases:
    - Check file size before deciding to download (avoid bandwidth costs)
    - Verify content type (text vs binary)
    - Confirm a file exists at a given URI
    - Compare md5 hashes for integrity checking

    Args:
        gcs_uri: GCS URI like gs://bucket/path/to/file

    Returns:
        Dictionary with:
        - uri, bucket, name: URI components
        - size: Size in bytes
        - content_type: MIME type
        - md5_hash, crc32c: Checksums (base64)
        - time_created, updated: Timestamps (ISO 8601)
        - generation, metageneration: GCS generation numbers
        - storage_class: e.g. STANDARD, NEARLINE
        - custom_metadata: User-set metadata dict (empty if none)
    """
    try:
        bucket_name, blob_name = _parse_gcs_uri(gcs_uri)
        if not blob_name:
            raise ToolError(
                f"URI '{gcs_uri}' refers to a bucket, not an object. Include an object path."
            )

        await ctx.info(f"Fetching metadata for {gcs_uri}")

        info = gcs.stat_object(bucket_name, blob_name)

        if info is None:
            raise ToolError(f"Object not found: {gcs_uri}")

        return {"uri": gcs_uri, "bucket": bucket_name, **info}

    except ToolError:
        raise
    except NotFound:
        raise ToolError(f"Bucket or prefix not found: {gcs_uri}")
    except Forbidden:
        raise ToolError(_gcs_denied_message(gcs_uri))
    except Exception as e:
        err_name = type(e).__name__
        err_msg = str(e)
        print_msg = (
            f"Failed to get metadata for {gcs_uri} "
            f"({gcs.active_backend()} backend): {err_name}: {err_msg}"
        )
        await _log_error(ctx, print_msg)
        raise ToolError(print_msg)


@mcp.tool()
async def read_gcs_object(
    gcs_uri: Annotated[str, "GCS URI like gs://bucket/path/to/file"],
    ctx: Context,
    max_bytes: Annotated[int, "Maximum bytes to read (cap to prevent context overflow)"] = 100_000,
    offset: Annotated[int, "Byte offset to start reading from (default 0)"] = 0,
) -> dict[str, Any]:
    """Read a portion of a GCS object inline.

    Reads up to max_bytes from a GCS object starting at offset. Designed for
    inspecting small files or peeking at the start/middle of large files.
    Use download_gcs_file to fetch a whole file to disk.

    Content handling:
    - Text content (utf-8 decodable) is returned as a string in 'content'.
    - Binary content (gzip, BAM, etc.) is base64-encoded in 'content_base64'.
      The caller can decode locally and process (e.g. gunzip a partial read).

    Cost note: GCS egress charges apply per byte downloaded.

    Boundary condition note: a byte-range read can split a multi-byte UTF-8 char at the
    offset/max_bytes boundary, yielding a UnicodeDecodeError.  This will silently route
    a text file into binary file handling because of the broken unicode char.

    Args:
        gcs_uri: GCS URI like gs://bucket/path/to/file
        max_bytes: Hard cap on bytes read (default 100_000 / 100 KB).
            Tool will not exceed this regardless of file size.
        offset: Byte offset to start at (default 0, i.e. file start).
            Useful for reading the middle of a large file.

    Returns:
        Dictionary with:
        - uri: Source URI
        - size: Full file size in bytes
        - bytes_read: Actual bytes returned
        - offset: Offset used
        - truncated: True if file is larger than offset+max_bytes
        - encoding: "utf-8" or "base64" depending on content type
        - content: Text content (only present when encoding="utf-8")
        - content_base64: Base64-encoded bytes (only present when encoding="base64")
        - content_type: MIME type from GCS
    """

    try:
        bucket_name, blob_name = _parse_gcs_uri(gcs_uri)
        if not blob_name:
            raise ToolError(
                f"URI '{gcs_uri}' refers to a bucket, not an object. Include an object path."
            )
        if max_bytes <= 0:
            raise ToolError(f"max_bytes must be positive, got {max_bytes}")
        if offset < 0:
            raise ToolError(f"offset must be non-negative, got {offset}")

        await ctx.info(f"Reading {gcs_uri} (offset={offset}, max_bytes={max_bytes})")

        info = gcs.stat_object(bucket_name, blob_name)

        if info is None:
            raise ToolError(f"Object not found: {gcs_uri}")

        size = info["size"] or 0
        content_type = info["content_type"]

        if offset >= size:
            return {
                "uri": gcs_uri,
                "size": size,
                "bytes_read": 0,
                "offset": offset,
                "truncated": False,
                "encoding": "utf-8",
                "content": "",
                "content_type": content_type,
            }

        end = offset + max_bytes - 1
        data = gcs.read_range(bucket_name, blob_name, offset, end, info["generation"])
        bytes_read = len(data)
        truncated = (offset + bytes_read) < size

        try:
            text = data.decode("utf-8")
            return {
                "uri": gcs_uri,
                "size": size,
                "bytes_read": bytes_read,
                "offset": offset,
                "truncated": truncated,
                "encoding": "utf-8",
                "content": text,
                "content_type": content_type,
            }
        except UnicodeDecodeError:
            return {
                "uri": gcs_uri,
                "size": size,
                "bytes_read": bytes_read,
                "offset": offset,
                "truncated": truncated,
                "encoding": "base64",
                "content_base64": base64.b64encode(data).decode("ascii"),
                "content_type": content_type,
            }

    except ToolError:
        raise
    except NotFound:
        raise ToolError(f"Bucket or prefix not found: {gcs_uri}")
    except Forbidden:
        raise ToolError(_gcs_denied_message(gcs_uri))
    except Exception as e:
        err_name = type(e).__name__
        err_msg = str(e)
        print_msg = (
            f"Failed to read GCS object {gcs_uri} "
            f"({gcs.active_backend()} backend): {err_name}: {err_msg}"
        )
        await _log_error(ctx, print_msg)
        raise ToolError(print_msg)


@mcp.tool()
async def download_gcs_file(
    gcs_uri: Annotated[str, "Source gs:// URI like gs://bucket/path/to/file"],
    local_path: Annotated[str, "Absolute local destination path"],
    ctx: Context,
    overwrite: Annotated[bool, "Overwrite local file if it exists (default False)"] = False,
    skip_disk_check: Annotated[
        bool, "Skip the 90% free-disk-space safety check (default False)"
    ] = False,
) -> dict[str, Any]:
    """Download a complete GCS file to local disk.

    Streams a whole file from GCS to the local filesystem. Suitable for files
    that won't fit in the context window (BAMs, FASTQs, large VCFs).

    Safety:
    - Refuses to write if local_path already exists unless overwrite=True.
    - Refuses to write if download would consume more than 90% of free disk
      space at the destination, unless skip_disk_check=True.
    - Transfers to a temporary file alongside the destination and renames it
      only after the size is verified against GCS metadata, so a failed or
      short transfer never leaves a partial file at local_path.
    - Auto-creates parent directories (os.makedirs exist_ok=True).

    Cost note: GCS egress charges apply per byte downloaded. Large files cost
    real money. Check object metadata first if size is unknown.

    Args:
        gcs_uri: Source URI like gs://bucket/path/to/file
        local_path: Absolute destination path. Parent directories created if needed.
        overwrite: If True, overwrite existing local file. Default False.
        skip_disk_check: If True, bypass the disk-free safety check. Default False.
            Use only when you've verified there's enough space.

    Returns:
        Dictionary with:
        - source_uri: Source GCS URI
        - local_path: Final local path
        - bytes_downloaded: File size on disk
        - md5_hash: GCS-reported md5
        - content_type: MIME type from GCS
    """
    import os
    import shutil
    import tempfile

    try:
        bucket_name, blob_name = _parse_gcs_uri(gcs_uri)
        if not blob_name:
            raise ToolError(
                f"URI '{gcs_uri}' refers to a bucket, not an object. Include an object path."
            )

        if not os.path.isabs(local_path):
            raise ToolError(f"local_path must be absolute, got '{local_path}'")

        if os.path.exists(local_path) and not overwrite:
            raise ToolError(
                f"Local path '{local_path}' already exists. Pass overwrite=True to replace."
            )

        await ctx.info(f"Preparing download {gcs_uri} -> {local_path}")

        info = gcs.stat_object(bucket_name, blob_name)

        if info is None:
            raise ToolError(f"Object not found: {gcs_uri}")

        size = info["size"] or 0

        parent = os.path.dirname(local_path)
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
            await ctx.info(f"Created parent directory {parent}")

        if not skip_disk_check and size > 0:
            check_dir = parent if parent and os.path.exists(parent) else "/"
            free = shutil.disk_usage(check_dir).free
            if size > free * 0.9:
                raise ToolError(
                    f"Download would consume more than 90% of free disk space "
                    f"({size:,} bytes vs {free:,} free at {check_dir}). "
                    "Free space first or pass skip_disk_check=True to override."
                )

        await ctx.info(f"Downloading {size:,} bytes from {gcs_uri}")

        # Transfer into a sibling temp file and rename on success, so a stream
        # that dies mid-download cannot leave a truncated file at local_path
        # (which a later retry would refuse, or overwrite=True would have
        # already clobbered). Pinned to the generation whose size was checked.
        handle, temp_path = tempfile.mkstemp(
            dir=parent, prefix=f".{os.path.basename(local_path)}.", suffix=".partial"
        )
        os.close(handle)
        try:
            gcs.download(bucket_name, blob_name, temp_path, info["generation"])

            actual_size = os.path.getsize(temp_path)
            if size > 0 and actual_size != size:
                raise ToolError(
                    f"Downloaded size {actual_size} does not match expected {size}. "
                    "Partial file discarded."
                )

            # mkstemp creates the file 0600. Downloads used to go through a
            # normal open() and honour the umask, so restore that: a file
            # fetched into a shared directory has to stay readable there.
            umask = os.umask(0)
            os.umask(umask)
            os.chmod(temp_path, 0o666 & ~umask)

            if overwrite:
                os.replace(temp_path, local_path)
            else:
                # os.replace would silently clobber a file that appeared during
                # the transfer, so publish in a way that fails if the
                # destination now exists.
                raced = ToolError(
                    f"Local path '{local_path}' was created while the download was "
                    "in progress. Pass overwrite=True to replace it."
                )
                try:
                    os.link(temp_path, local_path)
                except FileExistsError:
                    raise raced from None
                except OSError:
                    # Hard links are unavailable on SMB, exFAT and some FUSE
                    # mounts, where the destination may well live. An exclusive
                    # create plus a copy keeps the same no-clobber guarantee.
                    try:
                        destination = os.open(
                            local_path,
                            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                            0o666 & ~umask,
                        )
                    except FileExistsError:
                        raise raced from None
                    with open(destination, "wb") as target, open(temp_path, "rb") as source:
                        shutil.copyfileobj(source, target)
                os.remove(temp_path)
        except BaseException:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise

        await ctx.info(f"Successfully downloaded {actual_size:,} bytes to {local_path}")

        return {
            "source_uri": gcs_uri,
            "local_path": local_path,
            "bytes_downloaded": actual_size,
            "md5_hash": info["md5_hash"],
            "content_type": info["content_type"],
        }

    except ToolError:
        raise
    except NotFound:
        raise ToolError(f"Bucket or prefix not found: {gcs_uri}")
    except Forbidden:
        raise ToolError(_gcs_denied_message(gcs_uri))
    except Exception as e:
        err_name = type(e).__name__
        err_msg = str(e)
        print_msg = (
            f"Failed to download GCS file {gcs_uri} "
            f"({gcs.active_backend()} backend): {err_name}: {err_msg}"
        )
        await _log_error(ctx, print_msg)
        raise ToolError(print_msg)


# ===== Phase 2: Monitoring Tools =====


@mcp.tool()
async def list_submissions(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    ctx: Context,
    limit: Annotated[
        int | None,
        "Maximum number of submissions to return (default: 20, use None for all submissions)",
    ] = 20,
    status: Annotated[
        str | None,
        "Filter by submission status (e.g., 'Succeeded', 'Failed', 'Running', 'Submitted', 'Aborted')",
    ] = None,
    submitter: Annotated[str | None, "Filter by submitter email address"] = None,
    workflow_name: Annotated[str | None, "Filter by workflow/method configuration name"] = None,
) -> list[dict[str, Any]]:
    """List workflow submissions in a Terra workspace with filtering and pagination.

    Returns a list of submissions in the workspace with their status and metadata,
    sorted by submission date (most recent first). By default, returns the most recent
    20 submissions. Use filtering parameters to narrow results by status, submitter,
    or workflow name.

    Each submission represents one or more workflow executions launched together.
    Common workflow to get submission details:
    1. Use list_submissions to find submissions in a workspace
    2. Use get_submission_status to get detailed status for a specific submission
    3. Use get_workflow_logs to debug failed workflows

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        limit: Maximum submissions to return (default: 20, use None for all)
        status: Filter by submission status (Succeeded, Failed, Running, etc.)
        submitter: Filter by submitter email address
        workflow_name: Filter by method configuration name

    Returns:
        List of submission dictionaries containing:
        - submissionId: Unique identifier for the submission
        - status: Current status (Submitted, Running, Succeeded, Failed, Aborted)
        - submissionDate: When the submission was created
        - submitter: Email of the user who submitted
        - methodConfigurationName: Name of the workflow configuration used
        - workflows: Array of workflow details (IDs and statuses)
    """
    try:
        await ctx.info(f"Listing submissions for workspace {workspace_namespace}/{workspace_name}")

        response = fapi.list_submissions(workspace_namespace, workspace_name)

        if response.status_code == 404:
            raise ToolError(
                f"Workspace '{workspace_namespace}/{workspace_name}' not found. "
                "Please verify the workspace namespace and name are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workspace."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to list submissions (HTTP {response.status_code}). "
                "Please check the workspace exists and you have access."
            )

        submissions = response.json()
        await ctx.info(f"Retrieved {len(submissions)} total submissions from API")

        # Sort submissions by date descending (most recent first)
        submissions.sort(key=lambda s: s.get("submissionDate", ""), reverse=True)

        # Apply filters
        filtered_submissions = submissions

        if status:
            filtered_submissions = [s for s in filtered_submissions if s.get("status") == status]
            await ctx.info(
                f"Filtered to {len(filtered_submissions)} submissions with status={status}"
            )

        if submitter:
            filtered_submissions = [
                s for s in filtered_submissions if s.get("submitter") == submitter
            ]
            await ctx.info(
                f"Filtered to {len(filtered_submissions)} submissions from submitter={submitter}"
            )

        if workflow_name:
            filtered_submissions = [
                s for s in filtered_submissions if s.get("methodConfigurationName") == workflow_name
            ]
            await ctx.info(
                f"Filtered to {len(filtered_submissions)} submissions "
                f"with workflow_name={workflow_name}"
            )

        # Apply pagination
        if limit is not None and limit > 0:
            paginated_submissions = filtered_submissions[:limit]
            await ctx.info(
                f"Returning {len(paginated_submissions)} of {len(filtered_submissions)} "
                f"submissions (limit={limit})"
            )
            return paginated_submissions
        else:
            await ctx.info(f"Returning all {len(filtered_submissions)} filtered submissions")
            return filtered_submissions

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error listing submissions: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to list submissions for workspace {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_workflow_outputs(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Submission identifier (UUID)"],
    workflow_id: Annotated[str, "Workflow identifier (UUID)"],
    ctx: Context,
) -> dict[str, Any]:
    """Get the output files and values from a completed workflow.

    Returns the outputs produced by a workflow execution, including file paths (typically
    Google Cloud Storage URLs) and scalar values. This is useful for retrieving results
    after successful workflow completion.

    Common use cases:
    - Retrieve output file locations for downstream analysis
    - Verify workflow produced expected outputs
    - Get workflow result values for validation

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The submission UUID containing this workflow
        workflow_id: The workflow UUID to get outputs for

    Returns:
        Dictionary containing workflow outputs. Structure depends on the WDL workflow
        definition but typically includes:
        - outputs: Dictionary mapping output variable names to their values/paths
        - id: Workflow identifier
        - tasks: Task-level outputs (if available)

    **SUBWORKFLOWS:**
    When a WDL workflow calls a subworkflow, the subworkflow gets its own workflow ID
    (visible in parent metadata under `calls.<subworkflow_name>[*].subWorkflowId`).
    You can use subworkflow IDs directly as the `workflow_id` parameter to inspect
    or debug subworkflows independently.
    """
    try:
        await ctx.info(f"Fetching outputs for workflow {workflow_id} in submission {submission_id}")

        response = fapi.get_workflow_outputs(
            workspace_namespace,
            workspace_name,
            submission_id,
            workflow_id,
        )

        if response.status_code == 404:
            raise ToolError(
                f"Workflow '{workflow_id}' not found in submission '{submission_id}' "
                f"for workspace '{workspace_namespace}/{workspace_name}'. "
                "Please verify the workflow ID and submission ID are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workflow."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch workflow outputs (HTTP {response.status_code}). "
                "Please check the workspace and workflow IDs."
            )

        outputs = response.json()
        await ctx.info(f"Successfully retrieved outputs for workflow {workflow_id}")

        return outputs

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error fetching workflow outputs: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to fetch outputs for workflow {workflow_id} in submission {submission_id}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_workflow_cost(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Submission identifier (UUID)"],
    workflow_id: Annotated[str, "Workflow identifier (UUID)"],
    ctx: Context,
) -> dict[str, Any]:
    """Get cost information for a workflow execution.

    Returns the compute cost for a workflow run. Cost is typically calculated based on
    VM usage, storage, and other Google Cloud Platform resources consumed during execution.

    Note: Cost information may not be immediately available after workflow completion.
    It can take several hours for GCP to process and report final costs.

    Common use cases:
    - Track workflow execution costs for budgeting
    - Compare costs across different workflow configurations
    - Optimize resource usage based on cost analysis

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The submission UUID containing this workflow
        workflow_id: The workflow UUID to get cost for

    Returns:
        Dictionary containing cost information. Typical structure:
        - cost: Estimated cost in USD
        - currency: Currency code (usually "USD")
        - costBreakdown: Detailed breakdown by task or resource type (if available)
        - status: Whether cost calculation is complete or pending

    **SUBWORKFLOWS:**
    When a WDL workflow calls a subworkflow, the subworkflow gets its own workflow ID
    (visible in parent metadata under `calls.<subworkflow_name>[*].subWorkflowId`).
    You can use subworkflow IDs directly as the `workflow_id` parameter to inspect
    or debug subworkflows independently.
    """
    try:
        await ctx.info(f"Fetching cost for workflow {workflow_id} in submission {submission_id}")

        response = fapi.get_workflow_cost(
            workspace_namespace,
            workspace_name,
            submission_id,
            workflow_id,
        )

        if response.status_code == 404:
            raise ToolError(
                f"Workflow '{workflow_id}' not found in submission '{submission_id}' "
                f"for workspace '{workspace_namespace}/{workspace_name}'. "
                "Please verify the workflow ID and submission ID are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workflow."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch workflow cost (HTTP {response.status_code}). "
                "Please check the workspace and workflow IDs."
            )

        cost_data = response.json()
        await ctx.info(f"Successfully retrieved cost information for workflow {workflow_id}")

        return cost_data

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error fetching workflow cost: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to fetch cost for workflow {workflow_id} in submission {submission_id}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_batch_job_status(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Submission identifier (UUID)"],
    workflow_id: Annotated[str, "Workflow identifier (UUID)"],
    task_name: Annotated[
        str,
        "Task name (short or fully qualified, e.g., 'deplete' or 'workflow.deplete')",
    ],
    ctx: Context,
    shard_index: Annotated[
        int | None,
        "Shard index for scattered tasks (default: latest/only shard)",
    ] = None,
    attempt: Annotated[
        int | None,
        "Attempt number (default: latest attempt)",
    ] = None,
) -> dict[str, Any]:
    """Get Google Batch job status for debugging infrastructure failures.

    When Terra workflows fail due to infrastructure issues (docker pull errors,
    VM provisioning, preemption), error details are NOT in standard GCS stderr logs.
    This tool retrieves those details from the Google Batch API.

    **CONTEXT SIZE:** Response is typically 2-3K tokens. Safe to call without
    context exhaustion concerns.

    **RECOMMENDED DEBUGGING WORKFLOW:**
    1. get_submission_status -> identify failed workflows
    2. get_job_metadata (summary mode) -> identify failed tasks
    3. get_workflow_logs -> check stderr for application errors
    4. get_batch_job_status -> check infrastructure issues if logs don't explain failure

    **Signs you need this tool:**
    - Batch reports exit code 0 but task is marked failed
    - Error says "The job was stopped before the command finished"
    - stderr is empty or very short
    - Task failed instantly (0 seconds runtime)

    **What this tool detects:**
    - Docker image pull failures (rate limits, not found, auth errors)
    - VM preemption events
    - OOM kills (exit code 137)
    - Resource/quota exhaustion
    - Network connectivity issues

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The submission UUID containing this workflow
        workflow_id: The workflow UUID containing the failed task
        task_name: Task name to get status for (short name or fully qualified)
        shard_index: Specific shard for scattered tasks (default: latest/only)
        attempt: Specific attempt number (default: latest attempt)

    Returns:
        Dictionary containing:
        - workflow_id: The workflow UUID
        - task_name: Matched task name (fully qualified)
        - shard_index: The shard index (-1 if not scattered)
        - attempt: The attempt number
        - batch_job: Job details including:
            - job_name: Full GCP resource path
            - job_uid: UID for Cloud Logging queries
            - status: QUEUED, SCHEDULED, RUNNING, SUCCEEDED, or FAILED
            - timing: {run_duration, pre_run_duration} - run time vs queue/setup time
            - resources: {machine_type, cpu, memory_mib, boot_disk_mib, data_disks_mib}
            - status_events: List of state transitions with timestamps
            - task_counts: Count of tasks by status
        - detected_issues: Auto-detected issues with severity and suggestions
        - summary: Human-readable one-line summary
        - cloud_logging_query: Ready-to-use gcloud command for deeper debugging

    **SUBWORKFLOWS:**
    When a WDL workflow calls a subworkflow, the subworkflow gets its own workflow ID
    (visible in parent metadata under `calls.<subworkflow_name>[*].subWorkflowId`).
    You can use subworkflow IDs directly as the `workflow_id` parameter to inspect
    or debug subworkflows independently.
    """
    try:
        await ctx.info(
            f"Fetching Batch job status for task '{task_name}' in workflow {workflow_id}"
        )

        # Step 1: Fetch workflow metadata to get the jobId
        # Exclude large fields we don't need
        response = fapi.get_workflow_metadata(
            workspace_namespace,
            workspace_name,
            submission_id,
            workflow_id,
            exclude_key=["submittedFiles", "inputs", "outputs"],
        )

        if response.status_code == 404:
            raise ToolError(
                f"Workflow '{workflow_id}' not found in submission '{submission_id}' "
                f"for workspace '{workspace_namespace}/{workspace_name}'. "
                "Please verify the workflow ID and submission ID are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workflow."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(f"Failed to fetch workflow metadata (HTTP {response.status_code}).")

        metadata = response.json()
        workflow_name = metadata.get("workflowName", "")
        calls = metadata.get("calls", {})

        if not calls:
            raise ToolError(
                f"No task executions found in workflow {workflow_id}. "
                "The workflow may not have started executing tasks yet."
            )

        # Step 2: Find the matching task
        # Support both short names ("deplete") and fully qualified ("workflow.deplete")
        matched_task_name = None
        task_executions = None

        # First try exact match
        if task_name in calls:
            matched_task_name = task_name
            task_executions = calls[task_name]
        else:
            # Try with workflow prefix
            qualified_name = f"{workflow_name}.{task_name}"
            if qualified_name in calls:
                matched_task_name = qualified_name
                task_executions = calls[qualified_name]
            else:
                # Search for partial match
                for call_name in calls:
                    if call_name.endswith(f".{task_name}"):
                        matched_task_name = call_name
                        task_executions = calls[call_name]
                        break

        if matched_task_name is None:
            available_tasks = list(calls.keys())[:10]
            raise ToolError(
                f"Task '{task_name}' not found in workflow. "
                f"Available tasks: {available_tasks}"
                f"{'...' if len(calls) > 10 else ''}"
            )

        # Step 3: Select the correct shard and attempt
        if not task_executions:
            raise ToolError(f"No executions found for task '{matched_task_name}'")

        # Filter by shard if specified
        if shard_index is not None:
            shard_executions = [
                ex for ex in task_executions if ex.get("shardIndex", -1) == shard_index
            ]
            if not shard_executions:
                available_shards = sorted(set(ex.get("shardIndex", -1) for ex in task_executions))
                raise ToolError(
                    f"Shard index {shard_index} not found for task '{matched_task_name}'. "
                    f"Available shards: {available_shards}"
                )
            task_executions = shard_executions

        # Select by attempt (default to latest)
        if attempt is not None:
            attempt_executions = [ex for ex in task_executions if ex.get("attempt", 1) == attempt]
            if not attempt_executions:
                available_attempts = sorted(set(ex.get("attempt", 1) for ex in task_executions))
                raise ToolError(
                    f"Attempt {attempt} not found for task '{matched_task_name}'. "
                    f"Available attempts: {available_attempts}"
                )
            execution = attempt_executions[0]
        else:
            # Use the last execution (latest attempt)
            execution = task_executions[-1]

        actual_shard = execution.get("shardIndex", -1)
        actual_attempt = execution.get("attempt", 1)

        # Step 4: Extract the Batch job ID
        job_id = _extract_batch_job_id(execution)

        if not job_id:
            # List available fields for debugging
            available_fields = list(execution.keys())[:15]
            raise ToolError(
                f"No Batch job ID found for task '{matched_task_name}' "
                f"(shard={actual_shard}, attempt={actual_attempt}). "
                f"This task may have been run on a different backend. "
                f"Available metadata fields: {available_fields}"
            )

        await ctx.info(f"Found Batch job ID: {job_id}")

        # Step 5: Query Google Batch API
        try:
            client = _get_batch_client()
            batch_job = client.get_job(name=job_id)
        except Exception as e:
            error_str = str(e).lower()
            if "not found" in error_str or "404" in error_str:
                raise ToolError(
                    f"Batch job not found: {job_id}. "
                    "The job may have been deleted (retention: 60 days) "
                    "or the job ID is incorrect."
                )
            elif "permission" in error_str or "403" in error_str:
                raise ToolError(
                    f"Permission denied to access Batch job: {job_id}. "
                    "Check your GCP project permissions."
                )
            else:
                await _log_error(ctx, f"Batch API error: {type(e).__name__}: {e}")
                raise ToolError(f"Failed to fetch Batch job status: {type(e).__name__}: {e}")

        # Step 6: Parse and analyze results
        parsed_status = _parse_batch_job_status(batch_job)
        detected_issues = _detect_batch_issues(parsed_status["status_events"])

        # Generate summary
        status = parsed_status["status"]
        issue_summary = ""
        if detected_issues:
            issue_types = [issue["issue_type"] for issue in detected_issues]
            issue_summary = f" Issues detected: {', '.join(issue_types)}"

        summary = f"Batch job {status}.{issue_summary}"

        # Generate Cloud Logging query command
        job_uid = parsed_status.get("job_uid", "")
        # Extract project from job_id path
        project_match = re.search(r"projects/([^/]+)/", job_id)
        project = project_match.group(1) if project_match else "<PROJECT>"

        cloud_logging_query = (
            f'gcloud logging read \'labels.job_uid="{job_uid}" '
            f'AND logName:"batch_agent_logs"\' '
            f"--project={project} --limit=50 --format=json"
        )

        return {
            "workflow_id": workflow_id,
            "task_name": matched_task_name,
            "shard_index": actual_shard if actual_shard >= 0 else None,
            "attempt": actual_attempt,
            "batch_job": parsed_status,
            "detected_issues": detected_issues,
            "summary": summary,
            "cloud_logging_query": cloud_logging_query,
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error fetching Batch job status: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to fetch Batch job status for task '{task_name}' in workflow {workflow_id}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


# ===== Phase 3: Workflow Management Tools =====


@mcp.tool()
async def get_entities(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    entity_type: Annotated[str, "Entity type to retrieve (e.g., 'sample', 'participant')"],
    ctx: Context,
    columns: Annotated[
        list[str] | None,
        "Attribute names to return, e.g. ['cram_path', 'cram_index']. "
        "Omit to return every column, which on a wide table is rarely what you want. "
        "Available names come from get_workspace_data_tables.",
    ] = None,
    page: Annotated[int, "1-indexed page number"] = 1,
    page_size: Annotated[int, "Rows per page, 1 to 1000"] = 100,
    entity_name: Annotated[
        str | None,
        "Fetch exactly this one row by its entity name, the table's id column. "
        "The definitive existence check: an exact lookup, not a text search, and "
        "a missing row comes back as an empty result rather than an error.",
    ] = None,
    filter_terms: Annotated[
        str | None,
        "Space-separated text matched against the rows. A substring search, so "
        "use entity_name when you know the exact id you want.",
    ] = None,
    max_response_bytes: Annotated[
        int,
        "Refuse pages whose JSON exceeds this size, with advice on narrowing the "
        "query. 0 disables the check.",
    ] = DEFAULT_MAX_ENTITY_RESPONSE_BYTES,
) -> dict[str, Any]:
    """Read one page of rows from a Terra data table.

    Entities are rows in Terra data tables and are used as workflow inputs. This
    tool returns a single page, so it is safe on tables of any size.

    **Fetch the narrowest thing that answers the question.** A realistic table
    can be thousands of rows by a hundred-plus columns, which neither Terra nor
    a context window handles well:

    0. Checking whether one specific row exists, or reading it? Pass
       `entity_name`. That is an exact lookup by the table's id, so an empty
       result means the row genuinely is not there. Never conclude that from a
       page of results or from `filter_terms`, which is a substring search.
    1. Call get_workspace_data_tables first. It reports each table's row count
       and its column names.
    2. Pass `columns` with only the attributes you need. This is the difference
       that matters most on a wide table: on a real 163-column table, one page
       of 100 rows is 1.08 MB with every column and 28 KB with two. Pages over
       `max_response_bytes` are refused rather than returned.
    3. Looking for specific rows? Pass `filter_terms` instead of paging through
       the table to find them.
    4. Need everything? Page with `page` and `page_size`, using `total_pages`
       from the response, and stop as soon as you have what you need.

    Common use cases:
    - Read two path columns for a set of samples to launch a workflow
    - Find one row by sample name with filter_terms
    - Inspect a table's shape before deciding what to pull

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        entity_type: The entity type to retrieve (matches data table name)
        entity_name: Exact entity id to fetch. Returns 0 or 1 rows and ignores
            page, page_size and filter_terms.
        columns: Attribute names to include. None returns all attributes.
        page: 1-indexed page number (default 1)
        page_size: Rows per page, 1 to 1000 (default 100)
        filter_terms: Space-separated text to match rows against
        max_response_bytes: Reject a page whose JSON exceeds this size, rather
            than returning it (default 250,000; 0 disables). A wide table
            returns about 1 MB per 100 rows when no columns are selected.

    Returns:
        Dictionary containing:
        - entity_type: The entity type requested
        - count: Number of entities on this page
        - entities: List of entity objects with name, entityType, and attributes
        - page, page_size: The page returned
        - total_pages: Pages available at this page_size
        - has_more: True if further pages exist
        - total_entities: Rows in the table, before any filter_terms
        - matching_entities: Rows matching filter_terms (equal to total_entities
          when no filter is given)
        - columns: The column selection applied, or None if all were returned
    """
    try:
        # An empty list selects nothing, which Terra reads as "every attribute";
        # normalise so the request and the echoed `columns` field agree.
        columns = columns or None

        if page < 1:
            raise ToolError(f"page must be 1 or greater, got {page}")
        if not 1 <= page_size <= MAX_ENTITY_PAGE_SIZE:
            raise ToolError(
                f"page_size must be between 1 and {MAX_ENTITY_PAGE_SIZE}, got {page_size}"
            )

        if entity_name:
            return await _get_one_entity(
                workspace_namespace, workspace_name, entity_type, entity_name, columns, ctx
            )

        await ctx.info(
            f"Fetching page {page} ({page_size} rows) of '{entity_type}' from "
            f"{workspace_namespace}/{workspace_name}"
            + (f", columns={columns}" if columns else ", all columns")
        )

        # entityQuery, not the unpaginated entities endpoint: that one returns
        # every row of every column in one response and times out on real tables.
        response = fapi.get_entities_query(
            workspace_namespace,
            workspace_name,
            entity_type,
            page=page,
            page_size=page_size,
            filter_terms=filter_terms,
            fields=",".join(columns) if columns else None,
        )

        if response.status_code == 400:
            raise ToolError(
                f"Terra rejected the query for '{entity_type}' (HTTP 400). "
                "A column name that does not exist on the table is the usual cause; "
                "get_workspace_data_tables lists the valid names. "
                f"Details: {response.text}"
            )
        elif response.status_code == 404:
            raise ToolError(
                f"Workspace '{workspace_namespace}/{workspace_name}' or entity type "
                f"'{entity_type}' not found. Please verify the workspace and entity type are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this workspace."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch entities (HTTP {response.status_code}). "
                "Please check the workspace and entity type."
            )

        payload = response.json()
        entities = payload.get("results", [])

        # Terra answers a wide table quickly; it is the volume that is unusable.
        if max_response_bytes and entities:
            response_bytes = len(json.dumps(entities, default=str))
            if response_bytes > max_response_bytes:
                # Terra omits unset attributes per row, so this is the first
                # row's width, not the table's; the table may have more columns.
                attribute_count = len(entities[0].get("attributes", {}))
                raise ToolError(
                    f"This page is {response_bytes:,} bytes, over the "
                    f"{max_response_bytes:,} byte limit: {len(entities)} rows, "
                    f"{attribute_count} attributes on the first row. Narrow the query "
                    "rather than "
                    "loading this into context. Pass columns=[...] with just the "
                    "attributes you need (get_workspace_data_tables lists the names "
                    "for this table), reduce page_size, or raise max_response_bytes "
                    "if you genuinely need all of it."
                )
        metadata = payload.get("resultMetadata") or {}
        total_entities = metadata.get("unfilteredCount")
        matching_entities = metadata.get("filteredCount", total_entities)
        total_pages = metadata.get("filteredPageCount")
        if total_pages is None and isinstance(matching_entities, int):
            total_pages = -(-matching_entities // page_size)  # ceiling division

        await ctx.info(
            f"Retrieved {len(entities)} entities of type '{entity_type}' "
            f"(page {page} of {total_pages if total_pages is not None else '?'})"
        )

        return {
            "entity_type": entity_type,
            "count": len(entities),
            "entities": entities,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
            "has_more": bool(total_pages is not None and page < total_pages),
            "total_entities": total_entities,
            "matching_entities": matching_entities,
            "columns": columns,
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error fetching entities: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to fetch entities of type '{entity_type}' from workspace "
            f"{workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def get_method_config(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    config_namespace: Annotated[str, "Method configuration namespace"],
    config_name: Annotated[str, "Method configuration name"],
    ctx: Context,
) -> dict[str, Any]:
    """Get a method configuration from a Terra workspace.

    Method configurations define how WDL workflows are executed, including:
    - Which WDL version/snapshot to use
    - Input mappings (linking WDL inputs to entity attributes or workspace data)
    - Output mappings (where to store WDL outputs)
    - Root entity type (what type of entities this workflow operates on)

    This is useful for:
    - Verifying the correct WDL version is configured before submission
    - Inspecting input/output mappings
    - Understanding workflow configuration before launching jobs

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        config_namespace: The namespace of the method configuration
        config_name: The name of the method configuration

    Returns:
        Dictionary containing method configuration details:
        - namespace: Configuration namespace
        - name: Configuration name
        - rootEntityType: Entity type this workflow operates on
        - methodRepoMethod: Details about the WDL method (namespace, name, version)
        - inputs: Input mappings (WDL input -> entity attribute)
        - outputs: Output mappings (WDL output -> entity attribute)
    """
    try:
        await ctx.info(
            f"Fetching method configuration '{config_namespace}/{config_name}' "
            f"from workspace {workspace_namespace}/{workspace_name}"
        )

        response = fapi.get_workspace_config(
            workspace_namespace, workspace_name, config_namespace, config_name
        )

        if response.status_code == 404:
            raise ToolError(
                f"Method configuration '{config_namespace}/{config_name}' not found in "
                f"workspace '{workspace_namespace}/{workspace_name}'. "
                "Please verify the configuration namespace and name are correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to view this configuration."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to fetch method configuration (HTTP {response.status_code}). "
                "Please check the workspace and configuration names."
            )

        config = response.json()
        await ctx.info(
            f"Successfully retrieved method configuration '{config_name}' "
            f"(WDL version: {config.get('methodRepoMethod', {}).get('methodVersion', 'unknown')})"
        )

        return config

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error fetching method configuration: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to fetch method configuration '{config_namespace}/{config_name}' "
            f"from workspace {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


def _terra_error_message(response: Any) -> str:
    """Pull Terra's own explanation out of an error response.

    Rawls reports errors as `{"message": ...}`; malformed requests come back as
    `{"400 Bad Request": "<explanation>", "timestamp": ...}`. Fall back to the
    raw text, so the caller always sees why Terra refused.
    """
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        if isinstance(payload.get("message"), str) and payload["message"]:
            return payload["message"]
        for key, value in payload.items():
            if isinstance(value, str) and value and key not in ("source", "timestamp"):
                return value
    text = getattr(response, "text", "")
    return text[:500] if isinstance(text, str) else ""


async def _config_with_validation(payload: Any, ctx: Context, label: str, action: str) -> Any:
    """Flatten Terra's answer to a config create or update.

    Terra answers both with the configuration wrapped alongside what it made of
    the input and output mappings (verified against live Terra). Keep the
    configuration's fields top-level and pass the verdict on as `validation`: a
    configuration with broken mappings is saved all the same, and the caller
    would otherwise only find out when a submission fails. A bare response gets
    no `validation` entry, so no verdict is invented.
    """
    if not (isinstance(payload, dict) and isinstance(payload.get("methodConfiguration"), dict)):
        return payload

    config = dict(payload["methodConfiguration"])
    validation = {
        "invalidInputs": payload.get("invalidInputs") or {},
        "missingInputs": payload.get("missingInputs") or [],
        "extraInputs": payload.get("extraInputs") or [],
        "invalidOutputs": payload.get("invalidOutputs") or {},
    }
    problems = {name: found for name, found in validation.items() if found}
    config["validation"] = {"ok": not problems, **validation}
    if problems:
        await ctx.warning(
            f"Method configuration '{label}' was {action}, but Terra reports problems "
            f"with its mappings: {json.dumps(problems)}"
        )
    return config


@mcp.tool()
async def update_method_config(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    config_namespace: Annotated[str, "Method configuration namespace"],
    config_name: Annotated[str, "Method configuration name"],
    updates: Annotated[
        dict[str, Any],
        "Only the fields to change, e.g. {'inputs': {'wf.reads': 'this.cram'}}. "
        "Everything you leave out is kept as it is.",
    ],
    ctx: Context,
    merge_nested: Annotated[
        bool,
        "True (default): dict fields such as inputs, outputs and methodRepoMethod are "
        "merged key by key, and a key set to null is removed. False: each field you "
        "pass replaces the existing one whole.",
    ] = True,
) -> dict[str, Any]:
    """Change part of a method configuration in a Terra workspace.

    Pass only what you want to change. The tool reads the current configuration,
    applies `updates` to it and saves the result, so fields you do not mention
    are never lost. (Terra's own update call replaces the whole configuration.)

    Typical uses:
    - Point the configuration at a different WDL version before testing
    - Change, add or remove input/output mappings
    - Change the root entity type

    HOW `updates` IS APPLIED

    Each top-level key of `updates` is one field of the configuration:
    `inputs`, `outputs`, `methodRepoMethod`, `rootEntityType`, `prerequisites`.

    With `merge_nested=True` (the default), a field whose value is a dict is
    merged into the existing one key by key:
    - a key you pass is added, or overwrites the existing value
    - a key you do not pass is kept
    - a key you set to null (None) is removed

    With `merge_nested=False`, each field you pass replaces the existing field
    whole. Use this when you want the field to contain exactly what you sent,
    for example to rebuild `inputs` from scratch.

    In both modes a non-dict value (such as `rootEntityType`) simply replaces
    the old one, and fields absent from `updates` are untouched.

    EXAMPLES (the config currently maps inputs `wf.reads` and `wf.reference`)

    Change one input, keep the other:
        updates={"inputs": {"wf.reads": "this.cram"}}
        -> inputs: wf.reads (new value), wf.reference (unchanged)

    Remove one input:
        updates={"inputs": {"wf.reference": None}}
        -> inputs: wf.reads

    Replace all inputs:
        updates={"inputs": {"wf.reads": "this.cram"}}, merge_nested=False
        -> inputs: wf.reads only

    Switch to WDL snapshot 6 of the same method:
        updates={"methodRepoMethod": {"methodVersion": 6}}

    Switch to a different method:
        updates={"methodRepoMethod": {"methodNamespace": "broad",
                 "methodName": "OtherWorkflow", "methodVersion": 2}}

    Input and output values are Terra expressions written as strings:
    `this.attribute`, `workspace.attribute`, or a JSON literal such as
    `"\"some text\""`, `"42"` or `"true"`.

    CHANGING THE WDL VERSION

    A configuration's `methodRepoMethod` includes a `methodUri` that encodes the
    version, and Terra trusts it over `methodVersion`: sent a new version with
    the old URI, Terra answers success and keeps the old version. So whenever
    `updates` contains `methodRepoMethod` without a `methodUri` of its own, the
    tool drops the old URI and Terra resolves the method from its namespace,
    name and version. You never need to pass `methodUri` for a method in the
    Terra methods repository. If the snapshot does not exist, the call fails
    with Terra's message naming it.

    AFTER THE CALL

    Check `validation.ok` in the result. Terra saves a configuration even when
    its mappings are broken (an input pointing at a missing attribute, a
    required input left unmapped, a mapping for an input the new WDL version no
    longer has), and reports that here instead of refusing. This matters most
    after a version change, when the WDL's inputs may have changed.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        config_namespace: The namespace of the method configuration
        config_name: The name of the method configuration
        updates: The fields to change; see above for how they are applied
        merge_nested: Merge dict fields key by key (True, default) or replace
            each passed field whole (False)

    Returns:
        The updated method configuration, plus a `validation` entry with Terra's
        verdict on its input and output mappings:
        - ok: True when Terra found nothing wrong
        - invalidInputs / invalidOutputs: mapping name -> why it is invalid
        - missingInputs: required workflow inputs with no mapping
        - extraInputs: mappings for inputs the workflow does not have
    """
    # Check if write operations are allowed
    await _check_write_access(ctx)

    config_label = f"{config_namespace}/{config_name}"
    workspace_label = f"{workspace_namespace}/{workspace_name}"

    if not isinstance(updates, dict) or not updates:
        raise ToolError(
            "`updates` must be a non-empty dictionary of the configuration fields to "
            "change, for example {'inputs': {'my_workflow.reads': 'this.reads'}}."
        )

    try:
        await ctx.info(
            f"Updating method configuration '{config_label}' in workspace {workspace_label}"
        )

        # Terra's update replaces the configuration; a partial body is rejected
        # with HTTP 400 (issue #24). Read the current one and apply the changes.
        current_response = fapi.get_workspace_config(
            workspace_namespace, workspace_name, config_namespace, config_name
        )

        if current_response.status_code == 404:
            raise ToolError(
                f"Method configuration '{config_label}' not found in "
                f"workspace '{workspace_label}'. "
                "Please verify the configuration namespace and name are correct."
            )
        elif current_response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_label}'. "
                "You may not have permission to read its method configurations."
            )
        elif current_response.status_code != 200:
            await _log_error(
                ctx,
                f"FISS API returned status {current_response.status_code} reading "
                f"'{config_label}': {current_response.text}",
            )
            raise ToolError(
                f"Failed to read method configuration '{config_label}' "
                f"(HTTP {current_response.status_code}). Nothing was changed. "
                f"Terra said: {_terra_error_message(current_response)}"
            )

        # Deep copies throughout, so neither the caller's dict nor the response
        # we read is rewritten.
        new_body = copy.deepcopy(current_response.json())
        for field, value in copy.deepcopy(updates).items():
            existing = new_body.get(field)
            if merge_nested and isinstance(value, dict) and isinstance(existing, dict):
                for key, item in value.items():
                    if item is None:
                        existing.pop(key, None)
                    else:
                        existing[key] = item
            else:
                new_body[field] = value

        # Terra trusts methodUri over methodVersion. One inherited from the old
        # configuration would make a version change a silent no-op (verified
        # against live Terra), so keep a URI only if the caller supplied it.
        method_update = updates.get("methodRepoMethod")
        if (
            isinstance(method_update, dict)
            and "methodUri" not in method_update
            and isinstance(new_body.get("methodRepoMethod"), dict)
        ):
            new_body["methodRepoMethod"].pop("methodUri", None)

        response = fapi.update_workspace_config(
            workspace_namespace, workspace_name, config_namespace, config_name, new_body
        )

        if response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_label}'. "
                "You may not have permission to modify this configuration."
            )
        elif response.status_code != 200:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            # The configuration was read a moment ago, so a 404 here is about
            # something it refers to (usually the method snapshot), not about
            # the configuration itself. Terra's message says which.
            raise ToolError(
                f"Terra rejected the update to method configuration '{config_label}' "
                f"(HTTP {response.status_code}). The configuration is unchanged. "
                f"Terra said: {_terra_error_message(response)}"
            )

        updated_config = await _config_with_validation(
            response.json(), ctx, config_label, "updated"
        )
        await ctx.info(f"Successfully updated method configuration '{config_name}'")

        return updated_config

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error updating method configuration: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to update method configuration '{config_label}' "
            f"in workspace {workspace_label}."
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def copy_method_config(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    from_config_namespace: Annotated[str, "Source configuration namespace"],
    from_config_name: Annotated[str, "Source configuration name"],
    to_config_namespace: Annotated[str, "Destination configuration namespace"],
    to_config_name: Annotated[str, "Destination configuration name"],
    ctx: Context,
) -> dict[str, Any]:
    """Copy a method configuration within a Terra workspace.

    Creates a copy of an existing method configuration with a new name. This is useful for:
    - Creating development versions of production workflows
    - Testing configuration changes without modifying the original
    - Setting up parallel workflow variants

    The copied configuration will have the same WDL version, input/output mappings,
    and settings as the source configuration. It starts its own version history
    at 1, and the source configuration is left untouched.

    Both configurations live in the same workspace. This does not copy to or from
    the Terra methods repository, and it does not copy between workspaces.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        from_config_namespace: The namespace of the source configuration
        from_config_name: The name of the source configuration
        to_config_namespace: The namespace for the copied configuration
        to_config_name: The name for the copied configuration

    Returns:
        The newly created method configuration dictionary, plus a `validation`
        entry with Terra's verdict on the copy's input and output mappings:
        - ok: True when Terra found nothing wrong
        - invalidInputs / invalidOutputs: mapping name -> why it is invalid
        - missingInputs: required workflow inputs with no mapping
        - extraInputs: mappings for inputs the workflow does not have
        The copy is created even when `ok` is False, so check it before submitting.
    """
    # Check if write operations are allowed
    await _check_write_access(ctx)

    source_label = f"{from_config_namespace}/{from_config_name}"
    dest_label = f"{to_config_namespace}/{to_config_name}"
    workspace_label = f"{workspace_namespace}/{workspace_name}"

    if (from_config_namespace, from_config_name) == (to_config_namespace, to_config_name):
        raise ToolError(
            f"Source and destination are the same configuration ('{source_label}'). "
            "Choose a different destination namespace or name for the copy."
        )

    try:
        await ctx.info(
            f"Copying method configuration '{source_label}' to '{dest_label}' "
            f"in workspace {workspace_label}"
        )

        # FISS has no within-workspace copy. fapi.copy_config_from_repo copies
        # from the Agora methods repository and needs a snapshot id, which is a
        # different operation (issue #22). So: read the source, then create it
        # again under the destination name.
        source_response = fapi.get_workspace_config(
            workspace_namespace, workspace_name, from_config_namespace, from_config_name
        )

        if source_response.status_code == 404:
            raise ToolError(
                f"Source method configuration '{source_label}' not found in workspace "
                f"'{workspace_label}'. Please verify the workspace and the source "
                "configuration's namespace and name."
            )
        elif source_response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_label}'. "
                "You may not have permission to read its method configurations."
            )
        elif source_response.status_code != 200:
            await _log_error(
                ctx,
                f"FISS API returned status {source_response.status_code} reading "
                f"'{source_label}': {source_response.text}",
            )
            raise ToolError(
                f"Failed to read source method configuration '{source_label}' "
                f"(HTTP {source_response.status_code}). Nothing was created."
            )

        # Deep copy, so the new body shares nothing with the response we read.
        new_body = copy.deepcopy(source_response.json())
        new_body["namespace"] = to_config_namespace
        new_body["name"] = to_config_name
        # A copy is a new configuration, not a continuation of the source's history.
        new_body["methodConfigVersion"] = 1
        new_body["deleted"] = False
        new_body.pop("deletedDate", None)

        response = fapi.create_workspace_config(workspace_namespace, workspace_name, new_body)

        if response.status_code == 409:
            raise ToolError(
                f"Destination configuration '{dest_label}' already exists in workspace "
                f"'{workspace_label}'. Please choose a different name."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_label}'. "
                "You may not have permission to create method configurations."
            )
        elif response.status_code not in [200, 201]:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to create method configuration '{dest_label}' "
                f"(HTTP {response.status_code}). The source '{source_label}' was read "
                "successfully and is unchanged."
            )

        new_config = await _config_with_validation(response.json(), ctx, dest_label, "created")

        await ctx.info(f"Successfully copied method configuration to '{dest_label}'")

        return new_config

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error copying method configuration: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to copy method configuration from '{source_label}' to '{dest_label}'."
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def submit_workflow(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    config_namespace: Annotated[str, "Method configuration namespace"],
    config_name: Annotated[str, "Method configuration name"],
    ctx: Context,
    entity_type: Annotated[
        str | None,
        "Entity type to run the workflow on; must match the configuration's "
        "rootEntityType. Omit for a configuration that has no root entity type.",
    ] = None,
    entity_name: Annotated[
        str | None,
        "Name of the entity to run on. Requires entity_type. Omit for a "
        "configuration that has no root entity type.",
    ] = None,
    expression: Annotated[
        str | None,
        "Optional entity expression for batch submission (e.g., 'this.samples')",
    ] = None,
    use_callcache: Annotated[bool, "Whether to use call caching (default: True)"] = True,
    user_comment: Annotated[
        str,
        "Free-text label shown against the submission in Terra. Useful for saying "
        "why a run was launched, e.g. 'regression test for PR 42'.",
    ] = "",
    delete_intermediate_output_files: Annotated[
        bool,
        "Delete intermediate outputs once the workflow succeeds. Saves bucket "
        "storage, but leaves nothing to inspect when debugging a later failure.",
    ] = False,
    memory_retry_multiplier: Annotated[
        float,
        "Multiply a task's memory by this factor when it is retried after running "
        "out of memory, e.g. 1.5. The default, 0, leaves the behaviour off.",
    ] = 0,
    per_workflow_cost_cap: Annotated[
        float | None,
        "Abort a workflow once its cost passes this many dollars. None means no cap.",
    ] = None,
) -> dict[str, Any]:
    """Submit a workflow for execution in Terra.

    Launches a WDL workflow using a method configuration. Can submit for a single entity
    or use an entity expression for batch processing.

    Before submission, verify:
    1. Method configuration points to correct WDL version (use get_method_config)
    2. Entity data is correct (use get_entities)
    3. Input mappings are configured properly

    Common patterns:
    - Single entity: entity_type="sample", entity_name="sample_1"
    - Batch processing: entity_type="sample_set", entity_name="my_set",
      expression="this.samples" (run once per sample in the set)
    - No root entity: omit entity_type, entity_name and expression. This is for
      a configuration whose rootEntityType is empty, where every input is a
      literal or a workspace attribute; it launches exactly one workflow.

    entity_name and expression both need entity_type, so passing either without
    it is rejected before anything is sent to Terra.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        config_namespace: The namespace of the method configuration
        config_name: The name of the method configuration
        entity_type: The entity type (must match config's rootEntityType), or
            None when the configuration has no root entity type
        entity_name: The entity to run on, or to evaluate `expression` against
        expression: Entity expression for batch submission, evaluated against
            entity_name (e.g. "this.samples" on a sample_set)
        use_callcache: Whether to enable call caching for faster execution
        user_comment: Free-text label recorded against the submission in Terra
        delete_intermediate_output_files: Delete intermediate outputs on success
        memory_retry_multiplier: Memory multiplier applied when retrying an
            out-of-memory task (0 disables the behaviour)
        per_workflow_cost_cap: Dollar cost ceiling per workflow, or None for no cap

    Returns:
        Dictionary containing submission details:
        - submissionId: Unique identifier for this submission
        - status: Initial submission status
        - submissionDate: When the submission was created
    """
    # Check if write operations are allowed
    await _check_write_access(ctx)

    # An empty string means "none" here, as it does to FISS.
    entity_type = entity_type or None
    entity_name = entity_name or None
    expression = expression or None

    if entity_type is None and (entity_name is not None or expression is not None):
        given = " and ".join(
            name
            for name, value in (("entity_name", entity_name), ("expression", expression))
            if value is not None
        )
        raise ToolError(
            f"{given} was given without entity_type. Pass entity_type (it must match the "
            "configuration's rootEntityType, see get_method_config), or omit all three "
            "to submit a configuration that has no root entity type."
        )

    try:
        target = f"for entity type '{entity_type}'" if entity_type else "with no root entity"
        await ctx.info(
            f"Submitting workflow '{config_namespace}/{config_name}' {target} "
            f"in workspace {workspace_namespace}/{workspace_name}"
        )

        # Pass entity/etype by keyword. fapi.create_submission's signature is
        # (wnamespace, workspace, cnamespace, config, entity=None, etype=None, ...),
        # so the entity NAME comes before the entity TYPE; passing our
        # entity_type, entity_name pair positionally silently inverted them and
        # every single-entity submission failed with HTTP 400 (issue #20).
        response = fapi.create_submission(
            workspace_namespace,
            workspace_name,
            config_namespace,
            config_name,
            entity=entity_name,
            etype=entity_type,
            expression=expression,
            use_callcache=use_callcache,
            user_comment=user_comment,
            delete_intermediate_output_files=delete_intermediate_output_files,
            memory_retry_multiplier=memory_retry_multiplier,
            per_workflow_cost_cap=per_workflow_cost_cap,
        )

        if response.status_code == 404:
            raise ToolError(
                f"Method configuration '{config_namespace}/{config_name}' or entity not found. "
                "Please verify the configuration and entity exist."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to submit workflows."
            )
        elif response.status_code == 400:
            await _log_error(ctx, f"Bad request: {response.text}")
            raise ToolError(
                f"Failed to submit workflow (HTTP 400). Common issues: "
                "invalid entity type, missing inputs, or configuration errors. "
                f"Details: {response.text}"
            )
        elif response.status_code not in [200, 201]:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to submit workflow (HTTP {response.status_code}). "
                "Please check the configuration and entity."
            )

        submission = response.json()
        await ctx.info(
            f"Successfully submitted workflow. Submission ID: {submission.get('submissionId')}"
        )

        return submission

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error submitting workflow: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to submit workflow '{config_namespace}/{config_name}' "
            f"in workspace {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


@mcp.tool()
async def abort_submission(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    submission_id: Annotated[str, "Submission identifier (UUID) to abort"],
    ctx: Context,
) -> dict[str, Any]:
    """Abort a running workflow submission in Terra.

    Cancels a workflow submission and all its running workflows. This is useful for:
    - Stopping workflows with errors to save costs
    - Canceling workflows launched with incorrect parameters
    - Halting long-running jobs that are no longer needed

    Note: Aborting is a request and may not be immediate. Workflows already in final
    states (Succeeded, Failed) cannot be aborted.

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        submission_id: The unique identifier (UUID) of the submission to abort

    Returns:
        Dictionary containing:
        - submission_id: The submission that was aborted
        - status: Confirmation that abort was requested
    """
    # Check if write operations are allowed
    await _check_write_access(ctx)

    try:
        await ctx.info(
            f"Aborting submission '{submission_id}' "
            f"in workspace {workspace_namespace}/{workspace_name}"
        )

        response = fapi.abort_submission(workspace_namespace, workspace_name, submission_id)

        if response.status_code == 404:
            raise ToolError(
                f"Submission '{submission_id}' not found in workspace "
                f"'{workspace_namespace}/{workspace_name}'. "
                "Please verify the submission ID is correct."
            )
        elif response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                "You may not have permission to abort submissions."
            )
        elif response.status_code == 400:
            await _log_error(ctx, f"Bad request: {response.text}")
            raise ToolError(
                f"Failed to abort submission (HTTP 400). The submission may already be "
                f"completed or in a state that cannot be aborted. Details: {response.text}"
            )
        elif response.status_code not in [200, 204]:
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Failed to abort submission (HTTP {response.status_code}). "
                "Please check the submission ID and workspace."
            )

        await ctx.info(f"Successfully requested abort for submission '{submission_id}'")

        return {
            "submission_id": submission_id,
            "status": "abort_requested",
            "message": "Abort request submitted. Workflows will be canceled shortly.",
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error aborting submission: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to abort submission '{submission_id}' "
            f"in workspace {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


# ===== Phase 4: Data Management Tools =====


@mcp.tool()
async def upload_entities(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    entity_data: Annotated[
        list[dict[str, Any]],
        "List of entities to upload, each with 'name', 'entityType', and 'attributes' fields",
    ],
    ctx: Context,
) -> dict[str, Any]:
    """Upload or update entity data in a Terra workspace data table.

    Entities are rows in Terra data tables used as workflow inputs. This tool is an
    upsert: entities that don't exist yet are created, and existing ones have the
    given attributes added/updated (attributes not listed are left untouched).
    Attributes are set one entity at a time (PATCH per entity), so values can be
    arbitrary JSON - including entity references and entity-reference lists - not
    just plain strings/numbers.

    Mixed entityTypes in one call are supported.

    This tool cannot change the Workspace Data table (the workspace-level keys
    referenced as `workspace.<key>`), whose rows are workspace attributes rather
    than entities: use update_workspace_attributes for those.

    Each entity must have:
    - name: Unique identifier for the entity. This IS the table's id column
      (e.g. sample_id for a sample), so don't also pass it as an attribute.
    - entityType: Type of entity (e.g., 'sample', 'participant', 'sample_set')
    - attributes: Dictionary of attribute name-value pairs. A value may be a plain
      scalar, a single entity reference ({"entityType": ..., "entityName": ...}),
      or an entity-reference list
      ({"itemsType": "EntityReference", "items": [{"entityType": ..., "entityName": ...}, ...]}).

    Example entity_data:
    [
        {
            "name": "sample_1",
            "entityType": "sample",
            "attributes": {
                "participant": {"entityType": "participant", "entityName": "P001"},
                "bam_file": "gs://bucket/sample1.bam"
            }
        },
        {
            "name": "P001",
            "entityType": "participant",
            "attributes": {
                "samples_": {
                    "itemsType": "EntityReference",
                    "items": [{"entityType": "sample", "entityName": "sample_1"}]
                }
            }
        }
    ]

    Common use cases:
    - Upload sample metadata for workflow execution
    - Create new rows in a data table (including *_set entities)
    - Update entity attributes with new values
    - Add entity-reference or entity-reference-list attributes (e.g. linking a
      participant to a list of pairs)
    - Prepare data tables before workflow submission

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        entity_data: List of entities to upload (each with name, entityType, attributes)

    Returns:
        Dictionary containing:
        - success: Whether the upload succeeded
        - entity_count: Total number of entities uploaded
        - entity_types: Mapping of entityType -> number of entities of that type

    Note:
        The per-entity attribute writes are not atomic. If one entity fails
        mid-batch, the error names the entities already written so a retry
        doesn't re-apply them.
    """
    # Check if write operations are allowed
    await _check_write_access(ctx)

    try:
        # Validate entity_data
        if not entity_data:
            raise ToolError(
                "Entity data cannot be empty. Please provide at least one entity to upload."
            )

        # Validate entity format
        for i, entity in enumerate(entity_data):
            if not isinstance(entity, dict):
                raise ToolError(
                    f"Entity at index {i} is not a dictionary (got "
                    f"{type(entity).__name__}: {entity!r}). Each entity must be a dict "
                    "with 'name', 'entityType', and 'attributes'."
                )
            if "name" not in entity:
                raise ToolError(
                    f"Entity at index {i} is missing required field 'name'. "
                    "Each entity must have 'name', 'entityType', and 'attributes'."
                )
            if "entityType" not in entity:
                raise ToolError(
                    f"Entity at index {i} (name='{entity.get('name')}') is missing required "
                    "field 'entityType'. Each entity must have 'name', 'entityType', and 'attributes'."
                )
            if "attributes" not in entity:
                raise ToolError(
                    f"Entity at index {i} (name='{entity.get('name')}') is missing required "
                    "field 'attributes'. Each entity must have 'name', 'entityType', and 'attributes'."
                )
            if not isinstance(entity["attributes"], dict):
                raise ToolError(
                    f"Entity at index {i} (name='{entity.get('name')}') has an invalid "
                    f"'attributes' field of type {type(entity['attributes']).__name__}. "
                    "'attributes' must be a dictionary of attribute name-value pairs."
                )
            # Names are joined into a multi-row loadfile below, so a tab or a
            # newline in one would inject extra columns or extra rows - a
            # newline in particular silently creates unintended entities.
            for field in ("name", "entityType"):
                value = entity[field]
                if not isinstance(value, str) or not value.strip():
                    raise ToolError(
                        f"Entity at index {i} has an invalid '{field}': "
                        f"{value!r}. It must be a non-empty string."
                    )
                if any(c in value for c in ("\t", "\n", "\r")):
                    raise ToolError(
                        f"Entity at index {i} has an invalid '{field}': {value!r}. "
                        "Tabs and newlines are not allowed in entity names or types."
                    )

        # Group by entityType, preserving order, for the loadfile step below.
        names_by_type: dict[str, list[str]] = {}
        for entity in entity_data:
            names_by_type.setdefault(entity["entityType"], []).append(entity["name"])

        await ctx.info(
            f"Uploading {len(entity_data)} entities "
            f"({', '.join(f'{t}={len(n)}' for t, n in names_by_type.items())}) "
            f"to workspace {workspace_namespace}/{workspace_name}"
        )

        # Step 1: create-or-noop. fapi.upload_entities() takes a TSV load-file
        # *string* (passing entity_data straight through was the bug in #11).
        # Import a minimal one-column loadfile per entityType: that creates
        # rows that don't exist yet, and is a safe no-op for rows that do,
        # since delete_empty defaults to False and leaves attributes intact.
        # model="flexible" is required, not cosmetic - the default "firecloud"
        # model's _valid_headerline() only accepts the six built-in entity
        # types, while "flexible" accepts any *_id header.
        for etype, names in names_by_type.items():
            create_tsv = f"entity:{etype}_id\n" + "\n".join(names)
            create_response = fapi.upload_entities(
                workspace_namespace, workspace_name, create_tsv, model="flexible"
            )
            if create_response.status_code not in (200, 201, 204):
                await _log_error(
                    ctx,
                    f"Loadfile import for entity type '{etype}' returned "
                    f"{create_response.status_code}: {create_response.text}",
                )
                # This is the first API call the tool makes, so a bad workspace
                # or a missing write grant surfaces here rather than on the
                # PATCHes below. Keep those two cases actionable.
                if create_response.status_code == 404:
                    raise ToolError(
                        f"Workspace '{workspace_namespace}/{workspace_name}' not found. "
                        "Please verify the workspace namespace and name are correct. "
                        "No entities were created."
                    )
                elif create_response.status_code == 403:
                    raise ToolError(
                        f"Access denied to workspace '{workspace_namespace}/{workspace_name}'. "
                        "You may not have permission to create or update entities in this "
                        "workspace. No entities were created."
                    )
                raise ToolError(
                    f"Failed to create/verify {len(names)} '{etype}' entities "
                    f"(HTTP {create_response.status_code}). "
                    f"Details: {create_response.text}"
                )

        # Step 2: set attributes. fapi.update_entity() is a PATCH carrying
        # arbitrary JSON, so entity references and entity-reference lists are
        # expressible - the TSV path never had that. The op shape matches
        # fapi._attr_set(). These PATCHes are not atomic across entities, so
        # track what landed to report it if one fails mid-batch.
        written: list[str] = []

        def _already_written() -> str:
            # Step 1 created a row for every entity in the batch before any
            # PATCH ran, so "nothing landed" is never true here - the rows
            # exist, they just have no attributes yet. Report the two
            # separately so a retry knows what it is actually looking at.
            rows = f"All {len(entity_data)} rows were created."
            if not written:
                return f"{rows} No attributes were written yet."
            return (
                f"{rows} Attributes already written (do not re-apply on retry): "
                f"{', '.join(written)}."
            )

        for entity in entity_data:
            updates = [
                {
                    "op": "AddUpdateAttribute",
                    "attributeName": attr_name,
                    "addUpdateAttribute": attr_value,
                }
                for attr_name, attr_value in entity["attributes"].items()
            ]

            if not updates:
                # Nothing to set. Rawls rejects an empty PATCH with
                # "No operations provided", and the loadfile step above
                # already created the row, so there's nothing left to do.
                written.append(entity["name"])
                continue

            response = fapi.update_entity(
                workspace_namespace,
                workspace_name,
                entity["entityType"],
                entity["name"],
                updates,
            )

            if response.status_code == 404:
                raise ToolError(
                    f"Entity '{entity['name']}' (type '{entity['entityType']}') or workspace "
                    f"'{workspace_namespace}/{workspace_name}' not found. "
                    "Please verify the workspace and entity name are correct. "
                    f"{_already_written()}"
                )
            elif response.status_code == 403:
                raise ToolError(
                    f"Access denied updating entity '{entity['name']}' in workspace "
                    f"'{workspace_namespace}/{workspace_name}'. "
                    "You may not have permission to upload entities to this workspace. "
                    f"{_already_written()}"
                )
            elif response.status_code == 400:
                await _log_error(ctx, f"Bad request for entity '{entity['name']}': {response.text}")
                raise ToolError(
                    f"Failed to upload entity '{entity['name']}' (HTTP 400). Common issues: "
                    "invalid attribute values or a malformed entity reference. "
                    f"Details: {response.text} {_already_written()}"
                )
            elif response.status_code not in (200, 201, 204):
                await _log_error(
                    ctx,
                    f"FISS API returned status {response.status_code} for entity "
                    f"'{entity['name']}': {response.text}",
                )
                raise ToolError(
                    f"Failed to upload entity '{entity['name']}' "
                    f"(HTTP {response.status_code}). "
                    "Please check the entity data format and workspace permissions. "
                    f"{_already_written()}"
                )

            written.append(entity["name"])

        entity_types = {etype: len(names) for etype, names in names_by_type.items()}
        type_summary = ", ".join(f"{t}={c}" for t, c in entity_types.items())

        await ctx.info(
            f"Successfully uploaded {len(entity_data)} entities ({type_summary}) "
            f"to {workspace_namespace}/{workspace_name}"
        )

        return {
            "success": True,
            "entity_count": len(entity_data),
            "entity_types": entity_types,
            "message": (f"Successfully uploaded {len(entity_data)} entities ({type_summary})"),
        }

    except ToolError:
        raise
    except Exception as e:
        await _log_error(ctx, f"Unexpected error uploading entities: {type(e).__name__}: {e}")
        raise ToolError(
            f"Failed to upload entities to workspace {workspace_namespace}/{workspace_name}"
            f" Underlying error: {type(e).__name__}: {e}"
        )


# Terra keeps a Workspace Data row's Description column in a separate attribute
# under this prefix (observed on live workspaces), so a row is two attributes.
WORKSPACE_DESCRIPTION_PREFIX = "__DESCRIPTION__"


def _is_reserved_workspace_attribute(name: str) -> bool:
    """Whether a workspace attribute belongs to Terra rather than to Workspace Data.

    `description` is the dashboard's markdown. Prefixed names (`tag:tags`,
    `system:columnSettings`, `library:...`) are metadata Terra itself manages,
    and the Workspace Data table does not show them. (`default:` names are
    refused before this check; see the tool.)
    """
    return name == "description" or ":" in name


def _whole_floats_as_ints(value: Any) -> Any:
    """Rewrite 3.0 as 3 throughout a value, the way Terra stores numbers."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, list):
        return [_whole_floats_as_ints(item) for item in value]
    if isinstance(value, dict):
        return {key: _whole_floats_as_ints(item) for key, item in value.items()}
    return value


def _same_attribute_value(a: Any, b: Any) -> bool:
    """Equality as Terra sees it.

    Compared as JSON, because in Python True == 1 but Terra stores a boolean and
    a number as different values. Whole floats are compared as integers: Terra
    stores 3.0 as 3 (verified live), so the two are one value and resending it
    would be a write that changes nothing.
    """

    def canonical(value: Any) -> str:
        return json.dumps(_whole_floats_as_ints(value), sort_keys=True, default=str)

    return canonical(a) == canonical(b)


def _is_entity_reference(value: Any) -> bool:
    """Whether Terra would read `value` as a reference to an entity.

    Rawls takes any object carrying both keys as a reference, extra keys or not
    (verified live), but only as an attribute's whole value or as an item of a
    typed list: nested inside other JSON it is stored as plain JSON.
    """
    return isinstance(value, dict) and {"entityType", "entityName"} <= set(value)


def _references_entities(value: Any) -> bool:
    """Whether a Workspace Data value is an entity reference or a list of them.

    Terra refuses both with HTTP 400 "Workspace attributes cannot reference
    entities" (verified live for a single reference and for a typed
    EntityReference list). A plain list made up only of references counts too:
    Terra would accept it, but as a JSON array of objects, not the reference
    list it was plainly meant to be.
    """
    if _is_entity_reference(value):
        return True
    if isinstance(value, dict) and value.get("itemsType") == "EntityReference":
        return True
    return (
        isinstance(value, list)
        and bool(value)
        and all(_is_entity_reference(item) for item in value)
    )


def _workspace_attribute_value(value: Any) -> Any:
    """Type a plain list the way Terra stores and returns lists.

    Terra reports a list as {"itemsType": "AttributeValue", "items": [...]}, so
    send it that way: it removes any doubt about how a bare JSON array is read,
    and lets a plain list compare equal to the stored one. Every other value,
    typed lists included, goes as given. A list that is not all scalars goes as
    a bare array, which Terra stores as raw JSON (verified live).
    """
    if not isinstance(value, list):
        return value
    if all(isinstance(item, (str, int, float, bool)) for item in value):
        return {"itemsType": "AttributeValue", "items": list(value)}
    return copy.deepcopy(value)


def _attribute_change(present: bool, previous: Any, new: Any, remove: bool) -> dict[str, Any]:
    """Describe one attribute's change for the result, with its previous value."""
    if remove:
        return {"action": "removed", "previous": previous} if present else {"action": "not_present"}
    if not present:
        return {"action": "added", "value": new}
    action = "unchanged" if _same_attribute_value(previous, new) else "updated"
    return {"action": action, "previous": previous, "value": new}


async def _patch_workspace_attributes(
    workspace_namespace: str, workspace_name: str, ops: list[dict[str, Any]], ctx: Context
) -> Any:
    """Send the attribute PATCH, working around Terra's handling of names that need encoding.

    Terra's front API decodes the workspace name in this route and forwards it
    to Rawls without encoding it again, so a name with a space fails with HTTP
    500 "Illegal URI reference" (source FireCloud) before Rawls sees the
    request. Verified live: the read on the same name answers 200, the PATCH
    500, and the PATCH with the name percent-encoded twice 200, because the
    front API's one decode leaves Rawls a correctly encoded name.

    The plain name goes first and the encoded one only after that exact
    failure. Sent unconditionally, a twice-encoded name would stop matching the
    workspace the day Terra fixes its side.
    """
    response = fapi.update_workspace_attributes(workspace_namespace, workspace_name, attrs=ops)

    double_encoded = quote(quote(workspace_name, safe=""), safe="")
    if (
        response.status_code == 500
        and double_encoded != workspace_name
        and "Illegal URI reference" in _terra_error_message(response)
    ):
        await ctx.info(
            f"Terra could not route the workspace name '{workspace_name}' (a known fault with "
            "names that need URL encoding); retrying with the name encoded twice"
        )
        response = fapi.update_workspace_attributes(workspace_namespace, double_encoded, attrs=ops)

    return response


@mcp.tool()
async def update_workspace_attributes(
    workspace_namespace: Annotated[str, "Terra workspace namespace"],
    workspace_name: Annotated[str, "Terra workspace name"],
    updates: Annotated[
        dict[str, Any],
        "Workspace Data keys to set, e.g. {'ref_fasta': 'gs://bucket/ref.fasta'}. "
        "A value of null removes that key and its description. Keys you leave out are "
        "untouched. Pass {} to change only descriptions.",
    ],
    ctx: Context,
    descriptions: Annotated[
        dict[str, str | None] | None,
        "Optional text for the table's Description column, keyed by Workspace Data key, "
        "e.g. {'ref_fasta': 'GRCh38 reference'}. Null removes a description.",
    ] = None,
    allow_reserved: Annotated[
        bool,
        "Also allow changing 'description' (the dashboard text) and prefixed attributes "
        "Terra manages itself, such as 'tag:tags' and 'system:columnSettings'. Leave "
        "False unless the user asked for exactly that.",
    ] = False,
) -> dict[str, Any]:
    """Add, update or remove rows in a workspace's Workspace Data table.

    Workspace Data is the key/value table on Terra's Data tab, referenced from
    method configurations as `workspace.<key>` (reference files, shared
    parameters). Its rows are workspace attributes, not entities: use this tool
    for them, and upload_entities for rows of entity tables such as `sample`.
    get_workspace_metadata shows the current values in its `attributes`.

    HOW IT APPLIES CHANGES

    - Each key in `updates` is set to its value: added if new, overwritten if not.
    - A key set to null is removed, together with its description.
    - Keys you do not mention are never touched.
    - A value equal to the stored one is reported as unchanged and not resent.
    - A plain list of strings, numbers or booleans is stored as a Terra value
      list. Other values (strings, numbers, booleans, JSON objects, lists of
      objects) are stored as given.
    - Entity references are refused: Terra does not allow a workspace attribute
      to reference an entity ({"entityType", "entityName"}), singly or in a
      list. Store the entity's name as a string instead.

    DESCRIPTIONS

    Terra stores the Description column as its own attribute,
    `__DESCRIPTION__<key>`. Set it with `descriptions` instead of writing that
    attribute directly. A description can be set for a key that exists or that
    this call adds, and removed (null) at any time.

    RESERVED ATTRIBUTES

    `description` (the dashboard markdown) and prefixed attributes such as
    `tag:tags` and `system:columnSettings` live alongside Workspace Data but
    belong to Terra. They are refused unless `allow_reserved=True`.

    EXAMPLES

    Add a reference file with a description:
        updates={"ref_fasta": "gs://bucket/GRCh38.fasta"},
        descriptions={"ref_fasta": "GRCh38 reference genome"}

    Set a list and remove an old key:
        updates={"intervals": ["chr1", "chr2"], "old_intervals": None}

    Change only a description:
        updates={}, descriptions={"ref_fasta": "GRCh38, no alts"}

    Args:
        workspace_namespace: The billing namespace of the workspace
        workspace_name: The name of the workspace
        updates: Keys to set, or null to remove; see above
        descriptions: Optional Description column text by key, or null to remove
        allow_reserved: Permit `description` and prefixed Terra attributes

    Returns:
        Dictionary containing:
        - workspace: namespace/name
        - changes: key -> {"action", "previous", "value"}, where action is one of
          added, updated, unchanged, removed or not_present. `previous` is the
          value before this call, so a change can be undone.
        - description_changes: the same, for descriptions (only when any changed)
        - message: a one-line summary
    """
    await _check_write_access(ctx)

    workspace_label = f"{workspace_namespace}/{workspace_name}"

    # ---- Validate everything that does not need the current attributes ----
    if not isinstance(updates, dict):
        raise ToolError(
            "`updates` must be a dictionary of Workspace Data keys to values, for example "
            "{'ref_fasta': 'gs://bucket/ref.fasta'}."
        )
    if descriptions is None:
        descriptions = {}
    if not isinstance(descriptions, dict):
        raise ToolError(
            "`descriptions` must be a dictionary of Workspace Data keys to description text."
        )
    if not updates and not descriptions:
        raise ToolError("Nothing to change: pass at least one key in `updates` or `descriptions`.")

    for name in list(updates) + list(descriptions):
        if not isinstance(name, str) or not name.strip():
            raise ToolError(f"Invalid Workspace Data key {name!r}: keys must be non-empty strings.")

    described_directly = [name for name in updates if name.startswith(WORKSPACE_DESCRIPTION_PREFIX)]
    if described_directly:
        raise ToolError(
            f"Set descriptions with the `descriptions` parameter, not as "
            f"'{WORKSPACE_DESCRIPTION_PREFIX}<key>' attributes in `updates` "
            f"(got {', '.join(described_directly)}). For example: "
            "descriptions={'ref_fasta': 'GRCh38 reference genome'}."
        )

    # Terra reports `default:foo` as plain `foo`, so a prefixed name would not
    # match the stored key: a removal would find nothing and skip the write.
    default_prefixed = [name for name in [*updates, *descriptions] if name.startswith("default:")]
    if default_prefixed:
        plain = ", ".join(f"'{name.removeprefix('default:')}'" for name in default_prefixed)
        raise ToolError(
            f"Drop the 'default:' prefix and write {plain}: plain keys are already in the "
            "default namespace, which is how Terra reports them."
        )

    # `descriptions` is keyed by the row's own name; a prefixed key would be
    # written with the prefix doubled.
    prefixed = [name for name in descriptions if name.startswith(WORKSPACE_DESCRIPTION_PREFIX)]
    if prefixed:
        plain = ", ".join(
            f"'{name.removeprefix(WORKSPACE_DESCRIPTION_PREFIX)}'" for name in prefixed
        )
        raise ToolError(
            f"Key `descriptions` by the Workspace Data key itself, without the "
            f"'{WORKSPACE_DESCRIPTION_PREFIX}' prefix: write {plain}."
        )

    # Reserved attributes are not rows of the table, so they have no Description
    # column, whatever `allow_reserved` says about changing their values.
    undescribable = sorted(name for name in descriptions if _is_reserved_workspace_attribute(name))
    if undescribable:
        raise ToolError(
            f"Cannot describe {', '.join(undescribable)}: descriptions belong to Workspace "
            "Data rows, and these are Terra's own metadata ('description' is the workspace "
            "dashboard text; prefixed attributes such as tag: and system: are managed by "
            "Terra), which the Workspace Data table does not show."
        )

    references = [name for name, value in updates.items() if _references_entities(value)]
    if references:
        raise ToolError(
            f"Cannot set {', '.join(references)}: Terra does not allow this, and answers "
            "'Workspace attributes cannot reference entities'. Store the entity's name as a "
            "string instead, or keep the reference on a row of an entity table with "
            "upload_entities. Nothing was changed."
        )

    if not allow_reserved:
        reserved = sorted({name for name in updates if _is_reserved_workspace_attribute(name)})
        if reserved:
            raise ToolError(
                f"Refusing to change {', '.join(reserved)}: 'description' is the workspace "
                "dashboard text and prefixed attributes (tag:, system:, library:) are "
                "metadata Terra manages, not Workspace Data rows. If the user explicitly "
                "asked to change them, call again with allow_reserved=True."
            )

    for name, text in descriptions.items():
        if text is not None and not isinstance(text, str):
            raise ToolError(
                f"The description for '{name}' must be a string, or null to remove it "
                f"(got {type(text).__name__})."
            )
        if text is not None and name in updates and updates[name] is None:
            raise ToolError(
                f"'{name}' is removed in this call, so it cannot also be given a description. "
                "Removing a key removes its description too."
            )

    try:
        await ctx.info(f"Updating Workspace Data in {workspace_label}")

        # ---- Read the current attributes ----
        read_response = fapi.get_workspace(
            workspace_namespace, workspace_name, fields="workspace.attributes"
        )
        if read_response.status_code == 404:
            raise ToolError(
                f"Workspace '{workspace_label}' not found. "
                "Please verify the workspace namespace and name are correct. Nothing was changed."
            )
        elif read_response.status_code == 403:
            raise ToolError(
                f"Access denied to workspace '{workspace_label}'. "
                "You may not have permission to view this workspace. Nothing was changed."
            )
        elif read_response.status_code != 200:
            await _log_error(
                ctx,
                f"FISS API returned status {read_response.status_code} reading attributes of "
                f"{workspace_label}: {read_response.text}",
            )
            raise ToolError(
                f"Failed to read the attributes of workspace '{workspace_label}' "
                f"(HTTP {read_response.status_code}). Nothing was changed. "
                f"Terra said: {_terra_error_message(read_response)}"
            )

        current = (read_response.json().get("workspace") or {}).get("attributes") or {}

        # A description needs a row to describe; Terra's table would not show it.
        removed_keys = {name for name, value in updates.items() if value is None}
        orphans = [
            name
            for name, text in descriptions.items()
            if text is not None and name not in updates and name not in current
        ]
        if orphans:
            raise ToolError(
                f"Cannot describe {', '.join(orphans)}: no such Workspace Data key in "
                f"'{workspace_label}'. To add the key and its description together, put the "
                "key in `updates` as well. Nothing was changed."
            )

        # ---- Work out the operations ----
        ops: list[dict[str, Any]] = []
        changes: dict[str, dict[str, Any]] = {}
        description_changes: dict[str, dict[str, Any]] = {}

        def _plan(name: str, value: Any, remove: bool) -> dict[str, Any]:
            present = name in current
            change = _attribute_change(present, current.get(name), value, remove)
            if change["action"] == "removed":
                ops.append({"op": "RemoveAttribute", "attributeName": name})
            elif change["action"] in ("added", "updated"):
                ops.append(
                    {"op": "AddUpdateAttribute", "attributeName": name, "addUpdateAttribute": value}
                )
            return change

        for name, value in updates.items():
            new_value = None if value is None else _workspace_attribute_value(value)
            changes[name] = _plan(name, new_value, remove=value is None)

        # Deleting a row deletes its description, as Terra's table shows them as
        # one. A key also named in `descriptions` (necessarily as null, since
        # anything else was refused above) is handled by the loop below.
        for name in updates:
            description_key = WORKSPACE_DESCRIPTION_PREFIX + name
            if name in removed_keys and name not in descriptions and description_key in current:
                description_changes[name] = _plan(description_key, None, remove=True)

        for name, text in descriptions.items():
            description_changes[name] = _plan(
                WORKSPACE_DESCRIPTION_PREFIX + name, text, remove=text is None
            )

        def _summary() -> str:
            counts: dict[str, int] = {}
            for change in changes.values():
                counts[change["action"]] = counts.get(change["action"], 0) + 1
            parts = [f"{counts[a]} {a}" for a in ("added", "updated", "removed") if counts.get(a)]
            changed_descriptions = sum(
                1
                for change in description_changes.values()
                if change["action"] in ("added", "updated", "removed")
            )
            if changed_descriptions:
                parts.append(f"{changed_descriptions} description(s) changed")
            return ", ".join(parts)

        result: dict[str, Any] = {"workspace": workspace_label, "changes": changes}
        if description_changes:
            result["description_changes"] = description_changes

        if not ops:
            result["message"] = (
                f"Nothing to change in {workspace_label}: every key already has the "
                "requested value or is already absent."
            )
            await ctx.info(result["message"])
            return result

        # ---- Write ----
        response = await _patch_workspace_attributes(workspace_namespace, workspace_name, ops, ctx)

        if response.status_code == 403:
            raise ToolError(
                f"Access denied writing to workspace '{workspace_label}'. Changing Workspace "
                "Data needs WRITER or OWNER access, and a locked workspace refuses all "
                f"changes. Terra said: {_terra_error_message(response)}"
            )
        elif response.status_code not in (200, 204):
            await _log_error(
                ctx, f"FISS API returned status {response.status_code}: {response.text}"
            )
            raise ToolError(
                f"Terra rejected the update to workspace '{workspace_label}' "
                f"(HTTP {response.status_code}). Terra said: {_terra_error_message(response)}. "
                "Call get_workspace_metadata to see the workspace's current attributes "
                "before retrying."
            )

        result["message"] = f"Updated Workspace Data in {workspace_label}: {_summary()}."
        await ctx.info(result["message"])
        return result

    except ToolError:
        raise
    except Exception as e:
        await _log_error(
            ctx, f"Unexpected error updating workspace attributes: {type(e).__name__}: {e}"
        )
        raise ToolError(
            f"Failed to update Workspace Data in {workspace_label}."
            f" Underlying error: {type(e).__name__}: {e}"
        )


# ===== Server Entry Point =====


if __name__ == "__main__":
    # Parse command-line arguments
    parser = argparse.ArgumentParser(
        description="Terra.Bio MCP Server - Interact with Terra workspaces via FISS API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Safety Features:
  By default, the server runs in READ-ONLY mode to prevent accidental modifications
  to your Terra workspaces. Use --allow-writes to enable write operations.

Examples:
  # Run in read-only mode (default)
  python -m terra_mcp.server

  # Enable write operations
  python -m terra_mcp.server --allow-writes

  # Force the GCS XML API (per-bucket hostnames) for sandboxes that block
  # storage.googleapis.com, such as Claude Science
  python -m terra_mcp.server --gcs-backend xml
        """,
    )
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help="Enable write operations (update configs, submit workflows, etc.). "
        "Without this flag, the server runs in read-only mode for safety.",
    )

    parser.add_argument(
        "--gcs-backend",
        choices=gcs.BACKENDS,
        default="auto",
        help="How to reach Google Cloud Storage. 'json' uses google-cloud-storage "
        "(storage.googleapis.com). 'xml' uses the GCS XML API on per-bucket hostnames "
        "({bucket}.storage.googleapis.com), the only route available inside the Claude "
        "Science sandbox. 'auto' (default) tries JSON and falls back to XML if that "
        "host is unreachable.",
    )

    args = parser.parse_args()

    gcs.set_backend(args.gcs_backend)

    # Set write access flag based on command-line argument
    ALLOW_WRITES = args.allow_writes

    if ALLOW_WRITES:
        print(
            "⚠️  Write operations ENABLED - server can modify Terra workspaces",
            file=sys.stderr,
            flush=True,
        )
    else:
        print(
            "✓ Read-only mode - write operations are disabled for safety",
            file=sys.stderr,
            flush=True,
        )
        print("  Use --allow-writes flag to enable write operations", file=sys.stderr, flush=True)

    print(f"GCS backend: {args.gcs_backend}", file=sys.stderr, flush=True)

    # Run server with stdio transport (compatible with Claude Desktop)
    mcp.run()
