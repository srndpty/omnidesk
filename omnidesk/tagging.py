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
from .cover_tags import CHARACTER, GENERAL, Sources, first_media, signature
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
            fingerprint = version + signature([image])
        except OSError:
            logger.exception("表紙を確認できません: %s", folder)
            failed += 1
            continue
        if not force and tag_store.current(db, folder, fingerprint):
            skipped += 1
            continue
        response = predict(image)
        if cancel.is_set():
            break
        if response.get("error"):
            logger.warning("表紙を解析できません: %s", image)
            failed += 1
            continue
        tag_store.save(db, folder, fingerprint, response["model"], response["tags"])
        success += 1
    state = "中断" if cancel.is_set() else "完了"
    return f"{state}　成功 {success}　省略 {skipped}　失敗 {failed}"
