"""表紙の差分走査と推論プロセスの管理。"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event, Lock

from . import tag_store
from .cover_tags import CHARACTER, GENERAL, Sources, cover_signature, first_media
from .utils.resources import resource_path

logger = logging.getLogger(__name__)
_gpu = Lock()


class BusyError(Exception):
    """別タブが推論中。"""


@contextmanager
def worker(root: Path, cancel: Event) -> Iterator[Callable[[Path], dict]]:
    command = [
        str(root / ".venv/Scripts/python.exe"),
        "-I",
        "-B",
        str(resource_path("cover_worker.py")),
        str(root),
    ]
    with (
        subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process,
        ThreadPoolExecutor(2) as pool,
    ):
        stdout, stdin, stderr = process.stdout, process.stdin, process.stderr
        assert stdout and stdin and stderr

        def diagnostics():
            for line in stderr:
                logger.warning("表紙推論: %s", line.decode("utf8", "replace").strip())

        pool.submit(diagnostics)

        def predict(path: Path) -> dict:
            request = {"path": str(path), "general": GENERAL, "character": CHARACTER}
            stdin.write(json.dumps(request).encode() + b"\n")
            stdin.flush()
            future = pool.submit(stdout.readline)
            deadline = time.monotonic() + 180
            while not cancel.is_set():
                try:
                    line = future.result(timeout=0.2)
                except TimeoutError:
                    if time.monotonic() > deadline:
                        raise RuntimeError("推論がタイムアウトしました") from None
                    continue
                if not line:
                    raise RuntimeError("推論プロセスが終了しました")
                return json.loads(line)
            return {}

        try:
            yield predict
        finally:
            stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def analyze(
    db_path: Path,
    sources: Sources,
    folders: list[Path],
    image_extensions: set[str],
    media_extensions: set[str],
    force: bool,
    cancel: Event,
    progress: Callable[[str], None],
) -> str:
    if not _gpu.acquire(blocking=False):
        raise BusyError
    try:
        with tag_store.connect(db_path) as db:
            progress("作品辞書を確認中…")
            tag_store.refresh_dictionary(db, sources, force=not folders)
            if not folders:
                return "作品辞書を更新しました"
            version = sources.inference_version()
            with ExitStack() as stack:
                infer = None

                def predict(path):
                    nonlocal infer
                    if infer is None:
                        infer = stack.enter_context(worker(sources.root, cancel))
                    return infer(path)

                return scan(
                    db,
                    folders,
                    version,
                    image_extensions,
                    media_extensions,
                    force,
                    cancel,
                    progress,
                    predict,
                )
    finally:
        _gpu.release()


def _same_cover(saved: str, cover: str) -> bool:
    if "|" in saved:
        return saved.split("|", 1)[1] == cover
    # 旧形式は推論バージョンの直後に表紙のハッシュを連結していた。
    return saved.endswith(cover.rsplit(":", 1)[-1])


def _cover_changed(image: Path, cover: str, media_extensions: set[str], cancel: Event) -> bool:
    """再列挙で表紙の優先順位も確認し、確認不能な場合は保存を見送る。"""
    try:
        latest = first_media(image.parent, media_extensions, cancel.is_set)
        return not cancel.is_set() and (latest != image or cover_signature(image) != cover)
    except OSError:
        logger.exception("推論後の表紙を確認できません: %s", image.parent)
        return True


def scan(
    db, folders, version, image_extensions, media_extensions, force, cancel, progress, predict
) -> str:
    success = failed = skipped = 0
    last = 0.0
    for number, folder in enumerate(folders, 1):
        if cancel.is_set():
            break
        if time.monotonic() - last > 0.15:
            progress(f"{number} / {len(folders)}　成功 {success}　失敗 {failed}　{folder.name}")
            last = time.monotonic()
        try:
            image = first_media(folder, media_extensions, cancel.is_set)
            if cancel.is_set():
                break
            if not image or image.suffix.lower() not in image_extensions:
                tag_store.discard(db, folder)
                skipped += 1
                continue
            cover = cover_signature(image)
            fingerprint = f"{version}|{cover}"
        except OSError:
            logger.exception("表紙を確認できません: %s", folder)
            tag_store.mark_stale(db, folder)
            failed += 1
            continue
        saved = tag_store.valid_fingerprint(db, folder)
        if not force and saved == fingerprint:
            skipped += 1
            continue
        if saved and not _same_cover(saved, cover):
            # プロセス起動失敗や中断でも変更前の結果を検索に戻さない。
            tag_store.mark_stale(db, folder)
        try:
            response = predict(image)
        finally:
            # 推論プロセス自体が異常終了した場合も、旧表紙だけは無効にする。
            changed = not cancel.is_set() and _cover_changed(image, cover, media_extensions, cancel)
            if changed:
                tag_store.mark_stale(db, folder)
        if cancel.is_set():
            break
        if changed:
            logger.warning("推論時の表紙と照合できないため保存を見送りました: %s", folder)
            failed += 1
            continue
        if response.get("error"):
            logger.warning("表紙を解析できません: %s", image)
            failed += 1
            continue
        tag_store.save(db, folder, fingerprint, response["model"], response["tags"])
        success += 1
    state = "中断" if cancel.is_set() else "完了"
    return f"{state}　成功 {success}　省略 {skipped}　失敗 {failed}"
