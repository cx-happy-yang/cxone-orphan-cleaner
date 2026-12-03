# Development and release

Not needed to run the tool. Customers use the prebuilt binary from the [releases page](https://github.com/cx-happy-yang/cxone-orphan-cleaner/releases).

## Run the tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

## Build the binary locally

PyInstaller cannot cross-compile; build on the same OS/arch as the target host.

```bash
./build.sh            # creates .venv, runs tests, builds dist/cxone-orphan-cleaner
```

Windows: `py -m venv .venv`, `.venv\Scripts\pip install -r requirements-dev.txt`, then
`.venv\Scripts\pyinstaller --onefile --name cxone-orphan-cleaner --collect-submodules CheckmarxPythonSDK cxone_orphan_cleaner.py`.

## Release (Linux binary via GitHub Actions)

`.github/workflows/publish.yml` builds on `ubuntu:22.04` (old glibc, so it runs on Ubuntu 22.04+, RHEL 9+, Debian 12+), runs the tests, builds with PyInstaller and publishes the binary plus a `.sha256` to a GitHub release.

1. Bump `__version__` in `cxone_orphan_cleaner.py` (it must match the tag).
2. Tag and push (sign the tag):

```bash
git tag -s v0.0.4 -m "v0.0.4" && git push origin v0.0.4
```

Run the workflow manually (Actions → Publish → *Run workflow*) to get the binary as a build artifact without cutting a release.

## Run from source

`pip install -r requirements.txt && python cxone_orphan_cleaner.py --env-file config.env` (Python 3.9+). This is also the way to run it on macOS or Windows, where no prebuilt binary is published.
