# Release workflow

Read `AGENTS.md` first. Publish only when the user explicitly authorizes it.
The repository is `cosmicc/media-manager`; use two-part versions such as `3.0`.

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
