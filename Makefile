APP=indexer
BACKUP_HELPER_BUILD=build/bin/indexer-backup-helper
GO_FILES=$(shell rg --files -g '*.go')

.PHONY: web web-dev install-backup-sudoers check-backup-endpoint air migrate cli-reindex cli-search svelte-watch svelte-build test build format-go clickhouse gen-views verify-dependency-security

web:
	go run main.go web

web-dev:
	./scripts/run-web-dev.sh

$(BACKUP_HELPER_BUILD): $(GO_FILES) go.mod go.sum
	mkdir -p $(dir $@)
	go build -o $@ .

install-backup-sudoers: $(BACKUP_HELPER_BUILD) backup-helper-installer-permissions
	sudo ./scripts/install-backup-sudoers.sh "$(abspath $(BACKUP_HELPER_BUILD))"

check-backup-endpoint:
	./scripts/check-backup-endpoint.sh

air:
	air

migrate:
	go run main.go migrate

cli-reindex:
	go run main.go cli reindex

cli-search:
	go run main.go cli search "$(q)"

svelte-watch:
	cd svelte && npm run dev

svelte-build:
	cd svelte && npm run build

.PHONY: svelte-progress-check
svelte-progress-check:
	node scripts/check-progress.cjs

test:
	go test ./...

build:
	go build ./...

GOFMT_FILES ?= $(GO_FILES)
format-go:
	gofmt -w $(GOFMT_FILES)

clickhouse:
	clickhouse client --port 9006 --user userC --password passC --database indexer

gen-views:
	./gen-views.sh

verify-dependency-security:
	bash ./scripts/verify-dependency-security.sh

include make/backup-git.mk
include make/backup-storage.mk
include make/media-artifacts.mk
include make/user-service.mk
include make/media-sort.mk

.PHONY: backup-artifacts-status backup-artifacts-test backup-artifacts-plan
backup-artifacts-status:
	python3 scripts/artifact-backup-maintenance.py status
backup-artifacts-test:
	python3 scripts/artifact-backup-maintenance.py test
backup-artifacts-plan:
	python3 scripts/artifact-backup-maintenance.py plan

.PHONY: backup-artifacts-plan-root
backup-artifacts-plan-root:
	sudo -n python3 scripts/artifact-backup-maintenance.py plan

.PHONY: backup-artifacts-verify
backup-artifacts-verify:
	python3 scripts/artifact-backup-maintenance.py verify
