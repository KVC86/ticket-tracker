"""M365 Service Desk Simulator — application package.

The simulator is split so that content (scenarios, KB articles) is data and the
package is only the engine:

    config     paths and environment settings
    db         SQLite schema and queries
    scenarios  loader/validator for scenarios/*.json
    tenant     the simulated Microsoft 365 tenant and its action engine
    kb         knowledge-base index and search over kb/*.md
    grading    deterministic rubric scorer (always runs)
    ai         Claude calls: assessment, end-user roleplay, hints
    render     HTML shell and server-rendered views
    http       request handler and routing
"""

__version__ = "2.0.0"
