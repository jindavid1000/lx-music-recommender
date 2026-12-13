"""配置加载：默认 config/default.json，可被 LXREC_CONFIG 指向的本地文件深合并覆盖。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "default.json"


def deep_merge(base: Dict, over: Dict) -> Dict:
    out = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


class Config:
    """点号路径取值的只读配置视图；所有阈值/权重都必须从这里读取。"""

    # 数据 / 输出文件的“基准目录”：这些键的相对路径以对应目录为基准（而不是一律以项目根），
    # 这样只改 paths.data_dir / paths.output_dir 就能整体搬走数据，不会出现“一半在这里、一半在那里”。
    BASE_OF = {"catalog_file": "data_dir", "embeddings_file": "data_dir", "interactions_file": "data_dir",
               "truth_file": "data_dir", "db_file": "data_dir", "events_export_file": "output_dir",
               "runtime_embeddings_file": "data_dir", "artist_meta_cache_file": "data_dir",
               "discover_cache_file": "data_dir"}

    def __init__(self, data: Dict, source: Optional[Path] = None):
        self.data = data
        self.source = source

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Config":
        data = json.loads(DEFAULT_CONFIG.read_text("utf-8"))
        for candidate in (path, os.environ.get("LXREC_CONFIG")):
            if not candidate:
                continue
            data = deep_merge(data, json.loads(Path(candidate).read_text("utf-8")))
        return cls(data, Path(path) if path else None)

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def override(self, dotted: str, value: Any) -> "Config":
        """返回带一处覆盖的新配置（不修改原对象），供消融实验使用。"""
        data = copy.deepcopy(self.data)
        cur = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = value
        return Config(data, self.source)

    def path(self, dotted: str) -> Path:
        """把配置里的路径解析成绝对路径：绝对路径原样使用；相对路径以项目根为基准，
        但数据 / 输出文件（见 BASE_OF）以 data_dir / output_dir 为基准。"""
        p = Path(self.get(dotted))
        if p.is_absolute():
            return p
        base = self.BASE_OF.get(dotted.split(".", 1)[-1])
        if base:
            return self.path(f"paths.{base}") / p
        return PROJECT_ROOT / p
