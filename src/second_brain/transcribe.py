"""One offline inference. Read Telegram Ogg on stdin and return UTF-8 on stdout."""

import os
import sys
from io import BytesIO
from pathlib import Path


def main() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"
    model_dir = Path(sys.argv[1])
    if not model_dir.is_absolute() or not (model_dir / "tokenizer.json").is_file():
        raise SystemExit(1)
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    model = WhisperModel(
        str(model_dir),
        device="cpu",
        compute_type="int8",
        cpu_threads=2,
        local_files_only=True,
    )
    segments, _ = model.transcribe(
        BytesIO(sys.stdin.buffer.read()), language="ru", beam_size=5
    )
    text = "".join(segment.text for segment in segments).strip()
    if not text:
        raise SystemExit(1)
    sys.stdout.buffer.write(text.encode("utf-8"))


if __name__ == "__main__":
    main()
