"""Capture choices the owner hasn't made yet, each set to the most protective option."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CapturePolicy:
    """Choices the owner hasn't made yet, set to the most protective option. One place each.

    * ``keep_edit_history``: keep earlier versions of an edited message (default: only the latest).
    * ``capture_bots``: archive bot and webhook messages, which can repost an excluded member's
      words (default: no).
    * ``max_attachment_bytes``: larger files keep their metadata only (default: 100 MB).
    """

    keep_edit_history: bool = False
    capture_bots: bool = False
    max_attachment_bytes: int = 100 * 1024 * 1024
