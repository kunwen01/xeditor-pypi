import hashlib
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

import xeditor


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "update_conda_recipe.py"
RECIPE = SCRIPT.parents[1] / "recipe" / "meta.yaml"
SPEC = importlib.util.spec_from_file_location("update_conda_recipe", SCRIPT)
UPDATER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(UPDATER)


class Response(io.BytesIO):
    pass


def test_update_recipe_from_placeholder(tmp_path):
    recipe = tmp_path / "meta.yaml"
    recipe.write_text(
        '{% set version = "0.0.1" %}\n'
        "package:\n"
        "  name: xeditor\n"
        "  version: {{ version }}\n"
        "source:\n"
        "  url: https://pypi.org/packages/source/x/xeditor/xeditor-{{ version }}.tar.gz\n"
        "  sha256: REPLACE_WITH_SDIST_SHA256\n",
        encoding="utf-8",
    )
    payload = b"sdist content"
    metadata = {
        "urls": [{"packagetype": "sdist", "url": "https://files.pythonhosted.org/fake.tar.gz"}]
    }

    def fake_urlopen(url, timeout):
        return Response(payload) if str(url).endswith(".tar.gz") else Response(json.dumps(metadata).encode())

    with patch.object(UPDATER, "urlopen", fake_urlopen):
        with patch("sys.argv", ["update", "--version", "9.8.7", "--recipe", str(recipe)]):
            UPDATER.main()

    updated = recipe.read_text(encoding="utf-8")
    assert '{% set version = "9.8.7" %}' in updated
    assert "https://pypi.org/packages/source/x/xeditor/xeditor-{{ version }}.tar.gz" in updated
    assert hashlib.sha256(payload).hexdigest() in updated


def test_recipe_matches_package():
    recipe = RECIPE.read_text(encoding="utf-8")
    assert '{% set version = "' + xeditor.__version__ + '" %}' in recipe
    assert "https://pypi.org/packages/source/x/xeditor/xeditor-{{ version }}.tar.gz" in recipe
    assert "home: https://github.com/kunwen01/xeditor-pypi" in recipe
