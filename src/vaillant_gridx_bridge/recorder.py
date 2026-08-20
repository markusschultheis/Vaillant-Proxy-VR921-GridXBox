from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


class EventRecorder:
    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path else None

    def write(self, kind: str, data: Mapping[str, Any]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            "data": dict(data),
        }
        line = json.dumps(record, separators=(",", ":"), ensure_ascii=True) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
