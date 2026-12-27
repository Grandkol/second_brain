import json
from typing import Any


def completed(
    value: dict[str, Any], inputs: int = 10, outputs: int = 5
) -> tuple[int, dict[str, Any]]:
    return 200, {
        "status": "completed",
        "usage": {"input_tokens": inputs, "output_tokens": outputs},
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": json.dumps(value)}],
            }
        ],
    }
