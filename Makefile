# Install vastpp as a uv tool, with the dependency versions pinned in uv.lock,
# and its Claude Code skill.
#
# Override the tool's Python with `make install PYTHON=3.15`, and the skills
# destination with `make install SKILLS_DIR=...`.

# Python for the tool environment, the one in .python-version, which also sets
# the development environment's and CI's. Pinned because the newest Python may
# lack wheels for locked dependencies (e.g. pillow 12.2.0 has none for 3.15),
# which breaks the install where uv may only use wheels (`no-build = true`).
PYTHON ?= $(shell cat .python-version)

# Claude Code loads the skills in this dir in every session.
SKILLS_DIR ?= $(HOME)/.claude/skills
SKILL      := vastpp

.PHONY: help install install-tool install-skill uninstall

help:
	@echo "make install        install the vastpp command and the Claude Code skill"
	@echo "make install-tool   install only the vastpp command, with uv (Python $(PYTHON))"
	@echo "make install-skill  install only the skill, into $(SKILLS_DIR)"
	@echo "make uninstall      remove both"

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
install-tool:
	@set -e; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	uv build --wheel -o "$$tmp" .; \
	uv export -q --frozen --no-dev --no-emit-project --no-hashes -o "$$tmp/constraints.txt"; \
	uv tool install --force --compile-bytecode --python $(PYTHON) --constraints "$$tmp/constraints.txt" "$$tmp"/*.whl

# Only git-tracked files are copied, so editor and OS junk stays out. The skill
# dir is swapped in whole, so files deleted here don't linger in the installed
# copy, and Claude Code (which watches the dir live) never sees it half-copied.
# The previous copy is moved into the temp dir and removed along with it.
install-skill:
	mkdir -p "$(SKILLS_DIR)"
	@set -e; tmp=$$(mktemp -d); trap 'rm -rf "$$tmp"' EXIT; \
	for f in $$(git ls-files skills/$(SKILL)); do \
		d="$$tmp/new/$${f#skills/}"; \
		mkdir -p "$$(dirname "$$d")"; \
		cp "$$f" "$$d"; \
	done; \
	test -f "$$tmp/new/$(SKILL)/SKILL.md" || { echo "no git-tracked skills/$(SKILL)/SKILL.md" >&2; exit 1; }; \
	echo "skill $(SKILL) -> $(SKILLS_DIR)/$(SKILL)"; \
	if [ -e "$(SKILLS_DIR)/$(SKILL)" ]; then mv "$(SKILLS_DIR)/$(SKILL)" "$$tmp/old"; fi; \
	mv "$$tmp/new/$(SKILL)" "$(SKILLS_DIR)/"

uninstall:
	-uv tool uninstall vastpp
	rm -rf "$(SKILLS_DIR)/$(SKILL)"
