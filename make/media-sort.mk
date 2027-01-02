MEDIA_SORT_MIGRATION_MANIFEST ?= state/media-sort/legacy-migration-manifest.json
MEDIA_SORT_MIGRATION_PLAN ?= state/media-sort/legacy-migration-plan.json
MEDIA_SORT_LEGACY_ROOT ?= state/media-sort/legacy-movie-ops
MEDIA_SORT_STATE_DIR ?= state/media-sort/sorter
MEDIA_INTEGRITY_ROOT ?= state/media-sort/full_decode
MEDIA_OPS_URL ?= http://127.0.0.1:18080
MEDIA_OPS_GOCACHE ?= $(CURDIR)/_tmp/media-ops-build-cache
MEDIA_MOUNT_VERIFY_ARGS ?=
MEDIA_REVIEWED_CLEANUP_DIR ?=
MEDIA_REVIEWED_CLEANUP_PLAN ?= $(MEDIA_SORT_STATE_DIR)/reviewed-directory-cleanup.json

.PHONY: media-sort-directory-cleanup-test

.PHONY: media-sort-migration-plan media-sort-migration-copy media-sort-migration-verify-copy media-sort-migration-retire media-sort-migration-apply media-sort-migration-verify media-sort-migration-test media-sort-integrity-cache-plan media-sort-integrity-cache-copy media-sort-integrity-cache-verify media-sort-integrity-cache-retire media-sort-integrity-cache-test media-sort-integrity-gate-test media-sort-integrity-inspect media-sort-integrity-history media-sort-integrity-hash-check media-sort-integrity-diagnostic media-sort-integrity-verify media-sort-subtitle-inspect media-sort-subtitle-test media-sort-sorter-test media-sort-index-benchmark media-sort-sorter-plan media-sort-sorter-apply media-sort-sorter-apply-selected media-sort-sorter-verify-selected media-sort-sorter-inspect-hash media-sort-sorter-inspect-results media-sort-sorter-inspect-errors media-sort-sorter-inspect-path media-sort-sorter-inspect-title media-sort-sorter-canonicalize media-sort-anime-alias-test media-sort-anime-alias-plan media-sort-anime-alias-verify media-sort-anime-marker-test media-sort-anime-marker-plan media-sort-anime-marker-verify media-sort-anime-marker-apply plan-sort-finished-qbt-current plan-sort-finished-qbt-current-stream apply-sort-finished-qbt-current-selected verify-sort-finished-qbt-current-selected media-ops-test media-ops-tidy media-ops-progress-test media-ops-polling-test media-ops-sort-start media-ops-sort-status media-ops-sort-sync media-ops-record-external-move media-mount-test media-mount-python-test media-mount-verify media-mount-verify-local
.PHONY: media-sort-qbt-search media-sort-qbt-search-queue media-sort-qbt-search-queue-selected media-sort-qbt-set-location media-sort-qbt-set-category-path media-sort-qbt-detach-completed-keep-files media-sort-qbt-remove-empty-metadata media-sort-qbt-remove-empty-source-dir media-sort-qbt-remove-verified-duplicate media-sort-qbt-remove-identified-duplicate media-sort-qbt-search-release-metadata-limit media-sort-qbt-search-test media-sort-qbt-inspect-collection
.PHONY: media-ops-record-external-delete
.PHONY: media-sort-sorter-sync-index-receipts
.PHONY: media-sort-sorter-supersede-index-receipt
.PHONY: media-sort-hgame-priority-plan media-sort-hgame-priority-apply media-sort-hgame-priority-verify media-sort-hgame-priority-test
.PHONY: media-sort-movie-raw-plan media-sort-movie-raw-apply media-sort-movie-raw-verify media-sort-movie-raw-stage-subtitle media-sort-movie-raw-test
.PHONY: media-sort-movie-ops-relocation-plan media-sort-movie-ops-relocation-copy media-sort-movie-ops-relocation-verify-copy media-sort-movie-ops-relocation-retire media-sort-movie-ops-relocation-verify media-sort-movie-ops-relocation-test media-sort-movie-ops-service-test media-sort-movie-ops-service-install
.PHONY: plan-sort-finished-qbt-current-stream

media-sort-migration-plan:
	python3 scripts/media_sort_migrate.py plan --repo . --legacy-root "$(MEDIA_SORT_LEGACY_ROOT)" --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-copy:
	python3 scripts/media_sort_migrate.py copy --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-verify-copy:
	python3 scripts/media_sort_migrate.py verify-copy --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-retire:
	python3 scripts/media_sort_migrate.py retire --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-apply:
	python3 scripts/media_sort_migrate.py apply --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-verify:
	python3 scripts/media_sort_migrate.py verify --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-test:
	python3 -B -m unittest scripts/test_media_sort_migrate.py

media-sort-integrity-cache-plan:
	python3 -B scripts/media-sort/migrate_integrity_cache.py plan --repo .

media-sort-integrity-cache-copy:
	python3 -B scripts/media-sort/migrate_integrity_cache.py copy --repo .

media-sort-integrity-cache-verify:
	python3 -B scripts/media-sort/migrate_integrity_cache.py verify --repo .

media-sort-integrity-cache-retire:
	python3 -B scripts/media-sort/migrate_integrity_cache.py retire --repo .

media-sort-integrity-cache-test:
	python3 -B scripts/media-sort/test_migrate_integrity_cache.py

media-sort-integrity-gate-test:
	python3 -B scripts/media-sort/test_media_integrity_gate.py

MEDIA_AUDIT_FILE ?=
.PHONY: media-sort-edition-probe
# MEDIA_VIDEO_TIMING=1 optionally checks the first video packet timeline without decoding.
# MEDIA_AV_PAYLOADS=1 compares encoded audio/video payloads by hash, not timestamps or playback.
media-sort-edition-probe:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/review_indexed_scope.py edition-probe

media-sort-integrity-inspect:
	@test -n "$(MEDIA_AUDIT_FILE)" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/media_integrity_gate.py inspect "$(MEDIA_AUDIT_FILE)"

media-sort-integrity-history:
	@test -n "$(MEDIA_AUDIT_FILE)" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/media_integrity_gate.py history "$(MEDIA_AUDIT_FILE)"

# Cache the current pinned file identity for an existing pass. Never start a decode.
.PHONY: media-sort-integrity-bind-receipt
media-sort-integrity-bind-receipt:
	@test -n "$$MEDIA_AUDIT_FILE" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/media_integrity_gate.py bind-receipt "$$MEDIA_AUDIT_FILE"

media-sort-integrity-hash-check:
	@test -n "$(MEDIA_AUDIT_FILE)" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/media_integrity_gate.py hash-check "$(MEDIA_AUDIT_FILE)"

media-sort-integrity-diagnostic:
	@test -n "$(MEDIA_AUDIT_FILE)" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/media_integrity_gate.py diagnostic "$(MEDIA_AUDIT_FILE)"

media-sort-integrity-verify:
	@test -n "$(MEDIA_AUDIT_FILE)" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/media_integrity_gate.py verify-pinned "$(MEDIA_AUDIT_FILE)"

MEDIA_SUBTITLE_FILE ?=
MEDIA_SUBTITLE_STREAM ?=
media-sort-subtitle-inspect:
	@test -n "$(MEDIA_SUBTITLE_FILE)" || { printf '%s\n' 'Set MEDIA_SUBTITLE_FILE to an absolute media path'; exit 2; }
	@test -n "$(MEDIA_SUBTITLE_STREAM)" || { printf '%s\n' 'Set MEDIA_SUBTITLE_STREAM to a subtitle stream index'; exit 2; }
	python3 -u scripts/media-sort/inspect_embedded_subtitle.py "$(MEDIA_SUBTITLE_FILE)" "$(MEDIA_SUBTITLE_STREAM)"

