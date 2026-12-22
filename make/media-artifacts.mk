MEDIA_TEXT_ARCHIVE_STATE ?= state/media-sort/text-artifact-archive.sqlite
MEDIA_TEXT_ARCHIVE_ROOTS ?= state/media-sort data/media-sort tmp
MEDIA_TEXT_ARCHIVE_RETIRE_ID ?=

.PHONY: media-text-archive-test media-text-archive-plan media-text-archive-run media-text-archive-verify media-text-archive-prepare-retire media-text-archive-cancel-retire media-text-archive-retire-preview media-text-archive-retire media-text-archive-status

.PHONY: media-reviewed-scratch-clean-test media-reviewed-scratch-private media-reviewed-scratch-clean

SCRATCH_CLEAN_MODE ?= plan
SCRATCH_CLEAN_PATH ?=
SCRATCH_CLEAN_DIGEST ?=
SCRATCH_CONSUMERS_CHECKED ?=0

media-reviewed-scratch-clean-test:
	python3 -B scripts/media-sort/test_reviewed_scratch_cleanup.py

media-reviewed-scratch-private:
	@test -n "$(SCRATCH_CLEAN_PATH)" || { printf '%s\n' 'Set SCRATCH_CLEAN_PATH to one owned direct child of /tmp'; exit 2; }
	python3 -B scripts/media-sort/reviewed_scratch_cleanup.py secure "$(SCRATCH_CLEAN_PATH)"

media-reviewed-scratch-clean:
	@test -n "$(SCRATCH_CLEAN_PATH)" || { printf '%s\n' 'Set SCRATCH_CLEAN_PATH to one reviewed direct child of /tmp'; exit 2; }
	SCRATCH_CONSUMERS_CHECKED="$(SCRATCH_CONSUMERS_CHECKED)" python3 -B scripts/media-sort/reviewed_scratch_cleanup.py "$(SCRATCH_CLEAN_MODE)" "$(SCRATCH_CLEAN_PATH)" "$(SCRATCH_CLEAN_DIGEST)"

media-text-archive-plan media-text-archive-run media-text-archive-verify media-text-archive-prepare-retire media-text-archive-cancel-retire media-text-archive-retire-preview media-text-archive-retire: media-mount-verify

media-text-archive-test:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go test ./mediaarchive

media-text-archive-plan:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive plan "$(MEDIA_TEXT_ARCHIVE_STATE)" $(MEDIA_TEXT_ARCHIVE_ROOTS)

media-text-archive-run:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive archive "$(MEDIA_TEXT_ARCHIVE_STATE)"

media-text-archive-verify:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive verify "$(MEDIA_TEXT_ARCHIVE_STATE)"

media-text-archive-prepare-retire:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive prepare-retire "$(MEDIA_TEXT_ARCHIVE_STATE)"

media-text-archive-cancel-retire:
	@test -n "$(MEDIA_TEXT_ARCHIVE_RETIRE_ID)" || { printf '%s\n' 'Set MEDIA_TEXT_ARCHIVE_RETIRE_ID to the exact prepare-retire ID to cancel'; exit 2; }
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive cancel-retire "$(MEDIA_TEXT_ARCHIVE_STATE)" "$(MEDIA_TEXT_ARCHIVE_RETIRE_ID)"

media-text-archive-retire-preview:
	@test -n "$(MEDIA_TEXT_ARCHIVE_RETIRE_ID)" || { printf '%s\n' 'Set MEDIA_TEXT_ARCHIVE_RETIRE_ID to the reviewed prepare-retire ID'; exit 2; }
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive retire-preview "$(MEDIA_TEXT_ARCHIVE_STATE)" "$(MEDIA_TEXT_ARCHIVE_RETIRE_ID)"

media-text-archive-retire:
	@test -n "$(MEDIA_TEXT_ARCHIVE_RETIRE_ID)" || { printf '%s\n' 'Set MEDIA_TEXT_ARCHIVE_RETIRE_ID to the reviewed prepare-retire ID'; exit 2; }
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive retire "$(MEDIA_TEXT_ARCHIVE_STATE)" "$(MEDIA_TEXT_ARCHIVE_RETIRE_ID)"

media-text-archive-status:
	GOCACHE=$(CURDIR)/_tmp/media-ops-build-cache go run ./cmd/media-text-archive status "$(MEDIA_TEXT_ARCHIVE_STATE)"
