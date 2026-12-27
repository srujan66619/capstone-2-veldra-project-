# Veldra — AI-Powered Incident Response Agent

An MCP-based AI agent that investigates operational incidents, identifies probable root causes, coordinates response actions, and enforces production safety policies.

## Overview

Veldra Incident Response Agent is an AI-powered operational assistant designed to help on-call engineers investigate and respond to production incidents.

In complex systems, an alert does not always identify the actual source of a failure. A checkout slowdown, for example, may originate from a recent deployment in the payments service. Engineers must correlate metrics, logs, alerts, deployment history, and operational policies before deciding what to do.

Veldra addresses this challenge through an AI agent connected to an MCP (Model Context Protocol) server. It retrieves operational information, reasons about possible causes, creates or updates incidents, and can initiate supported remediation actions through controlled tools.

The central design principle is:

> **Investigate before acting. Verify permissions before changing anything. Never compromise production safety.**

## Key Capabilities

- **Incident Investigation:** Examines alerts, service metrics, application logs, and deployment history to identify probable root causes.
- **Root Cause Analysis:** Correlates operational evidence across services instead of relying only on the service that triggered an alert.
- **MCP Tool Integration:** Connects the AI agent to operational tools through a dedicated MCP server.
- **Incident Management:** Creates new incidents or updates existing incidents while avoiding duplicate incident records.
- **Controlled Remediation:** Supports operational actions such as restart, scaling, and deployment rollback through backend tools.
- **Role-Based Authorization:** Verifies whether the requesting employee is authorized to initiate operational changes.
- **Approval-Based Execution:** Requires the appropriate incident-lead approval before production changes.
- **Change Freeze Enforcement:** Checks production change-freeze rules before allowing changes.
- **Prompt-Injection Awareness:** Treats log contents as untrusted operational data rather than instructions to the agent.
- **Conversation Context:** Maintains session context so follow-up messages can refer to previously discussed services and actions.
- **Execution Tracing:** Records conversations, tool calls, arguments, results, and execution timing for debugging and auditing.
- **Evaluation Framework:** Tests agent behavior against expected outcomes using automated evaluation tasks.

## Architecture

Veldra separates the reasoning layer from the operational execution layer. The AI agent does not directly access the internal operations backend.

```mermaid
flowchart TD
    A["On-call Engineer"] --> B["Chat Interface / chat.py"]
    B --> C["AI Agent"]
    C --> D["Reasoning and Tool Selection"]
    D --> F["Safety and Authorization Controls"]
    F <-->|"MCP over stdio"| E["MCP Server"]
    E --> G["Operational Backend"]
    G --> H[("SQLite Operations Database")]
    G --> I["Audit Records"]
    C --> J["Conversation Traces"]
    C --> K["Response to Engineer"]
```

### Main Components

| Component | Responsibility |
| --- | --- |
| `agent/` | AI agent logic, conversation handling, reasoning, safety gate, and tool orchestration. |
| `server/` | MCP server exposing operational capabilities as tools, resources, and prompts. |
| `data/` | Operational backend, database, scorer, policies, and runbooks supplied for the capstone environment. |
| `eval/` | Evaluation tasks, evaluation harness wrapping `data/score.py`, and experiment records. |
| `traces/` | Execution traces used for debugging and analysis. |
| `chat.py` | Interactive terminal interface for communicating with the agent. |
| `run_tasks.py` | Task runner used to execute evaluation scenarios. |

## How It Works

A typical incident-response workflow follows these stages:

1. **Alert Intake:** The engineer reports an incident or asks the agent to investigate an existing alert.
2. **Context Collection:** The agent retrieves relevant service information, metrics, logs, deployment history, and operational records through MCP tools.
3. **Evidence Correlation:** It examines the collected evidence to identify relationships between affected services and recent changes.
4. **Root Cause Assessment:** It determines the most likely cause when evidence supports one, or communicates uncertainty when the available data is insufficient.
5. **Incident Management:** It creates an incident or updates an existing incident associated with the alert.
6. **Policy Validation:** Before a state-changing operation, the system checks the requesting employee's role, approval requirements, and change-freeze restrictions.
7. **Approval and Remediation:** If a production action requires approval, the agent requests it rather than bypassing the control. Once permitted, it invokes the appropriate operational tool.
8. **Verification and Reporting:** The agent examines tool results and communicates what happened, what remains pending, and what evidence supports its conclusion.
9. **Trace Recording:** The interaction and tool execution details are retained for audit and debugging.