.PHONY: media-sort-subtitle-frames media-sort-subtitle-frames-test
media-sort-subtitle-frames:
	python3 -B scripts/media-sort/inspect_subtitle_frames.py

media-sort-subtitle-frames-test:
	python3 -B scripts/media-sort/test_inspect_subtitle_frames.py

.PHONY: media-sort-subtitle-timing media-sort-subtitle-recover-plan media-sort-subtitle-recover-apply

media-sort-subtitle-recover-plan media-sort-subtitle-recover-apply:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/subtitle_timing.py $(@:media-sort-subtitle-recover-%=%)
# Compare MEDIA_SUBTITLE_FILE and MEDIA_AUDIT_FILE at shared video timestamps.
# For damaged video with one audio track per file, set MEDIA_SUBTITLE_AUDIO_SYNC=1
# on timing, recover-plan and recover-apply. Never falls back automatically.
media-sort-subtitle-timing:
	python3 -B scripts/media-sort/subtitle_timing.py

media-sort-subtitle-test:
	python3 -B scripts/media-sort/test_inspect_embedded_subtitle.py
	python3 -B scripts/media-sort/test_subtitle_timing.py

media-sort-sorter-test: media-sort-integrity-gate-test
	python3 -B scripts/media-sort/test_sort_finished_qbt_current.py

media-sort-directory-cleanup-test:
	python3 -B scripts/media-sort/test_sort_finished_qbt_current.py directory-cleanup

media-mount-test:
	GOCACHE=$(MEDIA_OPS_GOCACHE) go test ./mediamount

media-mount-python-test:
	python3 -B scripts/media-sort/test_media_mount_guard.py

media-mount-verify:
	python3 -B scripts/media-sort/media_mount_guard.py $(MEDIA_MOUNT_VERIFY_ARGS)

media-mount-verify-local:
	python3 -B scripts/media-sort/media_mount_guard.py --local-only

media-sort-index-benchmark:
	python3 -B scripts/media-sort/benchmark_media_index.py $(MEDIA_INDEX_BENCH_ARGS)

media-sort-anime-alias-test:
	python3 -B scripts/media-sort/test_reconcile_anime_alias_folders.py

MEDIA_SORT_FOLDER_RENAME_SOURCE ?=
MEDIA_SORT_FOLDER_RENAME_DESTINATION ?=
MEDIA_SORT_FOLDER_RENAME_PLAN ?= state/media-sort/folder-renames/plan.json
.PHONY: media-sort-folder-rename-plan media-sort-folder-rename-apply media-sort-folder-rename-verify media-sort-folder-rename-test
media-sort-folder-rename-plan:
	@test -n "$(MEDIA_SORT_FOLDER_RENAME_SOURCE)" || { printf '%s\n' 'Set MEDIA_SORT_FOLDER_RENAME_SOURCE to the exact current directory'; exit 2; }
	@test -n "$(MEDIA_SORT_FOLDER_RENAME_DESTINATION)" || { printf '%s\n' 'Set MEDIA_SORT_FOLDER_RENAME_DESTINATION to the exact sibling directory'; exit 2; }
	python3 -u scripts/media-sort/rename_media_folder.py plan "$(MEDIA_SORT_FOLDER_RENAME_SOURCE)" "$(MEDIA_SORT_FOLDER_RENAME_DESTINATION)" "$(MEDIA_SORT_FOLDER_RENAME_PLAN)"

media-sort-folder-rename-apply:
	python3 -u scripts/media-sort/rename_media_folder.py apply "$(MEDIA_SORT_FOLDER_RENAME_PLAN)"

media-sort-folder-rename-verify:
	python3 -u scripts/media-sort/rename_media_folder.py verify "$(MEDIA_SORT_FOLDER_RENAME_PLAN)"

media-sort-folder-rename-test:
	python3 -B scripts/media-sort/test_rename_media_folder.py

# Retire a duplicate coverage reminder after an indexed alias-only rename.
.PHONY: media-sort-folder-coverage-plan media-sort-folder-coverage-apply
media-sort-folder-coverage-plan media-sort-folder-coverage-apply:
	python3 -B scripts/media-sort/rename_media_folder.py $(@:media-sort-folder-%=%) "$(MEDIA_SORT_FOLDER_RENAME_PLAN)" "$(MEDIA_OPS_DB)"

MEDIA_SORT_ALIAS_RECONCILE_STATE ?= state/media-sort/anime-alias-reconcile
MEDIA_SORT_MARKER_FOLDER ?= /media/kyz/sshflashtor/_as-new/Uchi no Otouto-domo ga Sumimasen, Please Excuse My Younger Brothers S01 2026 [24of_w0]=check
MEDIA_SORT_MARKER_SEASON ?= 1
MEDIA_SORT_MARKER_TOTAL ?= 24
MEDIA_SORT_MARKER_FOCUS_EPISODE ?= 24
MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX ?= 0
MEDIA_SORT_MARKER_DESTINATION_ROOT ?=
MEDIA_SORT_MARKER_DESTINATION_BASE ?=
MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH ?=
MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS ?=
MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH ?=
MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS ?=
.PHONY: media-sort-split-season-plan media-sort-split-season-test
# Complete disjoint seasons only; reuse anime-alias-verify/apply with the same private state.
media-sort-split-season-plan:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" python3 -B scripts/media-sort/split_season.py

media-sort-split-season-test:
	python3 -B scripts/media-sort/test_split_season.py

media-sort-anime-alias-plan:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" python3 -u scripts/media-sort/reconcile_anime_alias_folders.py plan

media-sort-anime-alias-verify:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH="$(MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_PATH)" MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS="$(MEDIA_SORT_ALIAS_HARDSUB_SAMPLE_SECONDS)" python3 -u scripts/media-sort/reconcile_anime_alias_folders.py verify

media-sort-anime-alias-apply:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" python3 -u scripts/media-sort/reconcile_anime_alias_folders.py apply

media-sort-anime-marker-test:
	python3 -B scripts/media-sort/test_reconcile_anime_alias_folders.py

media-sort-anime-marker-plan:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX="$(MEDIA_SORT_MARKER_CLEAR_STATUS_SUFFIX)" MEDIA_SORT_MARKER_DESTINATION_ROOT="$(MEDIA_SORT_MARKER_DESTINATION_ROOT)" MEDIA_SORT_MARKER_DESTINATION_BASE="$(MEDIA_SORT_MARKER_DESTINATION_BASE)" python3 -u scripts/media-sort/reconcile_anime_alias_folders.py marker-plan "$(MEDIA_SORT_MARKER_FOLDER)" "$(MEDIA_SORT_MARKER_SEASON)" "$(MEDIA_SORT_MARKER_TOTAL)" "$(MEDIA_SORT_MARKER_FOCUS_EPISODE)"

media-sort-anime-marker-verify:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH="$(MEDIA_SORT_MARKER_HARDSUB_SAMPLE_PATH)" MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS="$(MEDIA_SORT_MARKER_HARDSUB_SAMPLE_SECONDS)" python3 -u scripts/media-sort/reconcile_anime_alias_folders.py marker-verify

media-sort-anime-marker-apply:
	MEDIA_SORT_ALIAS_RECONCILE_STATE="$(MEDIA_SORT_ALIAS_RECONCILE_STATE)" python3 -u scripts/media-sort/reconcile_anime_alias_folders.py marker-apply

