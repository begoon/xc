# Releasing xcfm

## One-time setup

Register the GitHub Actions workflow as a trusted publisher on both indexes.
Sign in with an account that can manage the package.

| Index | Owner | Repository | Workflow filename | Environment |
| --- | --- | --- | --- | --- |
| [PyPI](https://pypi.org/manage/project/xcfm/settings/publishing/) | `begoon` | `xc` | `publish.yml` | `pypi` |
| [TestPyPI](https://test.pypi.org/manage/project/xcfm/settings/publishing/) | `begoon` | `xc` | `publish.yml` | `testpypi` |

If `xcfm` has yet to be created on TestPyPI, register the workflow as a
[pending publisher](https://test.pypi.org/manage/account/publishing/) there.
The first successful upload creates the project. See the
[PyPI trusted publishing setup guide](https://docs.pypi.org/trusted-publishers/adding-a-publisher/).

## Publish a release

1. Run `just version +1` for a patch release, or pass the intended version
   to `just version`. Update `CHANGELOG.md` for that version.
2. Run `python3 -m unittest discover -s tests`. Run `just install` if you
   want to update your local `~/bin/xc`.
3. Commit the release changes and push the commit to `origin/main`.
4. Run `just publish` to create and push the annotated version tag.
5. Check the [Publish xcfm workflow](https://github.com/begoon/xc/actions/workflows/publish.yml).
   It builds and tests the distributions, uploads them to TestPyPI, compares
   their checksums with the published files, then uploads the same distributions
   to [PyPI](https://pypi.org/project/xcfm/).

If a job fails after the tag push, fix the underlying issue and use GitHub
Actions to rerun the failed jobs. If the source needs to change, release a
new version.
