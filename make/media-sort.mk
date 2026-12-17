MEDIA_SORT_MIGRATION_MANIFEST ?= state/media-sort/legacy-migration-manifest.json
MEDIA_SORT_MIGRATION_PLAN ?= state/media-sort/legacy-migration-plan.json

.PHONY: media-sort-migration-plan media-sort-migration-apply media-sort-migration-verify media-sort-migration-test

media-sort-migration-plan:
	python3 scripts/media_sort_migrate.py plan --repo . --manifest "$(MEDIA_SORT_MIGRATION_MANIFEST)" --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-apply:
	python3 scripts/media_sort_migrate.py apply --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-verify:
	python3 scripts/media_sort_migrate.py verify --repo . --plan "$(MEDIA_SORT_MIGRATION_PLAN)"

media-sort-migration-test:
	python3 -B -m unittest scripts/test_media_sort_migrate.py
