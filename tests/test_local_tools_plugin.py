from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

# src/hermes/ is not part of the router package (it is seeded into each room's
# container), so load the plugin's handlers by file path — same approach as
# tests/test_dev_sync_src.py. tools.py has no relative imports, so this works
# without a package context.
_TOOLS_PATH = (
    Path(__file__).parent.parent / "src" / "hermes" / "plugin" / "local-tools" / "tools.py"
)
_spec = importlib.util.spec_from_file_location("local_tools_tools", _TOOLS_PATH)
assert _spec is not None and _spec.loader is not None
local_tools = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(local_tools)


def _share(path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Call handle_share_file with HERMES_HOME pointed at a temp directory.

    Args:
        path: The file to share.
        home: Stand-in for the container's /opt/data.
        monkeypatch: Pytest monkeypatch fixture.

    Returns:
        The handler's parsed JSON result.
    """
    monkeypatch.setenv("HERMES_HOME", str(home))
    result: dict[str, object] = json.loads(local_tools.handle_share_file({"path": str(path)}))
    return result


def test_share_file_copies_into_the_outbox_and_returns_a_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The happy path: a copy under outbox/<token>/ plus an outbox:// link."""
    source = tmp_path / "summary.md"
    source.write_text("# 摘要\n", encoding="utf-8")
    home = tmp_path / "opt-data"

    result = _share(source, home, monkeypatch)

    link = str(result["link"])
    assert link.startswith("outbox://")
    token = link.removeprefix("outbox://")
    # 43 characters is what secrets.token_urlsafe(32) produces, which is what
    # the router's marker regex matches.
    assert len(token) == 43
    assert result["filename"] == "summary.md"
    assert result["bytes"] == source.stat().st_size
    copied = home / "outbox" / token / "summary.md"
    assert copied.read_text(encoding="utf-8") == "# 摘要\n"
    # A copy, not a move: the agent may still be working with the original.
    assert source.exists()


def test_share_file_accepts_a_source_outside_hermes_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hr tool writes its xlsx to /tmp, so /opt/data is not a requirement."""
    source = tmp_path / "elsewhere" / "payroll.xlsx"
    source.parent.mkdir()
    source.write_bytes(b"PK\x03\x04")
    home = tmp_path / "opt-data"

    result = _share(source, home, monkeypatch)

    assert "error" not in result
    assert result["filename"] == "payroll.xlsx"


def test_share_file_reports_a_missing_path_as_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A path that isn't a regular file comes back as an error the agent can read."""
    home = tmp_path / "opt-data"

    result = _share(tmp_path / "nope.md", home, monkeypatch)

    assert "error" in result
    assert "link" not in result
    assert not (home / "outbox").exists()


def test_share_file_refuses_a_file_over_the_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Oversize is refused in the container too, not only at the router."""
    monkeypatch.setattr(local_tools, "_SHARE_MAX_BYTES", 8)
    source = tmp_path / "big.bin"
    source.write_bytes(b"x" * 9)
    home = tmp_path / "opt-data"

    result = _share(source, home, monkeypatch)

    assert "error" in result
    assert not (home / "outbox").exists()


def test_share_file_requires_a_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty path argument is an error, not an empty outbox directory."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "opt-data"))

    result = json.loads(local_tools.handle_share_file({}))

    assert "error" in result


def test_share_file_sanitizes_the_filename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control characters never reach a filename the router puts in a header."""
    source = tmp_path / "re\nport.md"
    source.write_text("x", encoding="utf-8")
    home = tmp_path / "opt-data"

    result = _share(source, home, monkeypatch)

    assert result["filename"] == "re_port.md"


def test_list_meetings_passes_the_users_words_to_the_skill_script(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, list[str]]] = []

    def fake_run(script: Path, argv: list[str], **_: object) -> str:
        calls.append((script, argv))
        return "{}"

    monkeypatch.setattr(local_tools, "_run", fake_run)

    local_tools.handle_list_meetings({"start": "下週一", "end": "下週五"})
    local_tools.handle_list_meetings({"start": "明天", "end": "明天", "scope": "rooms"})
    local_tools.handle_list_meetings(
        {"start": "明天", "end": "明天", "scope": "rooms", "room": "中"}
    )
    local_tools.handle_list_meetings({"start": "明天", "end": "明天", "scope": "全部"})

    assert [argv for _, argv in calls] == [
        ["--from=下週一", "--to=下週五", "--scope=mine"],
        ["--from=明天", "--to=明天", "--scope=rooms"],
        ["--from=明天", "--to=明天", "--scope=rooms", "--room=中"],
        ["--from=明天", "--to=明天", "--scope=mine"],
    ]


def test_calendar_tools_run_scripts_that_ship_with_the_skill() -> None:
    """The plugin and the skill are separate templates, so the path can drift."""
    scripts = (
        local_tools._MEETINGS_SCRIPT,
        local_tools._BOOKING_SCRIPT,
        local_tools._MOVING_SCRIPT,
    )
    for script in scripts:
        relative = script.relative_to(local_tools._HERMES_HOME / "skills")
        assert (_TOOLS_PATH.parents[2] / "skill" / relative).is_file()


def test_calendar_tools_refuse_a_missing_last_day_instead_of_assuming_one_day() -> None:
    meeting = {"title": "x", "start": "下週一", "time": "10:30-11:30", "rooms": ["小"]}

    assert "end" in json.loads(local_tools.handle_list_meetings({"start": "下週一"}))["error"]
    assert "end" in json.loads(local_tools.handle_book_meetings(meeting))["error"]


def test_book_meetings_accepts_rooms_as_a_list_or_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(local_tools, "_run", lambda _s, argv, **_k: calls.append(argv) or "{}")
    meeting = {"title": "--(RD) daily", "start": "下週一", "end": "下週五", "time": "10:30-11:30"}

    local_tools.handle_book_meetings({**meeting, "rooms": ["小", "大"]})
    local_tools.handle_book_meetings({**meeting, "rooms": "小, 大"})

    assert calls[0] == calls[1]
    assert calls[0][:4] == [
        "--title=--(RD) daily",
        "--from=下週一",
        "--to=下週五",
        "--time=10:30-11:30",
    ]
    assert calls[0][4:] == ["--rooms", "小", "大"]


def test_book_meetings_names_what_is_missing() -> None:
    result = json.loads(
        local_tools.handle_book_meetings({"title": "x", "start": "明天", "end": "明天"})
    )

    assert result == {"error": "缺少參數：time、rooms"}


def test_move_meeting_passes_the_users_words_and_names_what_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(local_tools, "_run", lambda _s, argv, **_k: calls.append(argv) or "{}")

    local_tools.handle_move_meeting({"title": "(RD) daily", "day": "下週三", "to_room": "大"})
    result = json.loads(local_tools.handle_move_meeting({"title": "x", "day": "下週三"}))

    assert calls == [["--title=(RD) daily", "--day=下週三", "--to=大"]]
    assert "to_room" in result["error"]
