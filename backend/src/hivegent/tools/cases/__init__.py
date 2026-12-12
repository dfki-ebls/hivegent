"""Similarity search over case bases by example, and storing cases into them, with cbrkit.

A case base is a CSV, XLSX, Parquet, JSON array, or JSON Lines file, a folder
of JSON files (one case each, keyed by its path in the folder), or graphs as
BPMN or cbrkit graph JSON, a single file or a folder of them
(`cbrkit.io.detect`).  Its similarity configuration holds the heuristic
decisions of `cbrkit.spec.infer` with their provenance and only lives in
memory.  A sidecar ``<name>.cbrkit.json`` is neither read nor written while the
format of cbrkit's specifications still evolves, so reading a case base writes
nothing.

The submodules open and cache the case bases (:mod:`~hivegent.tools.cases.casebase`)
and offer the tools that search (:mod:`~hivegent.tools.cases.search`) and change
(:mod:`~hivegent.tools.cases.plan`) them, both exar's ``case_base_tools`` over cbrkit
systems, whose results exar renders as text.
"""

from .casebase import (
    DECISION_MODEL,
    EMBEDDER,
    LANGUAGE_MODEL,
    Bind,
    Bindings,
    CaseBase,
    CaseHost,
    host_limits,
    open_case_base,
)
from .plan import case_changes
from .search import example, similar_cases

__all__ = [
    "DECISION_MODEL",
    "EMBEDDER",
    "LANGUAGE_MODEL",
    "Bind",
    "Bindings",
    "CaseBase",
    "CaseHost",
    "case_changes",
    "example",
    "host_limits",
    "open_case_base",
    "similar_cases",
]
