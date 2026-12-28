package presentation

import (
	"strings"
	"testing"

	"indexer/domain"
)

func TestNoFilesystemBackupRoutes(t *testing.T) {
	app := (&WebServer{Domain: &domain.Domain{}}).App()
	for _, route := range app.GetRoutes() {
		if strings.HasPrefix(route.Path, "/api/backup/") || strings.HasPrefix(route.Path, "/api/internal/backup/") {
			t.Errorf("retired route still registered: %s %s", route.Method, route.Path)
		}
	}
}
