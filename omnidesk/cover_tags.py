"""表紙の選択とキャラクター辞書の構築。Qt や推論環境には依存しない。"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .utils.resources import resource_path

GENERAL = 0.25
CHARACTER = 0.5


def first_media(
    folder: Path, extensions: set[str], cancelled: Callable[[], bool], limit: int = 128
) -> Path | None:
    for number, item in enumerate(folder.iterdir(), 1):
        if cancelled():
            return None
        if item.is_file() and item.suffix.lower() in extensions:
            return item
        if number >= limit:
            break
    return None


def database_path() -> Path:
    base = os.getenv("LOCALAPPDATA")
    return (Path(base) / "OmniDesk" if base else Path.home() / ".omnidesk") / "tags.db"


def default_csv() -> Path | None:
    base = os.getenv("APPDATA")
    if base:
        path = Path(base) / "kobato-eyes/models/pixai/selected_tags.csv"
        if path.is_file():
            return path
    return None


@dataclass(frozen=True)
class Sources:
    root: Path
    csv_path: Path | None
    dictionary: Path = resource_path("characters.json.gz")

    @property
    def labels(self) -> tuple[Path, Path]:
        models = self.root / "models"
        return (
            models / "haruka-tagger-large/haruka-tagger_metadata.json",
            models / "pixai-tagger-v1.0-onnx/config.json",
        )

    def dictionary_version(self) -> str:
        files = [self.dictionary, *self.labels]
        if self.csv_path:
            files.append(self.csv_path)
        return signature(files)

    def inference_version(self) -> str:
        haruka, pixai = self.labels
        return (
            signature(
                [
                    haruka,
                    pixai,
                    haruka.with_name("haruka-tagger.onnx"),
                    pixai.with_name("model.onnx"),
                    *sorted((self.root / "app").glob("*.py")),
                ]
            )
            + f"/{GENERAL}/{CHARACTER}"
        )


def signature(files: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        info = path.stat()
        digest.update(f"{path}:{info.st_size}:{info.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def vocabulary(sources: Sources) -> tuple[set[str], set[str]]:
    haruka, pixai = sources.labels
    categories = json.loads(haruka.read_text("utf8"))["tag_to_category"]
    config = json.loads(pixai.read_text("utf8"))
    tags = {
        kind: {name for name, value in categories.items() if value == kind}
        for kind in ("character", "copyright")
    }
    start = 0
    for kind, size in config["tags_split"]:
        if kind in tags:
            tags[kind].update(config["tags"][start : start + size])
        start += size
    return tags["character"], tags["copyright"]


def build_dictionary(sources: Sources) -> dict[str, tuple[str, list[str]]]:
    characters, works = vocabulary(sources)
    with gzip.open(sources.dictionary, "rt", encoding="utf8") as f:
        public = json.load(f)
    result = {name: ("公開辞書", public[name]) for name in characters if public.get(name)}
    if sources.csv_path:
        with sources.csv_path.open(encoding="utf-8-sig", newline="") as f:
            rows = csv.DictReader(f)
            if not {"name", "category", "ips"}.issubset(rows.fieldnames or []):
                raise ValueError("作品対応表の列が不足しています")
            for row in rows:
                name = row["name"]
                if row["category"] != "4" or name not in characters or name in result:
                    continue
                ips = json.loads(row["ips"] or "[]")
                if not isinstance(ips, list) or not all(isinstance(ip, str) and ip for ip in ips):
                    raise ValueError("作品名の形式が不正です")
                if ips:
                    result[name] = ("PixAI CSV", ips)
    for name in characters - result.keys():
        suffix = re.search(r"_\(([^()]+)\)$", name)
        if suffix and suffix[1] in works:
            result[name] = ("推定", [suffix[1]])
    return result