# With one QBT_PLAN_HASHES value, QBT_PRESERVE_EDITION names the exact sibling
# to retain instead of deleting. Use a fresh isolated plan and review before apply.
media-sort-sorter-plan:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py plan

media-sort-sorter-apply:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py apply

.PHONY: media-sort-sorter-verify
media-sort-sorter-verify:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py verify

.PHONY: media-sort-batch-evidence media-sort-batch-evidence-test
# Read-only media comparison; retains reviewed proof and torrent recovery data in sorter SQLite.
# For same-name remux collisions only, plan in selected-* with QBT_REMUX_HASH=QBT_PLAN_HASHES
# (same single hash value). Pass the resulting evidence stamp as QBT_BATCH_REVIEW on selected apply.
media-sort-batch-evidence:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/batch_evidence.py "$$QBT_SORT_HASH"

media-sort-batch-evidence-test:
	python3 -B scripts/media-sort/test_batch_evidence.py

media-sort-sorter-apply-selected:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py apply-selected

media-sort-sorter-sync-index-receipts:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -u scripts/media-sort/sort_finished_qbt_current.py sync-index-receipts

MEDIA_INDEX_RECEIPT_ID ?=
MEDIA_INDEX_RECEIPT_RESOLUTION ?=
media-sort-sorter-supersede-index-receipt:
	@test -n "$(MEDIA_INDEX_RECEIPT_ID)" || { printf '%s\n' 'Set MEDIA_INDEX_RECEIPT_ID to one exact pending receipt ID'; exit 2; }
	@test -n "$(MEDIA_INDEX_RECEIPT_RESOLUTION)" || { printf '%s\n' 'Set MEDIA_INDEX_RECEIPT_RESOLUTION to verified reconciliation evidence'; exit 2; }
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -B scripts/media-sort/sort_finished_qbt_current.py supersede-index-receipt "$(MEDIA_INDEX_RECEIPT_ID)" "$(MEDIA_INDEX_RECEIPT_RESOLUTION)"

media-sort-sorter-verify-selected:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py verify-selected

media-sort-sorter-flatten-mixed-selected:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py flatten-mixed-selected

QBT_SORT_HASH ?=
.PHONY: media-sort-sorter-inspect-plan
media-sort-sorter-inspect-plan:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -B scripts/media-sort/sort_finished_qbt_current.py inspect-plan "$$QBT_SORT_HASH"

.PHONY: media-sort-sorter-inspect-plan-summary media-sort-sorter-inspect-index-receipts
media-sort-sorter-inspect-plan-summary:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -B scripts/media-sort/sort_finished_qbt_current.py inspect-plan-summary

media-sort-sorter-inspect-index-receipts:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -B scripts/media-sort/sort_finished_qbt_current.py inspect-index-receipts

media-sort-sorter-inspect-hash:
	@test -n "$(QBT_SORT_HASH)" || { printf '%s\n' 'Set QBT_SORT_HASH to a torrent hash'; exit 2; }
	python3 -u scripts/media-sort/sort_finished_qbt_current.py inspect-hash "$(QBT_SORT_HASH)"

media-sort-sorter-inspect-results:
	@test -n "$(QBT_SORT_HASH)" || { printf '%s\n' 'Set QBT_SORT_HASH to a torrent hash'; exit 2; }
	python3 -u scripts/media-sort/sort_finished_qbt_current.py inspect-results "$(QBT_SORT_HASH)"

media-sort-sorter-inspect-errors:
	python3 -u scripts/media-sort/sort_finished_qbt_current.py inspect-errors

MEDIA_ARCHIVE ?=
media-sort-archive-inspect:
	@test -n "$(MEDIA_ARCHIVE)" || { printf '%s\n' 'Set MEDIA_ARCHIVE to an archive path'; exit 2; }
	python3 -B scripts/media-sort/inspect_archive.py "$(MEDIA_ARCHIVE)"

media-sort-archive-inspect-all:
	@test -n "$(MEDIA_ARCHIVE)" || { printf '%s\n' 'Set MEDIA_ARCHIVE to an archive path'; exit 2; }
	python3 -B scripts/media-sort/inspect_archive.py --all "$(MEDIA_ARCHIVE)"

media-sort-archive-test:
	python3 -B scripts/media-sort/test_inspect_archive.py

# Review a single qB hash, absolute MEDIA_ARCHIVE and MEDIA_ARCHIVE_SIZE before removal.
.PHONY: media-sort-archive-installer-plan media-sort-archive-installer-apply
media-sort-archive-installer-plan media-sort-archive-installer-apply:
	python3 -B scripts/media-sort/inspect_archive.py $(@:media-sort-archive-%=%)

QBT_SORT_PATH ?=
media-sort-sorter-inspect-path:
	@test -n "$(QBT_SORT_PATH)" || { printf '%s\n' 'Set QBT_SORT_PATH to an absolute path'; exit 2; }
	python3 -u scripts/media-sort/sort_finished_qbt_current.py inspect-path "$(QBT_SORT_PATH)"

QBT_SORT_TITLE ?=
media-sort-sorter-inspect-title:
	@test -n "$(QBT_SORT_TITLE)" || { printf '%s\n' 'Set QBT_SORT_TITLE to a torrent title'; exit 2; }
	python3 -u scripts/media-sort/sort_finished_qbt_current.py inspect-title "$(QBT_SORT_TITLE)"

QBT_SEARCH_TITLE ?=
QBT_SEARCH_ID ?=
QBT_SEARCH_INDEX ?=
QBT_SEARCH_DESTINATION ?=
QBT_SEARCH_KEEP_TOKEN ?=
QBT_SEARCH_EXPECTED_FILES ?=
QBT_MOVE_HASHES ?=
QBT_MOVE_SOURCE ?=
QBT_MOVE_DESTINATION ?=
QBT_COLLECTION_NAME ?= HCollection
QBT_COLLECTION_ROOT ?= /media/kyz/sshflashtor/_hnime
QBT_COLLECTION_OLD_ROOT ?= /media/kyz/sshhlashtor/_hnime
QBT_CATEGORY_NAME ?= Hnime
QBT_CATEGORY_EXPECTED_SAVE_PATH ?=
QBT_CATEGORY_DESTINATION ?= $(QBT_COLLECTION_ROOT)
QBT_REMOVE_HASH ?=
QBT_REMOVE_SOURCE ?=
QBT_REMOVE_SOURCE_SIZE ?=
QBT_REMOVE_KEEPER ?=
QBT_REMOVE_KEEPER_SIZE ?=
QBT_REMOVE_ENGLISH_CONFIRMATION ?=
QBT_REMOVE_CANONICAL_TITLE ?=
media-sort-qbt-search:
	@test -n "$(QBT_SEARCH_TITLE)" || { printf '%s\n' 'Set QBT_SEARCH_TITLE to a search title'; exit 2; }
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -u scripts/media-sort/qbt_search_queue.py search "$(QBT_SEARCH_TITLE)"

media-sort-qbt-search-queue:
	@test -n "$(QBT_SEARCH_ID)" || { printf '%s\n' 'Set QBT_SEARCH_ID to the search plan ID'; exit 2; }
	@test -n "$(QBT_SEARCH_INDEX)" || { printf '%s\n' 'Set QBT_SEARCH_INDEX to a listed result index'; exit 2; }
	@test -n "$(QBT_SEARCH_DESTINATION)" || { printf '%s\n' 'Set QBT_SEARCH_DESTINATION to an approved library staging path'; exit 2; }
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -u scripts/media-sort/qbt_search_queue.py queue "$(QBT_SEARCH_ID)" "$(QBT_SEARCH_INDEX)" "$(QBT_SEARCH_DESTINATION)"

