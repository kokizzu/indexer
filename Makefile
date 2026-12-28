APP=indexer
GO_FILES=$(shell rg --files -g '*.go')

.PHONY: web web-dev air migrate cli-reindex cli-search svelte-watch svelte-build test build format-go clickhouse gen-views verify-dependency-security

web:
	go run main.go web

web-dev:
	./scripts/run-web-dev.sh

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
	bash ./gen-views.sh

verify-dependency-security:
	bash ./scripts/verify-dependency-security.sh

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
