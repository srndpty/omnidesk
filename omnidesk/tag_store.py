"""表紙タグの永続化。接続は処理を実行するスレッド内で開く。"""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .cover_tags import Sources, build_dictionary

SCHEMA = """
CREATE TABLE IF NOT EXISTS folders(
 parent TEXT, name TEXT, fingerprint TEXT, model TEXT,
 PRIMARY KEY(parent,name));
CREATE TABLE IF NOT EXISTS stale_covers(
 parent TEXT, name TEXT, PRIMARY KEY(parent,name),
 FOREIGN KEY(parent,name) REFERENCES folders(parent,name) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS predictions(
 parent TEXT, name TEXT, tag TEXT, category TEXT, score REAL,
 PRIMARY KEY(parent,name,category,tag),
 FOREIGN KEY(parent,name) REFERENCES folders(parent,name) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS tags_by_parent ON predictions(parent,category,tag);
CREATE TABLE IF NOT EXISTS works(
 character TEXT, title TEXT, source TEXT, PRIMARY KEY(character,title));
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT);
"""


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        yield db
    finally:
        db.close()


def refresh_dictionary(db: sqlite3.Connection, sources: Sources, force: bool = False) -> None:
    version = sources.dictionary_version()
    if not force and db.execute("SELECT value FROM metadata WHERE key='dictionary'").fetchone() == (
        version,
    ):
        return
    mapping = build_dictionary(sources)
    with db:
        db.execute("DELETE FROM works")
        db.executemany(
            "INSERT OR IGNORE INTO works VALUES(?,?,?)",
            (
                (char, title, source)
                for char, (source, titles) in mapping.items()
                for title in titles
            ),
        )
        db.execute("INSERT OR REPLACE INTO metadata VALUES('dictionary',?)", (version,))


def key(folder: Path) -> tuple[str, str]:
    return os.path.normcase(str(folder.parent)), os.path.normcase(folder.name)


def valid_fingerprint(db: sqlite3.Connection, folder: Path) -> str | None:
    row = db.execute(
        """SELECT fingerprint FROM folders LEFT JOIN stale_covers s USING(parent,name)
           WHERE parent=? AND name=? AND s.name IS NULL""",
        key(folder),
    ).fetchone()
    return row[0] if row else None


def current(db: sqlite3.Connection, folder: Path, fingerprint: str) -> bool:
    return valid_fingerprint(db, folder) == fingerprint


def mark_stale(db: sqlite3.Connection, folder: Path) -> None:
    """旧結果を詳細用に残す。保存成功時は folders の置換で印も消える。"""
    with db:
        db.execute(
            """INSERT OR IGNORE INTO stale_covers
               SELECT parent,name FROM folders WHERE parent=? AND name=?""",
            key(folder),
        )


def discard(db: sqlite3.Connection, folder: Path) -> None:
    with db:
        db.execute("DELETE FROM folders WHERE parent=? AND name=?", key(folder))


def save(
    db: sqlite3.Connection, folder: Path, fingerprint: str, model: str, tags: list[dict]
) -> None:
    with db:
        db.execute(
            "INSERT OR REPLACE INTO folders VALUES(?,?,?,?)", (*key(folder), fingerprint, model)
        )
        db.executemany(
            "INSERT INTO predictions VALUES(?,?,?,?,?)",
            ((*key(folder), tag["name"], tag["category"], tag["score"]) for tag in tags),
        )


def details(db: sqlite3.Connection, folder: Path) -> str:
    # 再解析の完了と重なっても、タグと旧結果の印を同じ時点で読む。
    rows = db.execute(
        """SELECT tag,category,score,title,source,s.name IS NOT NULL FROM folders
        LEFT JOIN predictions USING(parent,name)
        LEFT JOIN stale_covers s USING(parent,name)
        LEFT JOIN works ON category='character' AND character=tag
        WHERE parent=? AND name=? ORDER BY category,score DESC,tag,title""",
        key(folder),
    )
    lines = []
    seen = set()
    stale = False
    for tag, category, score, title, source, marked in rows:
        stale = bool(marked)
        if tag is None:
            continue
        if (tag, category) not in seen:
            lines.append(f"{tag}  {score:.1%}  ({category})")
            seen.add((tag, category))
        if title:
            lines.append(f"    → {title}（{source}）")
    text = "\n".join(lines) or "保存されたタグがありません。"
    return "旧結果（現在の表紙を未確認・検索対象外）\n" + text if stale else text


def stamp(path: Path) -> tuple[tuple[int, int], ...]:
    """DBが書き換えられたかを、開かずに見分けるための印を返す。"""
    result = []
    for file in (path, path.with_name(path.name + "-wal")):
        try:
            info = file.stat()
            result.append((info.st_mtime_ns, info.st_size) if info.st_size else (0, 0))
        except OSError:
            result.append((0, 0))
    return tuple(result)


@dataclass
class Index:
    folders: set[str] = field(default_factory=set)
    detected: set[str] = field(default_factory=set)
    mapped: set[str] = field(default_factory=set)
    missing: Counter[str] = field(default_factory=Counter)
    tags: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def match(self, terms: list[tuple[str, str]], unmapped: bool = False) -> set[str] | None:
        result = self.detected - self.mapped if unmapped else None
        for term in terms:
            found = self.tags.get(term, set())
            result = found if result is None else result & found
        return result

    def summary(self) -> str:
        total = len(self.detected)
        rate = f"{len(self.mapped) / total:.1%}" if total else "—"
        return (
            f"解析済み {len(self.folders)}　キャラ検出 {total}　作品あり {len(self.mapped)}（{rate}）"
            f"　作品未対応 {total - len(self.mapped)}　キャラ未検出 {len(self.folders) - total}"
        )


def read_index(db: sqlite3.Connection, parent: Path, existing: set[str]) -> Index:
    result = Index()
    rows = db.execute(
        """SELECT f.name,p.category,p.tag,w.title FROM folders f
        LEFT JOIN predictions p USING(parent,name)
        LEFT JOIN works w ON p.category='character' AND w.character=p.tag
        LEFT JOIN stale_covers s ON s.parent=f.parent AND s.name=f.name
        WHERE f.parent=? AND s.name IS NULL""",
        (os.path.normcase(str(parent)),),
    )
    for name, category, tag, title in rows:
        if name not in existing:
            continue
        result.folders.add(name)
        if tag is None:
            continue
        result.tags.setdefault((category, tag), set()).add(name)
        if category == "character":
            result.detected.add(name)
            if title:
                result.mapped.add(name)
                result.tags.setdefault(("copyright", title), set()).add(name)
            else:
                result.missing[tag] += 1
    return result