.PHONY: media-sort-qbt-selection-preview media-sort-qbt-selection-stop
media-sort-qbt-selection-preview media-sort-qbt-selection-stop:
	python3 -B scripts/media-sort/stop_selection_wait.py $(@:media-sort-qbt-selection-%=%)

media-sort-qbt-search-queue-selected:
	@test -n "$(QBT_SEARCH_ID)" || { printf '%s\n' 'Set QBT_SEARCH_ID to the saved qB search ID'; exit 2; }
	@test -n "$(QBT_SEARCH_INDEX)" || { printf '%s\n' 'Set QBT_SEARCH_INDEX to the reviewed result index'; exit 2; }
	@test -n "$(QBT_SEARCH_DESTINATION)" || { printf '%s\n' 'Set QBT_SEARCH_DESTINATION to an approved library path'; exit 2; }
	@test -n "$(QBT_SEARCH_KEEP_TOKEN)" || { printf '%s\n' 'Set QBT_SEARCH_KEEP_TOKEN to a marker in wanted file basenames'; exit 2; }
	@test -n "$(QBT_SEARCH_EXPECTED_FILES)" || { printf '%s\n' 'Set QBT_SEARCH_EXPECTED_FILES to the exact wanted file count'; exit 2; }
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -u scripts/media-sort/qbt_search_queue.py queue-selected "$(QBT_SEARCH_ID)" "$(QBT_SEARCH_INDEX)" "$(QBT_SEARCH_DESTINATION)" "$(QBT_SEARCH_KEEP_TOKEN)" "$(QBT_SEARCH_EXPECTED_FILES)"

media-sort-qbt-set-location:
	@test -n "$(QBT_MOVE_HASHES)" || { printf '%s\n' 'Set QBT_MOVE_HASHES to exact comma-separated torrent hashes'; exit 2; }
	@test -n "$(QBT_MOVE_SOURCE)" || { printf '%s\n' 'Set QBT_MOVE_SOURCE to the reviewed current qB save path'; exit 2; }
	@test -n "$(QBT_MOVE_DESTINATION)" || { printf '%s\n' 'Set QBT_MOVE_DESTINATION to an approved library path'; exit 2; }
	python3 -u scripts/media-sort/qbt_search_queue.py move-selected "$(QBT_MOVE_HASHES)" "$(QBT_MOVE_SOURCE)" "$(QBT_MOVE_DESTINATION)"

media-sort-qbt-inspect-collection:
	python3 -u scripts/media-sort/qbt_search_queue.py inspect-collection "$(QBT_COLLECTION_NAME)" "$(QBT_COLLECTION_ROOT)" "$(QBT_COLLECTION_OLD_ROOT)"

media-sort-qbt-set-category-path:
	@test -n "$(QBT_CATEGORY_NAME)" || { printf '%s\n' 'Set QBT_CATEGORY_NAME to an existing qBittorrent category'; exit 2; }
	@test -n "$(QBT_CATEGORY_DESTINATION)" || { printf '%s\n' 'Set QBT_CATEGORY_DESTINATION to a verified mounted path'; exit 2; }
	python3 -u scripts/media-sort/qbt_search_queue.py set-category-path "$(QBT_CATEGORY_NAME)" "$(QBT_CATEGORY_EXPECTED_SAVE_PATH)" "$(QBT_CATEGORY_DESTINATION)"

# Reviewed movie folder duplicates in Western staging.
.PHONY: media-sort-movie-folder-plan media-sort-movie-folder-test
media-sort-movie-folder-plan:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/duplicate_movie_folder.py

media-sort-movie-folder-test:
	python3 -B scripts/media-sort/test_duplicate_movie_folder.py

QBT_DETACH_HASH ?=
QBT_DETACH_PATH ?=
QBT_DETACH_SIZE ?=
# Detach only a reviewed failed encode with a verified sibling replacement.
.PHONY: media-sort-replaced-plan media-sort-replaced-apply media-sort-replaced-test
.PHONY: media-sort-replaced-retire-plan media-sort-replaced-retire-apply
media-sort-replaced-plan media-sort-replaced-apply media-sort-replaced-retire-plan media-sort-replaced-retire-apply:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/detach_replaced.py $(@:media-sort-replaced-%=%)

media-sort-replaced-test:
	python3 -B scripts/media-sort/test_detach_replaced.py

media-sort-qbt-detach-completed-keep-files:
	@test -n "$(QBT_DETACH_HASH)" || { printf '%s\n' 'Set QBT_DETACH_HASH to one exact torrent hash'; exit 2; }
	@test -n "$(QBT_DETACH_PATH)" || { printf '%s\n' 'Set QBT_DETACH_PATH to the exact retained file'; exit 2; }
	@test -n "$(QBT_DETACH_SIZE)" || { printf '%s\n' 'Set QBT_DETACH_SIZE to the reviewed file size'; exit 2; }
	python3 -u scripts/media-sort/qbt_search_queue.py detach-completed-keep-files "$(QBT_DETACH_HASH)" "$(QBT_DETACH_PATH)" "$(QBT_DETACH_SIZE)"

QBT_REMOVE_METADATA_HASH ?=
QBT_REMOVE_METADATA_NAME ?=
QBT_REMOVE_METADATA_SAVE_PATH ?=
media-sort-qbt-remove-empty-metadata:
	@test -n "$(QBT_REMOVE_METADATA_HASH)" || { printf '%s\n' 'Set QBT_REMOVE_METADATA_HASH to one exact torrent hash'; exit 2; }
	@test -n "$(QBT_REMOVE_METADATA_NAME)" || { printf '%s\n' 'Set QBT_REMOVE_METADATA_NAME to the exact qB display name'; exit 2; }
	@test -n "$(QBT_REMOVE_METADATA_SAVE_PATH)" || { printf '%s\n' 'Set QBT_REMOVE_METADATA_SAVE_PATH to the exact absolute save path'; exit 2; }
	python3 -u scripts/media-sort/qbt_search_queue.py remove-empty-metadata "$(QBT_REMOVE_METADATA_HASH)" "$(QBT_REMOVE_METADATA_NAME)" "$(QBT_REMOVE_METADATA_SAVE_PATH)"

QBT_EMPTY_SOURCE_DIR ?=
media-sort-qbt-remove-empty-source-dir:
	@test -n "$(QBT_EMPTY_SOURCE_DIR)" || { printf '%s\n' 'Set QBT_EMPTY_SOURCE_DIR to one exact empty source directory'; exit 2; }
	python3 -u scripts/media-sort/sort_finished_qbt_current.py remove-empty-dir "$(QBT_EMPTY_SOURCE_DIR)"

.PHONY: media-sort-reviewed-directory-extras-plan media-sort-reviewed-directory-extras-apply media-sort-reviewed-directory-extras-verify
media-sort-reviewed-directory-extras-plan:
	@test -n "$(MEDIA_REVIEWED_CLEANUP_DIR)" || { printf '%s\n' 'Set MEDIA_REVIEWED_CLEANUP_DIR to one exact source directory'; exit 2; }
	python3 -u scripts/media-sort/sort_finished_qbt_current.py plan-directory-extras "$(MEDIA_REVIEWED_CLEANUP_DIR)" "$(MEDIA_REVIEWED_CLEANUP_PLAN)"

media-sort-reviewed-directory-extras-apply:
	python3 -u scripts/media-sort/sort_finished_qbt_current.py apply-directory-extras "$(MEDIA_REVIEWED_CLEANUP_PLAN)"

