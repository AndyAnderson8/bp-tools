"""Progress on disk, so a restart never forgets what was already spent."""

import json
import os
from dataclasses import asdict
from pathlib import Path

from .models import CrateRun


class CrateState:
    """
    :param path: JSON file to keep progress in (None = memory only).
    :ivar seen: IDs of crates already handled, or None before the first look
        at the shop.
    """

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self.seen: set[int] | None = None
        self.runs: list[CrateRun] = []

    def load(self) -> None:
        """
        Read saved progress, if there is any.

        :raises ValueError: If the file is damaged. Starting over instead would
            reset the amount spent.
        """
        if self._path is None or not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self.seen = {int(i) for i in data["seen"]}
            self.runs = [CrateRun(**run) for run in data["runs"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{self._path} is damaged ({exc})") from exc

    def save(self) -> None:
        if self._path is None or self.seen is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {"seen": sorted(self.seen), "runs": [asdict(r) for r in self.runs]}
        # Write a copy and swap it in, so a crash can't leave half a file.
        temp = self._path.with_suffix(".tmp")
        with temp.open("w", encoding="utf-8") as file:
            json.dump(data, file, indent=1)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(self._path)
