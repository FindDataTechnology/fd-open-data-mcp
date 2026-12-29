"""默认消费面必须能在基础镜像（只装 `pip install .`，没有 [data]/[dev] extra）运行。

2026-12-29 生产实证：登录用户经网关调 `crawl_request(dry_run=True)` 通过了鉴权，
但 `source_probe._fetch_html` 懒加载 `httpx` 时报 `No module named 'httpx'`——
`httpx` 之前只写在 dev extra 里，而默认消费面的内置云采集申请在运行时依赖它。
这里用静态回归门钉住：`project.dependencies`（基础镜像安装集合）必须声明 httpx。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _base_dependency_names() -> set[str]:
    doc = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names: set[str] = set()
    for spec in doc["project"]["dependencies"]:
        name = spec.split(";", 1)[0]
        for sep in ("==", ">=", "<=", "~=", ">", "<", "!=", "["):
            name = name.split(sep, 1)[0]
        names.add(name.strip().lower().replace("_", "-"))
    return names


def test_httpx_is_base_dependency_for_builtin_crawl_request() -> None:
    # `source_probe._fetch_html` 与 `user_target` 运行时懒加载 httpx；缺它则
    # 默认面 crawl_request 在“登录即可申请”的主路径直接报错。
    assert "httpx" in _base_dependency_names()