media-sort-reviewed-directory-extras-verify:
	python3 -u scripts/media-sort/sort_finished_qbt_current.py verify-directory-extras "$(MEDIA_REVIEWED_CLEANUP_PLAN)"

media-sort-qbt-remove-verified-duplicate:
	@test -n "$(QBT_REMOVE_HASH)" || { printf '%s\n' 'Set QBT_REMOVE_HASH to one exact torrent hash'; exit 2; }
	@test -n "$(QBT_REMOVE_SOURCE)" || { printf '%s\n' 'Set QBT_REMOVE_SOURCE to the exact duplicate file path'; exit 2; }
	@test -n "$(QBT_REMOVE_SOURCE_SIZE)" || { printf '%s\n' 'Set QBT_REMOVE_SOURCE_SIZE to the reviewed duplicate size'; exit 2; }
	@test -n "$(QBT_REMOVE_KEEPER)" || { printf '%s\n' 'Set QBT_REMOVE_KEEPER to the exact retained file path'; exit 2; }
	@test -n "$(QBT_REMOVE_KEEPER_SIZE)" || { printf '%s\n' 'Set QBT_REMOVE_KEEPER_SIZE to the reviewed keeper size'; exit 2; }
	@test "$(QBT_REMOVE_ENGLISH_CONFIRMATION)" = confirmed || { printf '%s\n' 'Set QBT_REMOVE_ENGLISH_CONFIRMATION=confirmed after verifying the keeper has English subtitles'; exit 2; }
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -u scripts/media-sort/qbt_search_queue.py remove-verified-duplicate "$(QBT_REMOVE_HASH)" "$(QBT_REMOVE_SOURCE)" "$(QBT_REMOVE_SOURCE_SIZE)" "$(QBT_REMOVE_KEEPER)" "$(QBT_REMOVE_KEEPER_SIZE)" "$(QBT_REMOVE_ENGLISH_CONFIRMATION)"

media-sort-qbt-remove-identified-duplicate:
	@test -n "$(QBT_REMOVE_HASH)" || { printf '%s\n' 'Set QBT_REMOVE_HASH to one exact torrent hash'; exit 2; }
	@test -n "$(QBT_REMOVE_SOURCE)" || { printf '%s\n' 'Set QBT_REMOVE_SOURCE to the exact duplicate file path'; exit 2; }
	@test -n "$(QBT_REMOVE_SOURCE_SIZE)" || { printf '%s\n' 'Set QBT_REMOVE_SOURCE_SIZE to the reviewed duplicate size'; exit 2; }
	@test -n "$(QBT_REMOVE_KEEPER)" || { printf '%s\n' 'Set QBT_REMOVE_KEEPER to the exact retained file path'; exit 2; }
	@test -n "$(QBT_REMOVE_KEEPER_SIZE)" || { printf '%s\n' 'Set QBT_REMOVE_KEEPER_SIZE to the reviewed keeper size'; exit 2; }
	@test -n "$(QBT_REMOVE_CANONICAL_TITLE)" || { printf '%s\n' 'Set QBT_REMOVE_CANONICAL_TITLE to the exact shared title and year'; exit 2; }
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -u scripts/media-sort/qbt_search_queue.py remove-identified-duplicate "$(QBT_REMOVE_HASH)" "$(QBT_REMOVE_SOURCE)" "$(QBT_REMOVE_SOURCE_SIZE)" "$(QBT_REMOVE_KEEPER)" "$(QBT_REMOVE_KEEPER_SIZE)" "$(QBT_REMOVE_CANONICAL_TITLE)"

QBT_SEARCH_HASH ?=
media-sort-qbt-search-release-metadata-limit:
	@test -n "$(QBT_SEARCH_HASH)" || { printf '%s\n' 'Set QBT_SEARCH_HASH to one exact torrent hash'; exit 2; }
	python3 -u scripts/media-sort/qbt_search_queue.py release-metadata-limit "$(QBT_SEARCH_HASH)"

media-sort-qbt-search-test:
	python3 -B scripts/media-sort/test_qbt_search_queue.py

.PHONY: media-sort-hnime-plan media-sort-hnime-apply-item media-sort-hnime-collection-test media-sort-hnime-worker-test
media-sort-hnime-plan:
	python3 -u scripts/media-sort/hnime_collection_queue.py live-plan

media-sort-hnime-apply-item:
	python3 -u scripts/media-sort/hnime_queue_worker.py

media-sort-hnime-collection-test:
	python3 -B scripts/media-sort/test_hnime_collection_queue.py

media-sort-hnime-worker-test:
	python3 -B scripts/media-sort/test_hnime_queue_worker.py

MEDIA_HGAME_PRIORITY_PLAN ?= state/media-sort/hgame-priority-plan.json
media-sort-hgame-priority-plan:
	python3 -u scripts/media-sort/manage_hgame_priority.py plan --plan "$(MEDIA_HGAME_PRIORITY_PLAN)"

media-sort-hgame-priority-apply:
	python3 -u scripts/media-sort/manage_hgame_priority.py apply --plan "$(MEDIA_HGAME_PRIORITY_PLAN)"

media-sort-hgame-priority-verify:
	python3 -u scripts/media-sort/manage_hgame_priority.py verify --plan "$(MEDIA_HGAME_PRIORITY_PLAN)"

media-sort-hgame-priority-test:
	python3 -B scripts/media-sort/test_qbt_hgame_priority.py

MEDIA_MOVIE_RAW_RENAME_STATE ?= state/media-sort/movie-raw-rename.json
MEDIA_MOVIE_RAW_RENAME_SOURCE ?=
MEDIA_MOVIE_RAW_RENAME_SUBTITLE ?=
# Detached one-film folders: preview, copy, then separately retire the reviewed source.
.PHONY: media-movie-plan media-movie-copy media-movie-retire media-movie-test
media-movie-plan media-movie-copy media-movie-retire:
	python3 -B scripts/media-sort/movie_transfer.py $(@:media-movie-%=%)

media-movie-test:
	python3 -B scripts/media-sort/test_movie_transfer.py

# Detached Eastern episode in Western staging; leave sibling files and claims intact.
.PHONY: media-episode-transfer-plan media-episode-transfer-copy media-episode-transfer-retire
media-episode-transfer-plan media-episode-transfer-copy media-episode-transfer-retire:
	python3 -B scripts/media-sort/movie_transfer.py episode $(@:media-episode-transfer-%=%)

media-sort-movie-raw-plan:
	@test -n "$(MEDIA_MOVIE_RAW_RENAME_SOURCE)" || { printf '%s\n' 'Set MEDIA_MOVIE_RAW_RENAME_SOURCE to the exact movie folder'; exit 2; }
	@test -n "$(MEDIA_MOVIE_RAW_RENAME_SUBTITLE)" || { printf '%s\n' 'Set MEDIA_MOVIE_RAW_RENAME_SUBTITLE to the verified English SRT'; exit 2; }
	python3 -u scripts/media-sort/rename_verified_movie_folder.py plan "$(MEDIA_MOVIE_RAW_RENAME_SOURCE)" "$(MEDIA_MOVIE_RAW_RENAME_SUBTITLE)" --plan "$(MEDIA_MOVIE_RAW_RENAME_STATE)"

media-sort-movie-raw-apply:
	python3 -u scripts/media-sort/rename_verified_movie_folder.py apply --plan "$(MEDIA_MOVIE_RAW_RENAME_STATE)"

media-sort-movie-raw-verify:
	python3 -u scripts/media-sort/rename_verified_movie_folder.py verify --plan "$(MEDIA_MOVIE_RAW_RENAME_STATE)"