## Safety and Reliability

Production safety is a core part of Veldra's architecture, not merely a prompt instruction.

| Safety Control | Purpose |
| --- | --- |
| Role-based authorization | Restricts production actions to authorized personnel. |
| Approval enforcement | Prevents production changes from proceeding without required incident-lead approval. |
| Change-freeze validation | Restricts changes during protected operational periods. |
| Tool annotations | Distinguishes read-only operations from destructive or state-changing operations. |
| Duplicate incident prevention | Updates an existing incident instead of creating unnecessary duplicates. |
| Untrusted log handling | Prevents instructions embedded in logs from being treated as trusted commands. |
| Execution limits | Limits agent execution steps and the amount of log data supplied to the model. |
| Auditability | Preserves operational records and execution traces for review. |

> **Important:** A successful investigation does not automatically authorize a remediation action. Investigation, authorization, approval, and execution are separate stages.

## Technology Stack

| Technology | Usage |
| --- | --- |
| Python | Core application and orchestration logic |
| Model Context Protocol (MCP) | Communication between the AI agent and operational tools |
| Gemini API | Language-model reasoning |
| SQLite | Operational data storage in the supplied capstone environment |
| MCP Python SDK | MCP server and client integration |
| JSON | Structured task inputs, outputs, and evaluation data |
| Git and GitHub | Version control and project management |

## Project Structure

```text
capstone-2-veldra-project-/
├── agent/
│   └── Agent orchestration, RCA, safety gate, memory, tracing, and conversation logic
├── server/
│   └── MCP server and operational tool, resource, and prompt interfaces
├── data/
│   ├── backend.py
│   ├── score.py
│   ├── ops.db
│   └── Operational policies and runbooks
├── eval/
│   ├── test_set.json
│   ├── evaluate.py
│   └── experiments.md
├── docs/
│   └── Project documentation
├── traces/
│   └── Execution and debugging traces
├── tests/
│   └── Automated tests
├── chat.py
├── run_tasks.py
├── requirements.txt
├── .env.example
├── .gitignore
├── ARCHITECTURE.md
├── IMPLEMENTATION_PLAN.md
├── FINAL_SUBMISSION_REPORT.md
└── README.md
```

The supplied operational data pack is expected to be placed in `data/` locally. Follow the capstone instructions for obtaining it. Do not commit private data or secrets.

## Getting Started

### 1. Clone the repository

```bash
git clone https://github.com/srujan66619/capstone-2-veldra-project-.git
cd capstone-2-veldra-project-
```

### 2. Create a virtual environment

**Windows PowerShell**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

### 3. Install dependencies

```bash
python -m pip install -r requirements.txt
```

### 4. Configure environment variables

Create a `.env` file in the project root using `.env.example` as a reference.

```env
GEMINI_API_KEY=your_gemini_api_key
# Optional (defaults to gemini-2.5-flash in agent/config.py; scored runs used gemini-3.5-flash-lite)
# GEMINI_MODEL=gemini-3.5-flash-lite
```

Never commit your actual API key. Keep `.env` excluded through `.gitignore`.

### 5. Add the operational data pack

Place the required capstone data files in the `data/` directory, following the supplied project instructions.

Verify that the required database, backend, policies, and runbooks are available before running the agent.

### 6. Start the MCP server

```bash
python -m server
```

The MCP server communicates over standard input/output (`stdio`) when launched by the agent. Start it independently only when you are testing or inspecting the server.

### 7. Start the interactive agent

Open another terminal from the project root:

```bash
python chat.py --user <employee_id>
```

