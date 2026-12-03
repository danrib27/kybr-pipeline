# AGENTS.md

## Project Setup and Management

- Python version: 3.12. Don't use newer syntax.
- Dependency management: `uv` and `pyproject.toml`. Never use `pip`
  or a `requirements.txt` file.
- Add a dependency with `uv add <package>`. Never use `uv pip`
  for dependencies.
- Run the app with `make run`.
- Branch from `main` as `<type>/<name>`, with the Conventional Commits
  type: `feature/` (for `feat`), `fix/`, `build/`, `chore/` or `docs/`.
  Use Conventional Commits.
- Stage changes for review. Don't commit to `main` or push without
  being asked.
- Every pull request bumps the version, following Semantic Versioning,
  with `uv version --bump <major|minor|patch>`, which updates
  `pyproject.toml` and `uv.lock`. Turn `## [Unreleased]` in
  `CHANGELOG.md` into `## [<version>] - <YYYY-MM-DD>`. CI fails a pull
  request whose version is not greater than the one on `main`.
- Don't create, install or remove new packages or new files without being
asked.

## Coding Conventions

- Line length at most 79 columns.
- Type-hint public functions and methods, including their return types. Don't
use `return None`.
- Use `pathlib` for path management. Don't use `os.path`.
- Prefer f-strings over `str.format()` or `%` formatting, except in
  logging calls, which take `%s` arguments (Ruff G004).
- Follow EAFP: handle exceptions rather than checking conditions up front.
- Write Google-style docstrings for every public function and method.
- Embrace idiomatic Python like comprehensions, generators, and decorators.

## Tests

- Test the project's own logic and decisions, never that Python, the
  standard library or a third-party library works.
- Don't write tautological tests.

## Project Structure

- Don't create, install, remove packages or files without being asked.
- `src/kybr_pipeline/`: Python package (src layout, `uv_build`).
  The `kybr-pipeline` command runs `kybr_pipeline.cli:main`.
- `tests/`: automated tests. Each module in `src/kybr_pipeline/` have your own
test file with `test_*.py` prefix.
- `infra/`: infrastructure as code.
- `docs/`: project documentation.

## Documentation update

- All new changes must be documented in `CHANGELOG.md`. When applied, link the
commit and issue id.
- Update `CONTRIBUTING.md` when setup, workflow or these rules change.
- Update `README.md` when what the project does, or how it is installed
and used, changes.
- Update `schemas.yml` (dbt) when a model, column or test is added,
removed or altered.
- Never change or remove a published ADR in `docs/decisions.md`, except
  for small fixes (typos, links, wording) that keep its original
  meaning. A new decision gets a new ADR, which amends or supersedes the
  old one; the old ADR only gets its status updated.