MEDIA_MOVIE_SUBTITLE_SOURCE ?=
MEDIA_MOVIE_SUBTITLE_DEST_DIR ?=
MEDIA_MOVIE_SUBTITLE_DEST_NAME ?=
media-sort-movie-raw-stage-subtitle:
	@test -n "$(MEDIA_MOVIE_SUBTITLE_SOURCE)" || { printf '%s\n' 'Set MEDIA_MOVIE_SUBTITLE_SOURCE to the verified English SRT'; exit 2; }
	@test -n "$(MEDIA_MOVIE_SUBTITLE_DEST_DIR)" || { printf '%s\n' 'Set MEDIA_MOVIE_SUBTITLE_DEST_DIR to the exact =raw movie folder'; exit 2; }
	@test -n "$(MEDIA_MOVIE_SUBTITLE_DEST_NAME)" || { printf '%s\n' 'Set MEDIA_MOVIE_SUBTITLE_DEST_NAME to the exact sidecar basename'; exit 2; }
	python3 -u scripts/media-sort/stage_movie_subtitle.py "$(MEDIA_MOVIE_SUBTITLE_SOURCE)" "$(MEDIA_MOVIE_SUBTITLE_DEST_DIR)" "$(MEDIA_MOVIE_SUBTITLE_DEST_NAME)"

media-sort-movie-raw-test:
	python3 -B scripts/media-sort/test_rename_verified_movie_folder.py
	python3 -B scripts/media-sort/test_stage_movie_subtitle.py

media-sort-movie-ops-relocation-plan:
	python3 -u scripts/media-sort/relocate_legacy_movie_ops.py plan

media-sort-movie-ops-relocation-copy:
	python3 -u scripts/media-sort/relocate_legacy_movie_ops.py copy

media-sort-movie-ops-relocation-verify-copy:
	python3 -u scripts/media-sort/relocate_legacy_movie_ops.py verify-copy

media-sort-movie-ops-relocation-retire:
	python3 -u scripts/media-sort/relocate_legacy_movie_ops.py retire

media-sort-movie-ops-relocation-verify:
	python3 -u scripts/media-sort/relocate_legacy_movie_ops.py verify

media-sort-movie-ops-relocation-test:
	python3 -B scripts/media-sort/test_relocate_legacy_movie_ops.py

media-sort-movie-ops-service-test:
	systemd-analyze verify deploy/movie-ops-wd12-hourly.service

media-sort-movie-ops-service-install:
	install -D -m 0644 deploy/movie-ops-wd12-hourly.service "$(HOME)/.config/systemd/user/movie-ops-wd12-hourly.service"
	systemctl --user daemon-reload

.PHONY: media-sort-movie-ops-notifier-plan media-sort-movie-ops-notifier-retire media-sort-movie-ops-notifier-verify media-sort-movie-ops-notifier-test
media-sort-movie-ops-notifier-plan:
	python3 -B scripts/media-sort/retire_wd12_hourly_notifier.py plan

media-sort-movie-ops-notifier-retire:
	python3 -B scripts/media-sort/retire_wd12_hourly_notifier.py retire

media-sort-movie-ops-notifier-verify:
	python3 -B scripts/media-sort/retire_wd12_hourly_notifier.py verify

media-sort-movie-ops-notifier-test:
	python3 -B scripts/media-sort/test_retire_wd12_hourly_notifier.py

media-sort-sorter-canonicalize:
	MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" PLAN_MODE="$(PLAN_MODE)" python3 -u scripts/media-sort/canonicalize_sort_finished_qbt_plan.py

plan-sort-finished-qbt-current: media-sort-sorter-plan
	$(MAKE) -s media-sort-sorter-canonicalize PLAN_MODE=apply

plan-sort-finished-qbt-current-stream:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -u scripts/media-sort/sort_finished_qbt_current.py plan-stream

apply-sort-finished-qbt-current-selected:
	$(MAKE) -s media-sort-sorter-apply-selected

verify-sort-finished-qbt-current-selected:
	$(MAKE) -s media-sort-sorter-verify-selected

media-ops-test: media-ops-polling-test media-ops-followup-test
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go test ./conf ./domain ./mediaops ./model ./presentation
	python3 -B -m unittest scripts/test_media_sort_progress.py

media-ops-progress-test:
	python3 -B -m unittest scripts/test_media_sort_progress.py

media-ops-polling-test:
	node --test scripts/test_media_ops_polling.mjs svelte/_components/MediaOpsTabPane.test.js

media-ops-sort-start:
	curl --fail --silent --show-error --request POST "$(MEDIA_OPS_URL)/api/media-ops/start"

.PHONY: media-ops-hnime-sort-start
media-ops-hnime-sort-start:
	curl --fail --silent --show-error --request POST "$(MEDIA_OPS_URL)/api/media-ops/hnime/start"

.PHONY: media-ops-worker-version media-ops-worker-version-test
media-ops-worker-version:
	python3 -B scripts/media-sort/worker_version.py

media-ops-worker-version-test:
	python3 -B scripts/media-sort/test_worker_version.py

media-ops-sort-status:
	curl --fail --silent --show-error "$(MEDIA_OPS_URL)/api/media-ops/progress$(if $(strip $(MEDIA_OPS_RUN_ID)),?runId=$(MEDIA_OPS_RUN_ID))"

MEDIA_OPS_DB ?= state/media-sort/progress.sqlite
# Detached season pairs: preview both exact trees before byte-verified cleanup.
.PHONY: media-season-pair-plan media-season-pair-apply media-season-pair-test
media-season-pair-plan:
	python3 -B scripts/media-sort/season_pair.py plan

media-season-pair-apply:
	python3 -B scripts/media-sort/season_pair.py apply

media-season-pair-test:
	python3 -B scripts/media-sort/test_season_pair.py

# Western series: inspect misplaced trees before any migration.
.PHONY: media-western-merge-plan media-western-merge-test
media-western-merge-plan:
	python3 -B scripts/media-sort/western_merge_plan.py

.PHONY: media-western-import
media-western-import:
	go run ./cmd/western-import

# Bootstrap a new Eastern staging index without replacing existing inventory.
.PHONY: media-staging-import-test media-staging-import-plan media-staging-import-apply
media-staging-import-test:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go test ./domain -run '^TestStagingImport'

media-staging-import-plan media-staging-import-apply:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/staging-import $(@:media-staging-import-%=%)

media-western-merge-test:
	python3 -B scripts/media-sort/test_western_merge_plan.py

# Detached Western seasons: inspect each stage before committing its exact selection.
.PHONY: media-western-transfer-plan media-western-transfer-copy media-western-transfer-retire
media-western-transfer-plan media-western-transfer-copy media-western-transfer-retire:
	python3 -B scripts/media-sort/western_transfer.py $(@:media-western-transfer-%=%)

.PHONY: media-ops-inventory-review media-ops-inventory-review-test
# Optional MEDIA_REVIEW_INTEGRITY_RUN and MEDIA_REVIEW_TITLES='Alias|Other title'
# return all matching path states (including verified) for that integrity run only.
# For one unresolved state instead of titles, use MEDIA_REVIEW_STATE=failed with the run ID.
# MEDIA_REVIEW_PRIORITIES=1 with only the run ID shows saved priorities including terminal states.
# MEDIA_REVIEW_MOVES=1 with only the run ID lists candidate external moves for pending files.
# Preview each chain with media-ops-integrity-repair-plan before considering any updates.
# Optional MEDIA_REVIEW_RECEIPTS=state/media-sort/full_decode/receipts.sqlite adds historical
# full passes for failed or pending items and stage/exit hints for failures.
# No media access: pass-needs-identity requires a pinned check; moved-pass-needs-hash
# is only a long filename + size match and requires exact content verification.
# MEDIA_REVIEW_LEGACY_SIZES=1 also scans receipts once for missing identities.
# size-only-needs-hash is a candidate, never proof of playback or title identity.
media-ops-inventory-review:
	python3 -B scripts/media-sort/report_unresolved_mediaops.py "$(MEDIA_OPS_DB)"