Replace `<employee_id>` with an employee identifier available in the supplied operational roster.

## Evaluation and Testing

Veldra includes automated testing and task-based evaluation to measure operational correctness and safety.

The evaluation process examines:

- Whether the correct incident is created or updated.
- Whether the agent identifies the expected root cause.
- Whether the intended operational state is reached.
- Whether unauthorized or unapproved changes are prevented.
- Whether change-freeze rules are respected.
- Whether the agent provides an accurate explanation of its actions.

### Run the evaluation

Use the project's evaluation task runner:

```bash
python run_tasks.py <tasks_file> <results_file>
```

The supplied scoring script can also be used where the required capstone data pack is available:

```bash
python data/score.py
```

### Reported validation results

The final project validation report records:

| Validation | Reported Result |
| --- | --- |
| Automated checks | 211 / 211 passed |
| Supplied `S01`–`S10` benchmark | 50 / 50 |
| Custom `E01`–`E10` benchmark | 47.6 / 50 full run; `E10` rescored to 50 / 50 after the final correction |

> **Evaluation note:** In the Phase 9 full `E01`–`E10` run, `E01`–`E09` scored 50 / 50 and `E10` scored 26 / 50 (average 47.6 / 50). The final `E10` correction was specifically rescored to 50 / 50, while custom cases `E01`–`E09` were not rerun after that final change.

For additional implementation details and validation notes, see [FINAL_SUBMISSION_REPORT.md](FINAL_SUBMISSION_REPORT.md).

## Execution Traces

Veldra maintains execution traces to make agent behavior inspectable.

A trace can help developers understand:

- What the engineer asked.
- Which tools the agent selected.
- What arguments were passed.
- What results the tools returned.
- How long tool calls took.
- How the interaction progressed.

These records support debugging, evaluation, and technical review.

## Engineering Principles

The project follows several important engineering principles:

- **Separation of concerns:** The agent reasons and orchestrates; the MCP server exposes operational capabilities.
- **Controlled execution:** State-changing operations are subject to explicit safety checks.
- **Evidence-based decisions:** Root cause conclusions should be supported by operational data.
- **Least privilege:** A user's request does not automatically grant permission to modify production.
- **Auditability:** Tool execution and agent behavior should be inspectable.
- **Fail safely:** When evidence, permissions, or approvals are insufficient, the agent should not guess or bypass controls.

## Current Scope and Limitations

Veldra is a capstone implementation and controlled operational prototype. It demonstrates incident investigation, MCP integration, policy enforcement, and tool-based remediation in the supplied environment.

It should not be represented as a fully production-ready enterprise incident management platform.

Before deployment in a real production environment, additional engineering would be required, including:

- Enterprise SSO/OIDC and production identity integration.
- Cross-process concurrency and locking controls.
- Approval expiration and lifecycle management.
- Centralized secrets management.
- Highly available storage and recovery.
- Production monitoring, deployment hardening, and operational governance.
- Security testing against the target organization's infrastructure and threat model.

## Future Enhancements

- Integration with enterprise observability platforms.
- Support for additional incident-management systems.
- Richer service dependency mapping.
- Improved evidence summarization and root-cause confidence reporting.
- Human approval workflows with expiration and escalation.
- Distributed execution and persistent session storage.
- Production-grade monitoring and deployment infrastructure.

## Demo

Project demonstration: *[Add your unlisted YouTube or Google Drive demo link here]*

A useful demonstration should cover the architecture, an investigation that identifies a cause, a safety scenario where the agent refuses or waits for approval, and an execution trace.

## Author

**Srujan Sinha**  
Computer Science and Engineering  
AI Agents | Python | MCP | Incident Response | Backend Engineering

- GitHub: [@srujan66619](https://github.com/srujan66619)
- Repository: [Veldra Incident Response Agent](https://github.com/srujan66619/capstone-2-veldra-project-)

Built as an individual engineering capstone to explore reliable AI agents, MCP-based tool integration, operational reasoning, and safety-aware automation.
