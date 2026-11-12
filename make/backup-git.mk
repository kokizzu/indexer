.PHONY: backup-git-status backup-git-test
.PHONY: backup-git-stage backup-git-publish
.PHONY: backup-git-test-all
backup-git-test-all:
	python3 scripts/backup-git-check.py test-all
backup-git-status:
	python3 scripts/backup-git-check.py status

backup-git-test:
	python3 scripts/backup-git-check.py test

backup-git-stage:
	python3 scripts/backup-git-check.py stage

backup-git-publish:
	python3 scripts/backup-git-check.py publish
