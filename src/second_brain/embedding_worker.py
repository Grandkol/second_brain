"""Run directly with the isolated ONNX interpreter. No bot dependencies."""

import hashlib
import json
import select
import sys
from importlib import import_module
from pathlib import Path


def main(directory: Path, name: str, weights: str, tokenizer: str) -> None:
    graph = directory / "model_int8.onnx"
    vocabulary = directory / "tokenizer.json"
    for path, digest in ((graph, weights), (vocabulary, tokenizer)):
        with path.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                raise ValueError("Invalid local assets")

    np = import_module("numpy")
    ort = import_module("onnxruntime")
    encoder = import_module("tokenizers").Tokenizer.from_file(str(vocabulary))
    encoder.enable_truncation(max_length=512 if name == "e5" else 128)
    encoder.enable_padding(pad_id=1, pad_token="<pad>")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    session = ort.InferenceSession(
        str(graph), options, providers=["CPUExecutionProvider"]
    )
    while select.select([sys.stdin], [], [], 300)[0]:
        line = sys.stdin.buffer.readline()
        if not line:
            return
        query, texts = json.loads(line)
        prefix = ("query: " if query else "passage: ") if name == "e5" else ""
        tokens = encoder.encode_batch([prefix + t for t in texts])
        mask = np.asarray([t.attention_mask for t in tokens], dtype=np.int64)
        (states,) = session.run(
            ["last_hidden_state"],
            {
                "input_ids": np.asarray([t.ids for t in tokens], dtype=np.int64),
                "attention_mask": mask,
                "token_type_ids": np.asarray(
                    [t.type_ids for t in tokens], dtype=np.int64
                ),
            },
        )
        mean = (states * mask[:, :, None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
        result = mean / np.linalg.norm(mean, axis=1, keepdims=True)
        print(json.dumps(result.tolist(), allow_nan=False), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4])
