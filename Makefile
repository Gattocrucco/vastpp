# Develop, install, and release vastpp. `make help` lists the targets.
#
# Override the tool's Python with `make install PYTHON=3.15`, and the skills
# destination with `make install SKILLS_DIR=...`.

# Refuse -j: the release relies on the order of the prerequisites.
.NOTPARALLEL:

# Python for the tool environment, the one in .python-version, which also sets
# the development environment's and CI's. Pinned because the newest Python may
# lack wheels for locked dependencies (e.g. pillow 12.2.0 has none for 3.15),
# which breaks the install where uv may only use wheels (`no-build = true`).
PYTHON ?= $(shell cat .python-version)

# Claude Code loads the skills in this dir in every session.
SKILLS_DIR ?= $(HOME)/.claude/skills
SKILL      := vastpp

# Dependency cooldown in days, read from `[update] cooldown_days` in prek.toml,
# where it also applies to a bare `prek update`. Lazy (`=`), so only the
# targets that use it pay for reading it.
COOLDOWN_DAYS = $(or $(shell uv run --no-project --python='>=3.11' python -c 'import tomllib; print(tomllib.load(open("prek.toml", "rb"))["update"]["cooldown_days"])'),$(error cannot read [update] cooldown_days from prek.toml))

.PHONY: help
help:
	@echo "Development:"
	@echo "  make setup         install the git hooks (once per clone)"
	@echo "  make lint          run every hook on all files (ARGS=... to pass others)"
	@echo "  make tests         run the tests, measuring coverage (ARGS=... for pytest)"
	@echo "  make covreport     coverage report, also as html in htmlcov/"
	@echo "  make diffcov       coverage of the lines changed since DIFF_BASE (origin/main)"
	@echo "  make update-deps   bump hooks, GitHub Actions and uv.lock, with cooldown"
	@echo "  make build         build the wheel and sdist into dist/"
	@echo "  make check-dist    check what's in dist/ (metadata, and the wheel runs)"
	@echo
	@echo "Install from this working tree:"
	@echo "  make install        the vastpp command and the Claude Code skill"
	@echo "  make install-tool   only the vastpp command, with uv (Python $(PYTHON))"
	@echo "  make install-skill  only the skill, into $(SKILLS_DIR)"
	@echo "  make uninstall      remove both"


################# DEVELOPMENT #################

.PHONY: setup
setup:
	uv run prek install --prepare-hooks

.PHONY: lint
lint:
	uv run prek run $(if $(ARGS),$(ARGS),--all-files)

# The coverage data goes to $COVERAGE_FILE, by default .coverage.
.PHONY: tests
tests:
	uv run pytest --cov $(ARGS)

.PHONY: covreport
covreport:
	uv run coverage html
	uv run coverage report

# Fails if the lines changed since DIFF_BASE are less covered than
# DIFFCOV_FAIL_UNDER percent. Lenient, because the code that talks to ssh and
# vast.ai is hard to test. Writes a markdown report too, which CI shows.
DIFF_BASE ?= origin/main
DIFFCOV_FAIL_UNDER ?= 80
DIFFCOV_REPORT ?= diffcov.md

.PHONY: diffcov
diffcov:
	uv run coverage xml -o coverage.xml
	uv run diff-cover coverage.xml --compare-branch=$(DIFF_BASE) --fail-under=$(DIFFCOV_FAIL_UNDER) --format report:- --format markdown:$(DIFFCOV_REPORT)

# pinact pins the GitHub Actions to commit SHAs of releases at least
# COOLDOWN_DAYS old. prek fails a hook that modifies files, so a second run
# checks it now passes.
PINACT = PINACT_MIN_AGE=$(COOLDOWN_DAYS) GITHUB_TOKEN=$${GITHUB_TOKEN:-$$(gh auth token)} uv run prek run pinact --stage manual --all-files

.PHONY: update-deps
update-deps:
	uv run prek update
	$(PINACT) || $(PINACT)
	uv lock --upgrade

.PHONY: check-committed
check-committed:
	git diff --quiet
	git diff --quiet --staged

.PHONY: build
build:
	# remove stale artifacts, which would be published along
	rm -fr dist
	uv build

# Checks the built dist/: the metadata checks of PyPI, and that the wheel
# installs and runs, reporting the version in pyproject.toml.
.PHONY: check-dist
check-dist:
	uv run twine check --strict dist/*
	@version=$$(uv version --short); \
	got=$$(uv run --isolated --no-project --with "dist/vastpp-$$version-py3-none-any.whl" vastpp --version); \
	echo "the wheel says: $$got"; \
	test "$$got" = "vastpp $$version" || { echo "expected: vastpp $$version" >&2; exit 1; }


################# INSTALL #################

.PHONY: install
install: install-tool install-skill

# The project is built to a wheel and the wheel is installed, instead of
# `uv tool install .`, because:
#   - `uv tool install` ignores uv.lock, so the lock is exported and passed as
#     constraints, to install the dependency versions that were tested
#   - with `no-build = true` in the uv config, `uv tool install` rejects a
#     source directory (and ignores the project's own uv settings, so it can't
#     be lifted here), while `uv build` of this project is still allowed
# The bytecode is compiled at install time, so a read-only tool dir (e.g. under
# a sandbox) doesn't make Python recompile every module on each run.
.PHONY: install-tool
install-tool:
	@set -e; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	uv build --wheel -o "$$tmp" .; \
	uv export -q --frozen --no-dev --no-emit-project --no-hashes -o "$$tmp/constraints.txt"; \
	uv tool install --force --compile-bytecode --python $(PYTHON) --constraints "$$tmp/constraints.txt" "$$tmp"/*.whl

# The skill ships in the package, in src/vastpp/claude_skill: this installs it
# from the working tree, as `vastpp skill install` does from an installed vastpp.
.PHONY: install-skill
install-skill:
	uv run --frozen vastpp skill install --dir "$(SKILLS_DIR)"

.PHONY: uninstall
uninstall:
	-uv tool uninstall vastpp
	rm -rf "$(SKILLS_DIR)/$(SKILL)"