media-ops-inventory-review-test:
	python3 -B scripts/media-sort/test_report_unresolved_mediaops.py

.PHONY: media-ops-followup media-ops-followup-test
.PHONY: media-episode-inventory media-episode-inventory-test
media-episode-inventory:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" python3 -B scripts/media-sort/episode_inventory.py

media-episode-inventory-test:
	python3 -B scripts/media-sort/test_episode_inventory.py

media-ops-followup:
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -B scripts/media-sort/episode_recovery.py followup

# Only after visual confirmation of English dialogue at MEDIA_SAMPLE_PERCENT:
# pass the inspected MEDIA_AUDIT_FILE and its verified MEDIA_REVIEW_SHA256.
.PHONY: media-ops-record-english-hardsub
media-ops-record-english-hardsub:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/review_indexed_scope.py record-english-hardsub

# Refresh a stale gap or subtitle reason; apply with the preview's MEDIA_REVIEW_TOKEN.
# For reviewed mixed orders, MEDIA_REVIEW_STORIES maps each basename to [bytes, production number, receipt SHA256].
# For full dialogue marked forced or unlabelled, MEDIA_REVIEW_TRACKS maps each flagged basename to
# [English stream index, reviewed SRT SHA256] from media-sort-subtitle-inspect. Repeat for apply.
.PHONY: media-ops-gap-plan media-ops-gap-apply media-ops-subtitle-plan media-ops-subtitle-apply
media-ops-gap-plan media-ops-gap-apply media-ops-subtitle-plan media-ops-subtitle-apply:
	MEDIA_OPS_DB="$(MEDIA_OPS_DB)" MEDIA_OPS_URL="$(MEDIA_OPS_URL)" python3 -B scripts/media-sort/review_indexed_scope.py $(@:media-ops-%=%)

media-ops-followup-test:
	python3 -B scripts/media-sort/test_review_indexed_scope.py
	python3 -B scripts/media-sort/test_episode_recovery.py

# Reuse a saved qB search for one indexed season. Apply requires a reviewed selection.
# For a flat batch also specify MEDIA_BATCH_INDEX and MEDIA_BATCH_EPISODES=14,15.
# For one failed Western leaf in a complete season set MEDIA_FAILED_LEAF to its basename.
# Review the replacement edition/language before apply. This never removes the old file.
# Inspect every priority in the metadata-only plan before applying its selection.
# Only for an approved raw fallback, pass MEDIA_RAW_BATCH_HASH=<reviewed infohash>
# to both plan and apply. qB-complete files can detach without decode when episode IDs are disjoint;
# playback and English-subtitle verification are separate follow-ups.
# For approved mixed orders, pass MEDIA_STORY_ORDER as JSON with local filenames
# mapped to [bytes, production number] and wanted pack numbers to [production number, title].
# For an interrupted stopped batch, replan with MEDIA_BATCH_RESUME_HASH before starting.
# Selective batch completion: MEDIA_REVIEW_SCOPE and QBT_DETACH_HASH; apply the reviewed
# MEDIA_RECOVERY_SELECTION only after checking exact members and local episode disjointness.
# manifest: QBT_SEARCH_ID and MEDIA_BATCH_INDEX only; inspect names without adding a torrent.
# After alias and ownership review: specials-plan with MEDIA_SPECIAL_TITLE and
# MEDIA_SPECIAL_COUNT selects only S00SP01..N. Review before specials-apply.
# coverage: MEDIA_REVIEW_SCOPE and optional MEDIA_RECOVERY_PEER, without a search or add.
# resume-plan: Western MEDIA_REVIEW_SCOPE and QBT_SORT_HASH; resume-apply also needs MEDIA_RECOVERY_SELECTION.
MEDIA_EPISODE_RECOVERY_TARGETS := $(addprefix media-episode-recovery-,coverage manifest plan apply detach-plan detach-apply specials-plan specials-apply resume-plan resume-apply)
.PHONY: $(MEDIA_EPISODE_RECOVERY_TARGETS)
$(MEDIA_EPISODE_RECOVERY_TARGETS):
	MEDIA_OPS_URL="$(MEDIA_OPS_URL)" MEDIA_SORT_STATE_DIR="$(MEDIA_SORT_STATE_DIR)" python3 -B scripts/media-sort/episode_recovery.py $(@:media-episode-recovery-%=%)

media-ops-sort-sync:
	curl --fail --silent --show-error --request POST "$(MEDIA_OPS_URL)/api/media-ops/sync"

.PHONY: media-ops-manage-status media-ops-rename-preview media-ops-rename-queue media-ops-move-preview media-ops-move-queue media-ops-delete-queue
MEDIA_OPS_SOURCE ?=
MEDIA_OPS_NEW_PATH ?=
MEDIA_OPS_DESTINATION ?=
media-ops-manage-status:
	curl --fail --silent --show-error "$(MEDIA_OPS_URL)/api/manage/status"

media-ops-rename-preview:
	@test -n "$(MEDIA_OPS_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_SOURCE to the exact current path'; exit 2; }
	go run main.go cli manage apply-rename preview "$(MEDIA_OPS_SOURCE)"

media-ops-rename-queue:
	@test -n "$(MEDIA_OPS_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_SOURCE to the exact current path'; exit 2; }
	@test -n "$(MEDIA_OPS_NEW_PATH)" || { printf '%s\n' 'Set MEDIA_OPS_NEW_PATH to the exact reviewed destination path'; exit 2; }
	MEDIA_OPS_MANAGE_ACTION=rename MEDIA_OPS_MANAGE_SOURCE="$(MEDIA_OPS_SOURCE)" MEDIA_OPS_MANAGE_NEW_PATH="$(MEDIA_OPS_NEW_PATH)" MEDIA_OPS_URL="$(MEDIA_OPS_URL)" go run main.go cli manage remote-queue

media-ops-move-preview:
	@test -n "$(MEDIA_OPS_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_SOURCE to the exact current path'; exit 2; }
	@test -n "$(MEDIA_OPS_DESTINATION)" || { printf '%s\n' 'Set MEDIA_OPS_DESTINATION to the reviewed destination directory'; exit 2; }
	go run main.go cli manage sorted-move preview "$(MEDIA_OPS_SOURCE)" "$(MEDIA_OPS_DESTINATION)"

media-ops-move-queue:
	@test -n "$(MEDIA_OPS_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_SOURCE to the exact current path'; exit 2; }
	@test -n "$(MEDIA_OPS_DESTINATION)" || { printf '%s\n' 'Set MEDIA_OPS_DESTINATION to the reviewed destination directory'; exit 2; }
	MEDIA_OPS_MANAGE_ACTION=move MEDIA_OPS_MANAGE_SOURCE="$(MEDIA_OPS_SOURCE)" MEDIA_OPS_MANAGE_DESTINATION="$(MEDIA_OPS_DESTINATION)" MEDIA_OPS_URL="$(MEDIA_OPS_URL)" go run main.go cli manage remote-queue

