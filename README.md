# Harness

Harness is a planned Python 3.11+ CLI for running a small team of interactive Codex sessions in a trusted Git repository. Each root keeps its own terminal and native children. The design supports exchanging work between roots and carrying a durable job across a context refresh.

Development began with a disposable two-terminal experiment. Two interactive roots exchanged a decision within their original active turns on the first tested host. The compatibility report records the precise fixture, supported observations and remaining gates. [Codex 0.173.0 on macOS](docs/compatibility/codex-0.173.0-macos.md)

## Local CI

The public Harness repository uses Git's SHA-256 object format. Clone the origin to inherit that format. For an independently initialized checkout intended to push here, use `git init -b main --object-format=sha256`. Run `git rev-parse --show-object-format` to inspect a checkout. GitHub documents Git 2.30+ for SHA-256 and 2.41+ for cloning an empty SHA-256 repository. [GitHub repository formats](https://docs.github.com/en/repositories/creating-and-managing-repositories/about-repositories#about-sha-256-repositories)

From the repository root, create the development environment and run the same gate used for review.

```sh
python3.11 -I -m venv .venv
.venv/bin/python -I -m pip install -r requirements-dev.txt
.venv/bin/python -I scripts/ci.py
```

Run the last command before committing and pushing each build slice. It checks Ruff formatting and lint, Git diff whitespace, local Markdown file links and the pytest suite. The tests exercise a synthetic wheel in a fresh environment. Once Harness has package metadata, CI also builds the real wheel, installs it in a second clean environment, checks dependencies and the installed version, and runs `harness --help` outside the checkout.

GitHub Actions invokes the same command on Ubuntu with Python 3.11 and macOS with Python 3.12 for pull requests and pushes to `main`. A version tag runs both checks before building and retaining the candidate artifact. [Workflow](.github/workflows/ci.yml)

## First prototype

The first working prototype targets **v0.0.1**. Its gate is a clean wheel install and two independently launched interactive roots with inspectable state. Native host results are recorded separately from automated checks.

To prepare the wheel for the prototype gate, run the local candidate build from the clean candidate commit.

```sh
.venv/bin/python -I scripts/ci.py --release-tag v0.0.1
```

The candidate build checks that the proposed tag name matches the package version and writes the tested wheel and its SHA-256 checksum to `dist/v0.0.1/`. Use that exact wheel for the two-terminal test and record its digest. Verify hosted CI on the same commit before public distribution. If a later build produces a different digest, qualify that artifact before distribution.
