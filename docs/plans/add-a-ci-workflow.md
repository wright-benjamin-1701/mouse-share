# Add a CI workflow

**Status:** implemented by agent-loop

Add a single workflow, .github/workflows/ci.yml, triggered on push and pull request. A required Ubuntu job installs the linux and dev extras from uv.lock with Python 3.12 and runs ruff, mypy and the unit tests with QT_QPA_PLATFORM=offscreen. A second matrix job runs only the unit tests on macOS and Windows, with job-level continue-on-error so failures do not fail the run. The commands are the ones already in docs/runbook.md, which gets a short CI note. I did not run ruff, mypy or the tests while planning, so the implementer must check them on Python 3.12 and fix any small existing failures. The workflow itself can only be proven once it is pushed to GitHub.

## Step 1: mouse-share

Add a GitHub Actions workflow and document it. There is no `.github` directory yet.

1. Create `.github/workflows/ci.yml` with this content:

```yaml
name: CI

on:
  push:
  pull_request:

permissions:
  contents: read

env:
  UV_PYTHON: "3.12"

jobs:
  linux:
    name: Lint, types and unit tests (Ubuntu)
    runs-on: ubuntu-latest
    timeout-minutes: 15
    env:
      QT_QPA_PLATFORM: offscreen
    steps:
      - uses: actions/checkout@v6
      - uses: astral-sh/setup-uv@v7
        with:
          enable-cache: true
      - name: Install dependencies
        run: uv sync --locked --extra linux --extra dev
      - name: Lint
        run: uv run --no-sync ruff check src/ tests/
      - name: Type check
        if: ${{ !cancelled() }}
        run: uv run --no-sync mypy src/
      - name: Unit tests
        if: ${{ !cancelled() }}
        run: uv run --no-sync python -m pytest tests/unit/ -v

  other-platforms:
    name: Unit tests (${{ matrix.os }})
    runs-on: ${{ matrix.os }}
    timeout-minutes: 15
    # Not yet known to pass: report failures without failing the run
    continue-on-error: true
    strategy:
      fail-fast: false
      matrix:
        include:
          - os: macos-latest
            extras: --extra macos --extra dev
          - os: windows-latest
            extras: --extra dev
    env:
      QT_QPA_PLATFORM: offscreen
    steps:
      - uses: actions/checkout@v6
      - uses: astral-sh/setup-uv@v7
        with:
          enable-cache: true
      - name: Install dependencies
        run: uv sync --locked ${{ matrix.extras }}
      - name: Unit tests
        run: uv run --no-sync python -m pytest tests/unit/ -v
```

Notes: `continue-on-error` must stay at job level, not on a step, and must not be added to the `linux` job. `linux`, `macos` and `dev` are optional-dependency extras in `pyproject.toml`, so use `--extra`, not `--group`. Windows needs no platform extra. `evdev` is built from source on Linux; the Ubuntu runner is expected to have the compiler and headers. No current unit test imports PySide6, so do not add apt packages or xvfb.

2. In `docs/runbook.md`, directly after the code block under `### Development mode (with tests)` (section 3) and before the `---`, add a short paragraph: GitHub Actions (`.github/workflows/ci.yml`) runs these checks on every push and pull request with Python 3.12 on Ubuntu; it also runs the unit tests on macOS and Windows, where failures are shown but don't fail the run until those jobs are known to pass (then remove `continue-on-error`). `README.md` needs no change.

3. Verify locally on Python 3.12. The existing `.venv` uses another Python version, so use a separate environment and leave `.venv` alone. In one shell:

```bash
export UV_PYTHON=3.12 UV_PROJECT_ENVIRONMENT=/tmp/mouse-share-ci QT_QPA_PLATFORM=offscreen
uv sync --locked --extra linux --extra dev
uv run --no-sync ruff check src/ tests/
uv run --no-sync mypy src/
uv run --no-sync python -m pytest tests/unit/ -v
uv run --no-sync --with pyyaml python -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"
```

If ruff, mypy or a test already fails, make the smallest correct fix in the affected file without changing behaviour. Do not weaken the ruff or mypy settings in `pyproject.toml`, or skip or deselect tests to get a pass. `tests/unit/test_app.py::TestStateTransitions::test_run_transitions_to_active_local` binds the real default ports 24800-24802, so it fails if mouse-share is already running on the machine; if that is the cause, leave it and say so. If something can't be run in the container (for example no compiler for evdev, or no network), report that rather than working around it.

No new unit tests are needed for a workflow file. Do not push. In your final report, state which checks were run and their results, and that the workflow itself, including the macOS and Windows jobs, has not run until it is pushed to GitHub.
