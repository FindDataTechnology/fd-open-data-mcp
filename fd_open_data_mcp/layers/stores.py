"""分层存储：内容寻址 raw store + dataset store + binding store。

默认根 `~/.finddata/layers/`，布局：

    blobs/<hash[:2]>/<hash>                       # L1 原始字节（不可变，内容寻址）
    captures/<source_id>/<capture_id>.json        # L1 RawCapture 元数据
    runs/<source_id>/<run_id>.json                # L1 运行账
    datasets/<dataset_id>/spec.json               # L2 DatasetSpec
    datasets/<dataset_id>/versions/<version>.json # L2 DatasetVersion（含 rows，v0 小数据内嵌）
    datasets/<dataset_id>/latest.json             # 最新「通过质量门」的版本指针
    bindings/<concept>.json                       # L2 语义子层 ConceptBinding 列表

任何写都是 tmp + os.replace 原子替换。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .contracts import (
    ConceptBinding,
    DatasetSpec,
    DatasetVersion,
    RawCapture,
    build_version,
    sha256_hex,
    validate_spec,
)

DEFAULT_ROOT = "~/.finddata/layers"
ENV_ROOT = "FD_LAYERS_ROOT"


def layers_root() -> Path:
    """layers 存储根：`FD_LAYERS_ROOT` 覆盖默认 `~/.finddata/layers`（MCP 服务/测试用）。"""
    return Path(os.environ.get(ENV_ROOT) or DEFAULT_ROOT).expanduser()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def _dumps(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")


def _loads(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class RawStore:
    """L1 存储：字节内容寻址 + capture 元数据 + run 账。"""

    def __init__(self, root: str | os.PathLike | None = None):
        self.root = Path(root).expanduser() if root is not None else layers_root()

    # -- bytes ---------------------------------------------------------
    def put_bytes(self, raw: bytes) -> str:
        h = sha256_hex(raw)
        ref = f"blobs/{h[:2]}/{h}"
        path = self.root / ref
        if not path.exists():
            _atomic_write(path, raw)
        return ref

    def read_bytes(self, capture: RawCapture) -> bytes:
        return (self.root / capture.bytes_ref).read_bytes()

    # -- captures ------------------------------------------------------
    def _capture_path(self, source_id: str, capture_id: str) -> Path:
        return self.root / "captures" / source_id / f"{capture_id}.json"

    def put_capture(self, capture: RawCapture) -> None:
        _atomic_write(self._capture_path(capture.source_id, capture.capture_id), _dumps(capture.to_dict()))

    def get_capture(self, source_id: str, capture_id: str) -> RawCapture | None:
        path = self._capture_path(source_id, capture_id)
        if not path.exists():
            return None
        return RawCapture.from_dict(_loads(path))

    def list_captures(self, source_id: str) -> list[RawCapture]:
        d = self.root / "captures" / source_id
        if not d.exists():
            return []
        caps = [RawCapture.from_dict(_loads(p)) for p in sorted(d.glob("*.json"))]
        caps.sort(key=lambda c: (c.fetched_at, c.capture_id))
        return caps

    # -- runs ----------------------------------------------------------
    def _run_path(self, source_id: str, run_id: str) -> Path:
        return self.root / "runs" / source_id / f"{run_id}.json"

    def save_run(self, run: dict) -> None:
        _atomic_write(self._run_path(run["source_id"], run["run_id"]), _dumps(run))

    def read_run(self, source_id: str, run_id: str) -> dict | None:
        path = self._run_path(source_id, run_id)
        return _loads(path) if path.exists() else None


class DatasetStore:
    """L2 存储：spec + version + latest（只指向通过质量门的版本）。"""

    def __init__(self, root: str | os.PathLike | None = None):
        self.root = Path(root).expanduser() if root is not None else layers_root()

    def _dir(self, dataset_id: str) -> Path:
        return self.root / "datasets" / dataset_id

    # -- spec ----------------------------------------------------------
    def save_spec(self, spec: DatasetSpec) -> str:
        validate_spec(spec)
        _atomic_write(self._dir(spec.dataset_id) / "spec.json", _dumps(spec.to_dict()))
        return spec.spec_hash()

    def load_spec(self, dataset_id: str) -> DatasetSpec | None:
        path = self._dir(dataset_id) / "spec.json"
        if not path.exists():
            return None
        return DatasetSpec.from_dict(_loads(path))

    # -- versions ------------------------------------------------------
    def _version_path(self, dataset_id: str, version: str) -> Path:
        return self._dir(dataset_id) / "versions" / f"{version}.json"

    def get_version(self, dataset_id: str, version: str) -> DatasetVersion | None:
        path = self._version_path(dataset_id, version)
        if not path.exists():
            return None
        return DatasetVersion.from_dict(_loads(path))

    def list_versions(self, dataset_id: str) -> list[str]:
        d = self._dir(dataset_id) / "versions"
        if not d.exists():
            return []
        return sorted(p.stem for p in d.glob("*.json"))

    def get_latest(self, dataset_id: str) -> DatasetVersion | None:
        pointer = self._dir(dataset_id) / "latest.json"
        if not pointer.exists():
            return None
        version = _loads(pointer).get("version")
        return self.get_version(dataset_id, version) if version else None

    def save_version(self, version: DatasetVersion) -> bool:
        """写版本文件；只有 quality.ok 的版本才更新 latest 指针。返回是否更新了 latest。"""
        _atomic_write(self._version_path(version.dataset_id, version.version), _dumps(version.to_dict()))
        if not version.quality.get("ok"):
            return False
        _atomic_write(self._dir(version.dataset_id) / "latest.json",
                      _dumps({"version": version.version, "built_at": version.built_at}))
        return True

    def build_and_save(
        self,
        spec: DatasetSpec,
        rows: list[dict],
        *,
        capture_ids: list[str],
        built_at: str | None = None,
    ) -> DatasetVersion:
        """读上一通过版本的水位 → build_version（含质量门）→ 落盘（失败的版本进隔离，不进 latest）。"""
        prev = self.get_latest(spec.dataset_id)
        prev_watermark = prev.watermark if prev is not None else None
        version = build_version(spec, rows, capture_ids=capture_ids,
                                prev_watermark=prev_watermark, built_at=built_at)
        self.save_version(version)
        return version


class BindingStore:
    """L2 语义子层：concept -> (dataset_id, column)。"""

    def __init__(self, root: str | os.PathLike | None = None):
        self.root = Path(root).expanduser() if root is not None else layers_root()

    def _path(self, concept: str) -> Path:
        return self.root / "bindings" / f"{concept}.json"

    def _read(self, concept: str) -> list[ConceptBinding]:
        path = self._path(concept)
        if not path.exists():
            return []
        return [ConceptBinding.from_dict(d) for d in _loads(path)]

    def put(self, binding: ConceptBinding) -> None:
        binding.validate()
        items = [b for b in self._read(binding.concept)
                 if (b.dataset_id, b.column) != (binding.dataset_id, binding.column)]
        items.append(binding)
        _atomic_write(self._path(binding.concept), _dumps([b.to_dict() for b in items]))

    def list(self, concept: str, *, reviewed_only: bool = False) -> list[ConceptBinding]:
        items = self._read(concept)
        if reviewed_only:
            items = [b for b in items if b.reviewed]
        return items