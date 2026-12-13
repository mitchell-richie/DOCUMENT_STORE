"""An OCR engine that loads its models on first use."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)


class LazyEngine:
    """Creates the OCR engine on first use.

    Loading the models takes time, and a run served entirely from the OCR
    cache never needs them.
    """

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._engine: Any = None

    def predict(self, input: str) -> Any:
        if self._engine is None:
            log.info("loading OCR models")
            self._engine = self._factory()
        return self._engine.predict(input)