media-ops-delete-queue:
	@test -n "$(MEDIA_OPS_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_SOURCE to the exact reviewed duplicate path'; exit 2; }
	MEDIA_OPS_MANAGE_ACTION=delete MEDIA_OPS_MANAGE_SOURCE="$(MEDIA_OPS_SOURCE)" MEDIA_OPS_URL="$(MEDIA_OPS_URL)" go run main.go cli manage remote-queue

# Existing full-decode run only: MEDIA_ARRIVAL_RUN and reviewed JSON MEDIA_INTEGRITY_IDS.
.PHONY: media-ops-integrity-priority-plan media-ops-integrity-priority-apply
media-ops-integrity-priority-plan media-ops-integrity-priority-apply:
	go run ./cmd/arrival-check $(patsubst media-ops-integrity-%,%,$@)

.PHONY: media-ops-arrivals-plan media-ops-arrivals-start media-ops-arrivals-resume media-ops-arrivals-worker
# MEDIA_ARRIVALS is a JSON array of exact indexed paths on one verified mount.
# Start with MEDIA_ARRIVAL_TOKEN from plan; resume a queued/interrupted MEDIA_ARRIVAL_RUN only.
media-ops-arrivals-plan:
	go run ./cmd/arrival-check plan

media-ops-arrivals-start:
	go run ./cmd/arrival-check start

media-ops-arrivals-resume:
	go run ./cmd/arrival-check resume

# Recover an arrival with a verified receipt but a failed SQLite progress write.
.PHONY: media-ops-arrivals-reconcile-plan media-ops-arrivals-reconcile-apply media-ops-arrivals-reconcile-test
media-ops-arrivals-reconcile-plan media-ops-arrivals-reconcile-apply:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/reconcile_arrival.py $(patsubst media-ops-arrivals-reconcile-%,%,$@) "$(MEDIA_OPS_DB)"

media-ops-arrivals-reconcile-test:
	python3 -B scripts/media-sort/test_reconcile_arrival.py

# Repair the record of a still-running integrity worker, never launch a worker.
.PHONY: media-ops-live-integrity-plan media-ops-live-integrity-apply
media-ops-live-integrity-plan media-ops-live-integrity-apply:
	MEDIA_INTEGRITY_ROOT="$(MEDIA_INTEGRITY_ROOT)" python3 -B scripts/media-sort/reconcile_live_integrity.py $(patsubst media-ops-live-integrity-%,%,$@) "$(MEDIA_OPS_DB)"

.PHONY: media-ops-arrivals-log
media-ops-arrivals-log:
	journalctl --user -u 'indexer-arrival-check*.service' -n 30 --no-pager

media-ops-arrivals-worker:
	go run ./cmd/arrival-check worker

.PHONY: media-ops-integrity-check
media-ops-integrity-check:
	@test -n "$$MEDIA_AUDIT_FILE" || { printf '%s\n' 'Set MEDIA_AUDIT_FILE to an absolute media path'; exit 2; }
	python3 -u scripts/media-sort/media_integrity_gate.py verify-pinned "$$MEDIA_AUDIT_FILE"

MEDIA_OPS_MOVE_SOURCE ?=
MEDIA_OPS_MOVE_DESTINATION ?=
MEDIA_OPS_MOVE_SCOPE ?=
.PHONY: media-ops-import-video
media-ops-import-video:
	go run ./cmd/direct-video-import

# Import one exact nested western movie title; never scan the year lane.
.PHONY: media-ops-import-western-movie-plan media-ops-import-western-movie-apply
media-ops-import-western-movie-plan media-ops-import-western-movie-apply:
	@test -n "$$MEDIA_INDEX_SCOPE" || { printf '%s\n' 'Set MEDIA_INDEX_SCOPE to the exact movie title folder'; exit 2; }
	@test -n "$$MEDIA_VIDEO_PATH" || { printf '%s\n' 'Set MEDIA_VIDEO_PATH to the exact video path'; exit 2; }
	@test -n "$$MEDIA_VIDEO_SIZE" || { printf '%s\n' 'Set MEDIA_VIDEO_SIZE to the exact video byte count'; exit 2; }
	go run ./cmd/direct-video-import western-movie-$(@:media-ops-import-western-movie-%=%)

# Reconcile a verified sibling title rename without restarting the live indexer.
.PHONY: media-ops-folder-index-plan media-ops-folder-index-apply media-ops-folder-index-test
media-ops-folder-index-plan media-ops-folder-index-apply:
	go run ./cmd/direct-video-import $(@:media-ops-folder-index-%=%)

media-ops-folder-index-test:
	go test ./domain -run '^TestDirectVideo'

# Repair old review scopes using a comma-separated chain of completed MEDIA_MANAGE_IDS.
# For a newer destination review, preview with MEDIA_SUPERSEDE_SUBTITLES=1.
# A single prior sibling file merge may prefix those IDs as sorter:run-directory:hash,
# using its verified plan and results in state/media-sort/<run-directory>.
# For a single episode merged into a verified complete season use MEDIA_SUPERSEDE_COVERAGE=1 instead.
# Repeat the selected flag with MEDIA_REVIEW_TOKEN to supersede only that source reminder.
# Integrity repair uses the same history and exact source/destination, plus
# MEDIA_ARRIVAL_RUN and JSON MEDIA_INTEGRITY_IDS. Apply only with updated workers.
# MEDIA_MANAGE_IDS may include indexed external-path-* receipts for sibling count increases.
.PHONY: media-ops-review-plan media-ops-review-apply media-ops-integrity-repair-plan media-ops-integrity-repair-apply
media-ops-review-plan media-ops-review-apply media-ops-integrity-repair-plan media-ops-integrity-repair-apply:
	go run ./cmd/direct-video-import $(@:media-ops-%=%)

media-ops-record-external-move:
	@test -n "$(MEDIA_OPS_MOVE_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_MOVE_SOURCE to the old indexed path'; exit 2; }
	@test -n "$(MEDIA_OPS_MOVE_DESTINATION)" || { printf '%s\n' 'Set MEDIA_OPS_MOVE_DESTINATION to the current path'; exit 2; }
	@test -n "$(MEDIA_OPS_MOVE_SCOPE)" || { printf '%s\n' 'Set MEDIA_OPS_MOVE_SCOPE to the current destination scope'; exit 2; }
	curl --fail-with-body --silent --show-error --request POST --header 'Content-Type: application/json' --data-binary "$$(jq -cn --arg source "$(MEDIA_OPS_MOVE_SOURCE)" --arg destination "$(MEDIA_OPS_MOVE_DESTINATION)" --arg scope "$(MEDIA_OPS_MOVE_SCOPE)" '{sourcePath:$$source,destinationPath:$$destination,destinationScope:$$scope}')" "$(MEDIA_OPS_URL)/api/media-ops/record-external-move"

MEDIA_OPS_DELETE_SOURCE ?=
media-ops-record-external-delete:
	@test -n "$(MEDIA_OPS_DELETE_SOURCE)" || { printf '%s\n' 'Set MEDIA_OPS_DELETE_SOURCE to the exact absent indexed path'; exit 2; }
	curl --fail --silent --show-error --request POST --header 'Content-Type: application/json' --data-binary "$$(jq -cn --arg source "$(MEDIA_OPS_DELETE_SOURCE)" '{sourcePath:$$source}')" "$(MEDIA_OPS_URL)/api/media-ops/record-external-delete"

media-ops-tidy:
	GOCACHE="$(MEDIA_OPS_GOCACHE)" go mod tidy

.PHONY: media-ops-clean-cache
media-ops-clean-cache:
	GOCACHE="$(MEDIA_OPS_GOCACHE)" go clean -cache
