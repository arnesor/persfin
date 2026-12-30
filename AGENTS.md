# persfin

## Commands

- Use Python 3.13+ and `uv`; install the locked environment with `uv sync`.
- Run the interactive bank-import CLI with `uv run persfin-cli [--from-date YYYY-MM-DD]`;
  `persfin` is the same command.
- Verify changes with the same checks as CI: `uv run pre-commit run --all-files`
  (ruff, rumdl and file checks; fixes files in place),
  `uv run mypy src tests` (strict), `uv run deptry .`, and `uv run pytest`.
  CI also requires at least 50% coverage.
  Run one test with `uv run pytest tests/test_callback.py::test_times_out`.

## Project Template

- Tooling and CI files come from [uv-template](https://github.com/arnesor/uv-template) through cruft.
  Check for template changes with `cruft check` and apply them with `cruft update`.
  Make changes that suit all projects in the template, not here.
- `.cruft.json` skips `uv.lock` and `tests/test_main.py`; run `uv lock` after an update.
- persfin deliberately requires Python 3.13, while the template supports 3.12.
  Keep this in `pyproject.toml`, `tests.yml`, `sonar-project.properties` and `CONTRIBUTING.md`.
- Raising `project.version` on `main` publishes a GitHub release.

## Application Boundaries

- The importable package is `src/persfin`, and `persfin.cli:main` is the entry point.
- Keep Enable Banking HTTP/JWT logic in `services/enablebanking.py`.
- `core/callback.py` listens on `127.0.0.1:8000` only while a bank login is in progress.
  It requires `localhost.pem` and `localhost-key.pem` in `~/.persfin/certs/`,
  and must never log or show the authorisation code.
- The CLI persists session tokens in `~/.persfin/session_cache_<APP_ID>.json`
  and writes CSV exports to `data/`.
- `persfin-cli sync` (`unattended.py`) is the scheduled run: it must never prompt or open a browser,
  and alerts must not contain account details.
  Its systemd units and scripts are in `deploy/`.

## Configuration And Testing

- `core.config.Settings` reads `.env` from the working directory.
  `APP_ID` and `PEM_FILE` are required;
  copy `.env.example` and keep the Enable Banking PEM key at the repository root.
  Do not expose or commit either secret.
- Tests mock all Enable Banking calls where they are used, such as `persfin.cli.start_auth`,
  so they never reach the network.
- Ruff targets Python 3.13, checks annotations and Google-style public docstrings, and formats code;
  tests have annotation/docstring exceptions configured in `pyproject.toml`.
