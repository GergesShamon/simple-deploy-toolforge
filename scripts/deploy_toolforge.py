#!/usr/bin/env python3
"""
Toolforge Components API Deployment Script.

Triggers a new deployment via the Wikimedia Toolforge Components v1 API and
optionally polls the deployment status until it reaches a terminal state.

Uses only the Python standard library (zero external dependencies).

Environment Variables:
    TOOL_NAME: Name of the Toolforge tool.
    TOOLS_DEPLOY_TOKEN: Secret deployment token generated via
        `toolforge deploy token create`.
    DEPLOY_DESCRIPTION: Optional short description for the deployment.
    FORCE_BUILD: Set to 'true' to force rebuilding container images.
    FORCE_RUN: Set to 'true' to force restarting components.
    WAIT_FOR_DEPLOY: Set to 'true' to poll until completion (default: true).

Example Usage:
    TOOLS_DEPLOY_TOKEN="your-token" python3 scripts/deploy_toolforge.py \\
        --tool my-tool \\
        --description "Deploy v1.2.0" \\
        --force-build \\
        --wait
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://api.svc.toolforge.org/components/v1/tool"
TERMINAL_STATES = frozenset({"successful", "failed", "canceled", "cancelled"})


class ToolforgeAPIError(RuntimeError):
    """Raised when a request to the Toolforge API fails."""


class ToolforgeDeployer:
    """Client for triggering and monitoring Toolforge component deployments."""

    def __init__(self, tool_name: str, token: str, request_timeout: int = 30) -> None:
        """
        Initialize the deployer client.

        Args:
            tool_name: The Toolforge tool identifier.
            token: Secret deployment token for authenticating API calls.
            request_timeout: HTTP request timeout in seconds.
        """
        self.tool_name = tool_name
        self._token = token
        self.request_timeout = request_timeout

    def _build_url(self, path: str = "", params: dict[str, str] | None = None) -> str:
        """Construct a fully encoded Toolforge API URL."""
        query: dict[str, str] = {"token": self._token}
        if params:
            query.update(params)

        encoded_tool = urllib.parse.quote(self.tool_name, safe="")
        query_string = urllib.parse.urlencode(query)
        return f"{BASE_URL}/{encoded_tool}/deployment{path}?{query_string}"

    def _request(
        self,
        url: str,
        method: str = "GET",
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Execute an HTTP request and parse its JSON response.

        Args:
            url: Target API URL.
            method: HTTP method (e.g., 'GET', 'POST').
            json_body: Optional JSON payload to send as the request body.

        Returns:
            Parsed JSON response as a dictionary.

        Raises:
            ToolforgeAPIError: If the HTTP request fails or returns invalid JSON.
        """
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")

        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", "toolforge-deploy-script/1.1")
        if data is not None:
            req.add_header("Content-Type", "application/json")

        try:
            with urllib.request.urlopen(req, timeout=self.request_timeout) as response:
                raw_body = response.read().decode("utf-8")
                return json.loads(raw_body) if raw_body.strip() else {}
        except urllib.error.HTTPError as exc:
            error_body = exc.read().decode("utf-8", errors="replace")
            raise ToolforgeAPIError(
                f"HTTP {exc.code} {exc.reason}: {error_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise ToolforgeAPIError(f"Network error: {exc.reason}") from exc
        except json.JSONDecodeError as exc:
            raise ToolforgeAPIError(f"Invalid JSON response: {exc}") from exc

    def trigger_deployment(
        self,
        description: str = "",
        force_build: bool = False,
        force_run: bool = False,
    ) -> dict[str, Any]:
        """
        Trigger a new deployment for the configured tool.

        Args:
            description: Optional deployment description.
            force_build: If True, forces rebuilding images even if unchanged.
            force_run: If True, forces rerunning components even if unchanged.

        Returns:
            API response payload containing deployment details (e.g., 'data.deploy_id').
        """
        params: dict[str, str] = {}
        if force_build:
            params["force-build"] = "true"
        if force_run:
            params["force-run"] = "true"

        body: dict[str, Any] | None = None
        if description:
            body = {"description": description}

        url = self._build_url(params=params)
        return self._request(url, method="POST", json_body=body)

    def get_deployment_status(self, deploy_id: str) -> dict[str, Any]:
        """
        Retrieve the current status of a specific deployment.

        Args:
            deploy_id: Unique deployment identifier returned by trigger_deployment.

        Returns:
            API response payload containing the deployment status.
        """
        encoded_id = urllib.parse.quote(deploy_id, safe="")
        url = self._build_url(path=f"/{encoded_id}")
        return self._request(url, method="GET")

    def wait_for_completion(
        self,
        deploy_id: str,
        poll_interval: int = 10,
        timeout: int = 600,
    ) -> dict[str, Any]:
        """
        Poll a deployment until it succeeds, fails, is canceled, or times out.

        Args:
            deploy_id: Unique deployment identifier to monitor.
            poll_interval: Seconds to sleep between status checks.
            timeout: Maximum total seconds to wait before raising an error.

        Returns:
            Final deployment status payload when successful.

        Raises:
            ToolforgeAPIError: On timeout or non-successful terminal status.
        """
        start_time = time.monotonic()
        print(f"Watching deployment '{deploy_id}' (timeout: {timeout}s)...")

        while True:
            elapsed = int(time.monotonic() - start_time)
            if elapsed > timeout:
                raise ToolforgeAPIError(
                    f"Timed out after {timeout}s waiting for deployment '{deploy_id}'."
                )

            data = self.get_deployment_status(deploy_id)
            payload = data.get("data", data)
            status = str(payload.get("status", "unknown")).lower()
            print(f"  [{elapsed:>3}s] Status: {status}", flush=True)

            if status in TERMINAL_STATES:
                if status == "successful":
                    return data
                formatted = json.dumps(data, indent=2, ensure_ascii=False)
                raise ToolforgeAPIError(
                    f"Deployment '{deploy_id}' ended with status '{status}':\n{formatted}"
                )

            time.sleep(poll_interval)


def parse_bool(value: str) -> bool:
    """Convert common string representations into a boolean."""
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def build_parser() -> argparse.ArgumentParser:
    """Build and configure the command-line argument parser."""
    env_tool = os.getenv("TOOL_NAME", "").strip()
    env_token = os.getenv("TOOLS_DEPLOY_TOKEN", "").strip()

    parser = argparse.ArgumentParser(
        description="Trigger and monitor a Toolforge Components API deployment."
    )
    parser.add_argument(
        "--tool",
        default=env_tool or None,
        required=not env_tool,
        help="Toolforge tool name (or set TOOL_NAME env var).",
    )
    parser.add_argument(
        "--token",
        default=env_token or None,
        required=not env_token,
        help="Secret deploy token (or set TOOLS_DEPLOY_TOKEN env var).",
    )
    parser.add_argument(
        "--description",
        default=os.getenv("DEPLOY_DESCRIPTION", ""),
        help="Optional short description for the deployment.",
    )
    parser.add_argument(
        "--force-build",
        action="store_true",
        default=parse_bool(os.getenv("FORCE_BUILD", "false")),
        help="Force rebuilding container images even if no changes are detected.",
    )
    parser.add_argument(
        "--force-run",
        action="store_true",
        default=parse_bool(os.getenv("FORCE_RUN", "false")),
        help="Force rerunning components even if the build was skipped.",
    )
    parser.add_argument(
        "--wait",
        action="store_true",
        default=parse_bool(os.getenv("WAIT_FOR_DEPLOY", "true")),
        help="Poll the deployment status until it reaches a terminal state.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=10,
        help="Polling interval in seconds when --wait is enabled (default: 10).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Maximum seconds to wait for deployment completion (default: 600).",
    )
    return parser


def main() -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args()

    deployer = ToolforgeDeployer(tool_name=args.tool, token=args.token)

    print(f"Triggering deployment for tool: '{args.tool}'")
    print(f"  Force Build: {args.force_build} | Force Run: {args.force_run}")
    if args.description:
        print(f"  Description: {args.description}")

    try:
        result = deployer.trigger_deployment(
            description=args.description,
            force_build=args.force_build,
            force_run=args.force_run,
        )
        print("API Response:")
        print(json.dumps(result, indent=2, ensure_ascii=False))

        payload = result.get("data", result)
        deploy_id = payload.get("deploy_id") or payload.get("id")
        if args.wait and deploy_id:
            deployer.wait_for_completion(
                deploy_id=str(deploy_id),
                poll_interval=max(1, args.interval),
                timeout=max(1, args.timeout),
            )
            print("\n[SUCCESS] Deployment completed successfully.")
        elif args.wait and not deploy_id:
            print(
                "[WARNING] No deployment ID returned by API; skipping status polling.",
                file=sys.stderr,
            )
        return 0

    except ToolforgeAPIError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[INFO] Interrupted by user.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
