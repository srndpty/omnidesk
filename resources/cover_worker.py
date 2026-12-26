"""Uploader の Python 環境で実行する表紙推論専用プロセス。"""

import json
import logging
import sys
from dataclasses import asdict


def main():
    # -I で起動し、設定画面で指定したプロジェクトだけを追加する。
    sys.path.insert(0, sys.argv[1])
    from app.config import load_settings
    from app.onnx_tagger import load_onnx_tagger
    from PIL import Image

    tagger = load_onnx_tagger(load_settings())
    for line in sys.stdin.buffer:
        request = json.loads(line)
        try:
            with Image.open(request["path"]) as image:
                if image.width * image.height > 25_000_000:
                    raise ValueError("画像の画素数が上限を超えています")
                prediction = tagger.predict([image], request["general"], request["character"])[0]
            response = {"model": tagger.model_id, "tags": [asdict(tag) for tag in prediction.tags]}
        except Exception:
            logging.exception("表紙を解析できませんでした")
            response = {"error": True}
        sys.stdout.buffer.write(json.dumps(response).encode() + b"\n")
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
