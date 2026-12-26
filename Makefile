# OpenZIM MCP Development Makefile

.PHONY: help install install-dev install-hooks setup-dev check-tools test test-cov test-with-zim-data test-integration test-live test-live-docker benchmark lint format type-check security download-test-data download-test-data-all list-test-data clean clean-test-data site-install site-dev site-check site-build check-links build publish publish-test run check ci

help:  ## Show this help message
	@uv run python scripts/generate_help.py

install:  ## Install production dependencies
	uv sync --no-dev

install-dev:  ## Install development dependencies
	uv sync

install-hooks:  ## Install pre-commit hooks
	@echo "Installing pre-commit hooks..."
	uv run pre-commit install
	@echo "Pre-commit hooks installed successfully"

setup-dev:  ## Setup complete development environment
	uv run python scripts/setup_dev_env.py

check-tools:  ## Verify required tools are available
	@uv run python scripts/check_tools.py

test:  ## Run tests
	uv run pytest

test-cov:  ## Run tests with coverage
	uv run pytest --cov=openzim_mcp --cov-report=html --cov-report=term-missing --cov-report=xml

test-with-zim-data:  ## Run tests with ZIM test data
	@uv run python scripts/run_with_env.py ZIM_TEST_DATA_DIR=test_data/zim-testing-suite uv run pytest

test-integration:  ## Run integration tests only
	uv run pytest tests/test_integration.py -v

test-live:  ## Run live-server tests (spawn real subprocesses; binds loopback ports)
	uv run pytest -m live tests/live/ --no-cov

test-live-docker:  ## Run docker live tests only (requires docker daemon; ~10min first build)
	uv run pytest -m "live and docker" tests/live/ --no-cov

benchmark:  ## Run performance benchmarks (selects tests marked/named "benchmark")
	@echo "Running performance benchmarks..."
	uv run pytest -k "benchmark" -v --benchmark-only
	@echo "Benchmark completed. Results saved to .benchmarks/"

site-install:  ## Install the docs site's Node dependencies (website/node_modules)
	cd website && npm ci --ignore-scripts

site-dev:  ## Serve the docs site with live reload at http://localhost:4321/openzim-mcp/
	@test -d website/node_modules || $(MAKE) site-install
	@echo "The site is served under its base path — http://localhost:4321/openzim-mcp/"
	@echo "The bare root returns 404. Stop with Ctrl-C, or, if Astro detached it"
	@echo "(--background, or an AI-agent environment): cd website && npx astro dev stop"
	cd website && npm run dev

site-check:  ## Type-check the docs site without building it
	@test -d website/node_modules || $(MAKE) site-install
	cd website && npm exec --no-install -- astro check

site-build:  ## Build the documentation site (website/dist)
	cd website && npm ci --ignore-scripts && npm exec --no-install -- astro check && npm run build

check-links:  ## Check docs links (needs `make site-build` first; add EXTERNAL=1 to probe URLs)
	uv run python scripts/check_docs_links.py $(if $(EXTERNAL),--external,)

lint:  ## Run linting
	uv run flake8 openzim_mcp tests
	uv run isort --check-only openzim_mcp tests
	uv run black --check openzim_mcp tests

format:  ## Format code
	uv run black openzim_mcp tests
	uv run isort openzim_mcp tests

type-check:  ## Run type checking
	uv run mypy openzim_mcp

security:  ## Run security scans (fails on bandit/pip-audit findings)
	@echo "Running security scans..."
	@echo "Running bandit security scan..."
	uv run bandit -r openzim_mcp -ll
	@echo "Running pip-audit dependency scan..."
	# --skip-editable so pip-audit doesn't try to look up the project
	# itself on PyPI. ``uv sync`` installs ``openzim-mcp`` in editable
	# mode, and during a release the local version (e.g. 2.0.0a7) is
	# by definition not yet on PyPI — without the skip, pip-audit
	# emits "Dependency not found on PyPI and could not be audited:
	# openzim-mcp (X.Y.ZaN)" and exits 1, blocking the release. Only
	# our project is editable; third-party deps still get audited.
	# The accepted advisories live in .github/pip-audit-ignore.txt, shared
	# with the CI gate in .github/workflows/test.yml.
	uv run pip-audit --skip-editable $$(sed -e 's/#.*//' -e 's/[[:space:]]//g' .github/pip-audit-ignore.txt | grep -v '^$$' | sed 's/^/--ignore-vuln=/')

download-test-data:  ## Download ZIM test data files
	uv run python scripts/download_test_data.py --priority 1

download-test-data-all:  ## Download all ZIM test data files
	uv run python scripts/download_test_data.py --all

list-test-data:  ## List available ZIM test data files
	uv run python scripts/download_test_data.py --list

clean:  ## Clean up generated files
	@uv run python scripts/clean.py

clean-test-data:  ## Clean downloaded test data
	@uv run python scripts/clean_test_data.py

build:  ## Build distribution packages
	@echo "Building distribution packages..."
	uv build
	@echo "Build completed. Check dist/ directory."

publish:  ## Publish to PyPI (requires authentication)
	@echo "Publishing to PyPI..."
	@echo "Note: Ensure you have proper authentication configured"
	uv publish

publish-test:  ## Publish to TestPyPI (requires authentication)
	@echo "Publishing to TestPyPI..."
	@echo "Note: Ensure you have proper authentication configured"
	uv publish --publish-url https://test.pypi.org/legacy/

run:  ## Run the server (requires ZIM_DIR environment variable)
	@uv run python scripts/run_server.py

check: lint type-check security test  ## Run all checks (lint, type-check, security, test)

ci: install-dev check  ## Run CI pipeline
