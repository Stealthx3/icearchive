from __future__ import annotations

from pathlib import Path

import pytest

from icearchive import __version__
from icearchive.cli import main


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_config_check_ok(
    settings_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ICEARCHIVE_CONFIG", raising=False)
    assert main(["--config", str(settings_file), "config", "check"]) == 0
    out = capsys.readouterr()
    assert "OK" in out.out
    assert "placeholder" not in out.out + out.err


def test_config_check_bad_kek(settings_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    kek = settings_file.parent / "kek"
    kek.write_text("zz" * 32, encoding="utf-8")
    assert main(["--config", str(settings_file), "config", "check"]) == 1
    assert "not hexadecimal" in capsys.readouterr().err


def test_config_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--config", str(tmp_path / "none.toml"), "config", "check"]) == 2
    assert "not found" in capsys.readouterr().err


def test_config_check_prints_warnings(
    settings_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = settings_file.read_text(encoding="utf-8").replace("channels =", "chanels =")
    settings_file.write_text(text, encoding="utf-8")
    assert main(["--config", str(settings_file), "config", "check"]) == 0
    assert "WARN unknown setting discord.chanels" in capsys.readouterr().err
