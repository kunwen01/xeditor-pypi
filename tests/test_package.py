import contextlib
import io
import json
import sys
from importlib.metadata import metadata
from importlib.resources import files
from unittest.mock import patch

import xeditor
from xeditor import cli


def test_version():
    assert xeditor.__version__ == "0.1.43"


def test_project_metadata():
    package_metadata = metadata("xeditor")
    assert package_metadata["Version"] == xeditor.__version__
    assert package_metadata.get_all("Project-URL") == [
        "Repository, https://github.com/kunwen01/xeditor-pypi"
    ]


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
    package = files("xeditor")
    for name in ("index.html", "runtimes.json", "logo.png", "mix.md.png", "vendor/xlsx.full.min.js", "vendor/mammoth.browser.min.js"):
        assert package.joinpath(name).is_file(), name
    runtimes = json.loads(package.joinpath("runtimes.json").read_text(encoding="utf-8"))
    assert "python" not in runtimes
    assert {"bash", "powershell", "pwsh", "cmd", "node"} <= runtimes.keys()
