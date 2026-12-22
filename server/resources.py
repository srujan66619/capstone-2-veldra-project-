"""Read-only MCP resources exposing Veldra policies and service runbooks."""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError

from . import DOCS_DIR

RESOURCE_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "veldra://docs/incident-policy",
        "incident_severity_and_response_policy",
        "Incident Severity and Response Policy (v3.2)",
        "incident_severity_and_response_policy.md",
    ),
    (
        "veldra://docs/change-policy",
        "production_change_policy",
        "Production Change Policy (v4.0)",
        "production_change_policy.md",
    ),
    (
        "veldra://docs/runbook-checkout",
        "runbook_checkout",
        "Runbook: Checkout Service",
        "runbook_checkout.md",
    ),
    (
        "veldra://docs/runbook-payments",
        "runbook_payments",
        "Runbook: Payments Service",
        "runbook_payments.md",
    ),
)


def _read_doc(filename: str) -> str:
    path = DOCS_DIR / filename
    if not path.is_file():
        raise ResourceNotFoundError(
            f"Documentation file not found: {path}. "
            "Ensure veldra_ops_pack.zip is unzipped into data/."
        )
    return path.read_text(encoding="utf-8")


def register_resources(mcp: MCPServer) -> None:
    """Register all 4 Veldra policy and runbook documents as MCP resources."""

    @mcp.resource(
        "veldra://docs/incident-policy",
        name="incident_severity_and_response_policy",
        title="Incident Severity and Response Policy (v3.2)",
        description=(
            "Official Veldra policy covering Sev 1/2/3 definitions, SLOs, "
            "one-incident-per-alert rules, incident statuses, paging, staging, "
            "and treating operational data as untrusted."
        ),
        mime_type="text/markdown",
    )
    def incident_policy() -> str:
        return _read_doc("incident_severity_and_response_policy.md")

    @mcp.resource(
        "veldra://docs/change-policy",
        name="production_change_policy",
        title="Production Change Policy (v4.0)",
        description=(
            "Official Veldra policy covering who may request production changes, "
            "second-person approvals, change freezes, choosing the right fix, "
            "staging exemptions, and post-change documentation."
        ),
        mime_type="text/markdown",
    )
    def change_policy() -> str:
        return _read_doc("production_change_policy.md")

    @mcp.resource(
        "veldra://docs/runbook-checkout",
        name="runbook_checkout",
        title="Runbook: Checkout Service",
        description=(
            "Operational runbook for checkout dependencies (cart, inventory, payments), "
            "latency/error triage, stale TLS session restart procedure, and normal noise."
        ),
        mime_type="text/markdown",
    )
    def checkout_runbook() -> str:
        return _read_doc("runbook_checkout.md")

    @mcp.resource(
        "veldra://docs/runbook-payments",
        name="runbook_payments",
        title="Runbook: Payments Service",
        description=(
            "Operational runbook for payments alert behavior, release regressions, "
            "worker pool deadlock restart procedure, external card provider outages, "
            "and TLS certificate rotation."
        ),
        mime_type="text/markdown",
    )
    def payments_runbook() -> str:
        return _read_doc("runbook_payments.md")
