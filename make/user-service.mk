# Local user service
INDEXER_USER_BUILD := build/bin/indexer

.PHONY: install-user-service
install-user-service:
	mkdir -p "$(dir $(INDEXER_USER_BUILD))"
	go build -o "$(INDEXER_USER_BUILD)" .
	install -D -m 0755 "$(INDEXER_USER_BUILD)" "$(HOME)/go/bin/indexer"
	install -D -m 0644 deploy/indexer.service "$(HOME)/.config/systemd/user/indexer.service"
	systemctl --user daemon-reload
	systemctl --user enable indexer.service
	systemctl --user restart indexer.service
