# xeditor

A local web-based editor for Markdown, Python, HTML, SVG, CSV, and scripts.
The Python distribution packages the sanitized `xeditor` frontend and its
standard-library local server.

Source: <https://github.com/kunwen01/xeditor-pypi>

## Highlights

1. **Run local Python from the server environment** — with `xeditor` running, Python blocks in the document are executed by your local interpreter and show real output; without it you can fall back to in-browser Pyodide.
2. **Mix documents and scripts, preview and run in one place** — Markdown, HTML, SVG, CSV, raw text, diagrams (Mermaid / PlantUML / Graphviz / D2 / Diagrams), and Bash / PowerShell / CMD / Node.js blocks live in one file, with live preview and in-block execution results.

## Install and run

```bash
python -m pip install xeditor
xeditor
```

Then open <http://127.0.0.1:8000/>. The server binds to localhost by default.

```bash
xeditor --port 8001
xeditor --host 0.0.0.0 --no-browser
python -m xeditor --help
```

Binding to `0.0.0.0` exposes the editor and its file, terminal, and code
execution APIs to the network. Use only on a trusted network with appropriate
access controls.

Python 3.9 or newer is required. The local server uses only the Python standard
library. Script execution additionally requires the runtimes you select, such
as Python, Node.js, PowerShell, or Bash.

## Included files

The wheel includes `index.html`, `runtimes.json`, the PNG assets, and the
vendored Mammoth and SheetJS browser libraries. No checkout of `xeditor` is needed
at runtime.

## Development

```bash
python -m pip install -e ".[release]"
python -m build
python -m twine check dist/*
python -m pytest tests
```

## Direct PyPI publishing

Build and validate first:

```bash
python -m build
python -m twine check dist/*
python -m twine upload --repository testpypi dist/*
python -m twine upload dist/*
```

Use a PyPI API token scoped to this project. For automated publishing, prefer
Trusted Publishing rather than storing a long-lived token.

The `Publish PyPI` GitHub Actions workflow builds and uploads the artifacts using
the repository secret `PYPI_API_TOKEN`. The Jupyter Releaser workflows below
remain available for changelog and GitHub Release automation.

## Jupyter Releaser publishing

1. Push this project to a GitHub repository with `pyproject.toml` on `main`.
2. In PyPI, configure a Trusted Publisher for `xeditor` with this
   repository's owner/name, workflow filename `publish-release.yml`, and
   environment name `pypi`.
3. Create a GitHub environment named `pypi`, optionally with required reviewers.
4. Run **Prep Release** manually. It builds the distributions, updates the
   version and changelog, and opens the release PR. Review and merge that PR.
5. Run **Publish Release** manually. Supply the draft release URL if there is
   more than one draft. It publishes the validated artifacts to PyPI and
   finalizes the GitHub Release.

The workflows use `GITHUB_TOKEN`; no separate GitHub PAT is needed. GitHub
Actions must also be allowed to create pull requests in the repository or
organization settings.

## conda-forge publishing

After the sdist is public on PyPI, generate its checksum and submit the recipe:

```bash
python scripts/update_conda_recipe.py --version 0.1.43
```

Submit `recipe/meta.yaml` to `conda-forge/staged-recipes`. Once the feedstock is
created, subsequent releases can use `conda-smithy`'s rerender/update tooling or
the feedstock bot. The conda package name is `xeditor`, while the import
package is `xeditor` and the command is `xeditor`.
