"""数据分层契约 v0：L1 数据获取 / L2 数据处理 / L3 投研分析。

契约文档：docs/data-layers-contract.md
"""
from .contracts import (
    ConceptBinding,
    DatasetSpec,
    DatasetVersion,
    RawCapture,
    build_version,
    compute_version,
    make_capture,
    make_capture_id,
    validate_spec,
)
from .query import query_concept
from .stores import BindingStore, DatasetStore, RawStore

__all__ = [
    "ConceptBinding",
    "DatasetSpec",
    "DatasetVersion",
    "RawCapture",
    "BindingStore",
    "DatasetStore",
    "RawStore",
    "build_version",
    "compute_version",
    "make_capture",
    "make_capture_id",
    "query_concept",
    "validate_spec",
]