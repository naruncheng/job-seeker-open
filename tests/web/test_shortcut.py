from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner
from werkzeug.serving import make_server

from jobs.cli import main
from jobs.web import app as app_module
from jobs.web.app import create_app
from jobs.web.shortcut import ICON, already_running, create_shortcut


@pytest.mark.skipif(os.name != "nt", reason="Windows shortcuts")
def test_creates_a_shortcut_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UV", r"C:\Some Folder\uv.exe")
    path = create_shortcut(tmp_path)
    assert path == tmp_path / "Job Seeker.lnk"
    data = path.read_bytes().replace(b"\0", b"")  # its text is UTF-16
    assert rb'"C:\Some Folder\uv.exe" run jobs web' in data
    assert ICON.exists()


def test_web_opens_the_running_copy_instead_of_a_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = make_server("127.0.0.1", 0, create_app(db_path=tmp_path / "jobs.db"))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    url = f"http://127.0.0.1:{server.port}/"
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    monkeypatch.setattr(app_module, "create_app", lambda: pytest.fail("started a second copy"))
    try:
        result = CliRunner().invoke(main, ["web", "--port", str(server.port)])
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
    assert result.exit_code == 0, result.output
    assert opened == [url]
    assert not already_running(url)
