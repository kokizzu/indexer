# Backup storage access
.PHONY: backup-sshfs-access-plan backup-sshfs-access-configure
.PHONY: backup-sshfs-access-remount backup-sshfs-access-verify backup-sshfs-access-verify-user
.PHONY: backup-sshfs-access-diagnose backup-sshfs-access-users backup-sshfs-access-test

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
