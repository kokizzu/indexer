# Backup storage access
.PHONY: backup-sshfs-access-plan backup-sshfs-access-configure
.PHONY: backup-sshfs-access-remount backup-sshfs-access-verify backup-sshfs-access-verify-user
.PHONY: backup-sshfs-access-diagnose backup-sshfs-access-users backup-sshfs-access-test
.PHONY: backup-archive-test backup-helper-installer-test backup-helper-installer-permissions backup-helper-fixture-test backup-helper-install-verify backup-helper-rollback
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
	sh -n scripts/install-backup-sudoers.sh scripts/backup_helper_install_verify.sh
	python3 -I -m py_compile scripts/test_backup_helper_installer.py scripts/backup_helper_fixture.py
	go test ./domain ./presentation -run 'TestBackupArchive|TestStreamBackupArchive|TestBackupHelperInstaller'
	python3 -I scripts/test_backup_helper_installer.py

backup-helper-installer-test:
	python3 -I scripts/test_backup_helper_installer.py

backup-helper-installer-permissions:
	sh scripts/prepare_backup_helper_installer_mode.sh

backup-helper-fixture-test:
	sudo python3 -I scripts/backup_helper_fixture.py "$(shell id -un)"

backup-helper-install-verify: $(BACKUP_HELPER_BUILD)
	sudo sh scripts/backup_helper_install_verify.sh "$(abspath $(BACKUP_HELPER_BUILD))" "$(shell id -un)"

backup-helper-rollback:
	sudo ./scripts/install-backup-sudoers.sh --rollback "$(rollback_id)"
