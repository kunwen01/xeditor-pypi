import contextlib
import io
import json
import sys
from importlib.resources import files
from unittest.mock import patch

import mixed_md_editor
from mixed_md_editor import cli


def test_version():
    assert mixed_md_editor.__version__ == "0.1.42"


def test_cli_help():
    output = io.StringIO()
    with patch.object(sys, "argv", ["xeditor", "--help"]):
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                cli.main()
            except SystemExit as exc:
                assert exc.code == 0
    assert "--port" in output.getvalue()


def test_package_assets():
    package = files("mixed_md_editor")
    for name in ("index.html", "runtimes.json", "logo.png", "mix.md.png", "vendor/xlsx.full.min.js", "vendor/mammoth.browser.min.js"):
        assert package.joinpath(name).is_file(), name
    runtimes = json.loads(package.joinpath("runtimes.json").read_text(encoding="utf-8"))
    assert "python" not in runtimes
    assert {"bash", "powershell", "pwsh", "cmd", "node"} <= runtimes.keys()
