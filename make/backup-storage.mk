# Backup storage access
.PHONY: backup-sshfs-access-plan backup-sshfs-access-configure
.PHONY: backup-sshfs-access-remount backup-sshfs-access-verify backup-sshfs-access-verify-user
.PHONY: backup-sshfs-access-diagnose backup-sshfs-access-users backup-sshfs-access-test
.PHONY: backup-archive-test
.PHONY: backup-scheduler-test backup-scheduler-status backup-scheduler-runtime-status
.PHONY: backup-scheduler-disable-plan backup-scheduler-disable backup-scheduler-config-test
.PHONY: backup-scheduler-service-status-test

backup-sshfs-access-plan:
	python3 scripts/backup-sshfs-access.py plan

backup-sshfs-access-configure:
	sudo -n python3 scripts/backup-sshfs-access.py configure

backup-sshfs-access-remount:
	sudo -n python3 scripts/backup-sshfs-access.py remount

backup-sshfs-access-verify:
	sudo -n python3 scripts/backup-sshfs-access.py verify-root

backup-sshfs-access-verify-user:
	python3 scripts/backup-sshfs-access.py verify-user

backup-sshfs-access-diagnose:
	python3 scripts/backup-sshfs-access.py diagnose

backup-sshfs-access-users:
	python3 scripts/backup-sshfs-access.py users

backup-sshfs-access-test:
	python3 -I scripts/test_backup_sshfs_access.py

backup-scheduler-test:
	go test ./conf ./domain -run 'TestLoadConfigBackupScheduler|TestStartBackupScheduler|TestBackupRunResultWorksWithSchedulerDisabled'

backup-scheduler-status:
	env -u BACKUP_SCHEDULER_ENABLED go run main.go backup-scheduler-status

backup-scheduler-runtime-status:
	python3 scripts/backup-scheduler-service-status.py

backup-scheduler-disable:
	python3 scripts/backup-scheduler-config.py disable

backup-scheduler-disable-plan:
	python3 scripts/backup-scheduler-config.py plan

backup-scheduler-config-test:
	python3 -I scripts/test_backup_scheduler_config.py

backup-scheduler-service-status-test:
	python3 -I scripts/test_backup_scheduler_service_status.py

backup-archive-test:
	sh -n scripts/install-backup-sudoers.sh
	go test ./domain ./presentation -run 'TestBackupArchive|TestStreamBackupArchive'
