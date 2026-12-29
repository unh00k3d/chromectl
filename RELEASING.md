# Releasing

The version is in one place: `__version__` in `chromectl/__init__.py`. Pushing a tag `vX.Y.Z` makes the
GitHub release. Nothing is published to PyPI.

**Which number?** Before 1.0: a new feature or a behaviour change raises the minor version (0.4.0 → 0.5.0),
a release with fixes only raises the patch version (0.5.0 → 0.5.1).

**While you work:** put what users will notice under `## [Unreleased]` in `CHANGELOG.md`.

**To release**, on an up-to-date `master` whose `test` and `build` jobs are green:

1. Set `__version__`.
2. In `CHANGELOG.md`, put `## [X.Y.Z] - YYYY-MM-DD` under an empty `## [Unreleased]`, above the notes.
   That section becomes the text of the release.
3. Check, commit, tag and push:

   ```bash
   python scripts/release.py check --tag vX.Y.Z
   git commit -am "release: X.Y.Z"
   git tag -a vX.Y.Z -m "chromectl X.Y.Z"
   git push --atomic origin master vX.Y.Z
   ```

The [workflow](.github/workflows/ci.yml) then runs the tests that need no browser, builds and checks the
files, creates the release and installs it once with `install.sh`. The release has the wheel, the sdist,
the six `cx-*` front-ends and their `SHA256SUMS`.

The browser tests run on every push to `master` but do not hold up a release, because some of them measure
time and fail on a busy machine. Nor does the `macOS` job, which can wait long for a machine. Read their
failures before you tag. Run the whole suite locally with `pytest`.

`install.sh` is not part of a release: people get the one on `master`, from the moment it is pushed, and it installs the
latest release. So it has to work with the released version as well as with the next one.

**When it fails** before the release exists: fix it, delete the tag (`git push origin :vX.Y.Z` and
`git tag -d vX.Y.Z`) and tag again. Once a release exists, leave its tag alone and release the next patch version.
