# Release workflow

Read `AGENTS.md` first. Publish only when the user explicitly authorizes it.
The repository is `cosmicc/media-manager`; use three-part versions such as `5.7.0` and preserve historical tags.

1. Preserve unrelated files and all state. Update `VERSION`, `guard.py`, the
   `media-manager` image tag in `compose.yaml`, and the dated Added/Changed/Fixed
   changelog entry together. Never commit credentials or integration reference archives.
2. Validate the complete test suite locally and on Python 3.12, syntax, JavaScript,
   release metadata, container build and standard/cleanup/orphan Compose profiles.
   Check `sh -n install.sh`, the three `scripts/snapraid-guarded*` wrappers and
   their tracked executable modes after launcher/workflow changes. Include
   `snapraid_guarded.py` and `scripts/guarded_install.py` in syntax checks.
   Use disposable configuration and API fixtures. Check the dashboard in desktop
   and mobile sizes after UI changes.
3. Commit authorized files on a feature branch, push and open a release PR. If a
   `dev` branch exists, route the feature through it first. Wait for checks on the
   exact head SHA, then merge with a matching-head guard.
4. Verify main Tests and Publish release workflows at the merge SHA. The workflow
   publishes `media-manager vVERSION` as a stable GitHub Latest release.
5. Verify the tag peels to the merge SHA, query
   `gh api repos/cosmicc/media-manager/releases/latest`, and compare every source
   archive file against the merged tree, including version metadata.

Publishing a release does not authorize deploying to either production host.
Never reset journals or claim fixture tests validate real disks, NFS or SMART.

## Explicit same-version rerelease

Use only when the user explicitly asks to replace an already published version.
Keep VERSION and version metadata unchanged; amend the existing changelog entry.
Record the current release ID, target and remote tag object SHA before changes.
Preserve the existing release and its assets; retain the old merge in main history.

Create/merge a PR after exact-head checks, verify main Tests, then dispatch the
Publish release workflow on main and verify its tests. Its existing-release branch
intentionally leaves publication unchanged. After success, update the remote tag
to the exact new merge with `git push --force-with-lease=refs/tags/vVERSION:OLD_SHA
origin NEW_SHA:refs/tags/vVERSION`. A changed remote tag must refuse the update.
Update that existing GitHub Release's target, changelog notes and Latest flag with
`gh release edit`, using `--verify-tag`. Do not delete/recreate the release or use
an unconditional force push. Refresh the local tag explicitly and repeat all
tag, release-ID/target, stable Latest and source-archive file/mode checks. A green
workflow with “release already exists” alone is not evidence of a rerelease.

## Library management (v5.0)

For library changes, include the isolated PostgreSQL TLS tests, verify the host-only bundle and preview approval, and exercise the dashboard in both browser sizes. See [library operations](library.md).
