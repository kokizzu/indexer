package domain

import (
	"fmt"
	"net/http"
	"path/filepath"
	"time"

	"indexer/conf"
	"indexer/mediamount"
	"indexer/model"
)

func (d *Domain) westernImportScope(scope string) bool {
	root, ok := d.mediaIndexRootFor(scope)
	lane := filepath.Base(root.Path)
	return ok && filepath.IsAbs(scope) && filepath.Clean(scope) == scope &&
		filepath.Dir(scope) == root.Path && (lane == "_ws" || lane == "_ws2sort")
}

// ImportWesternSeason indexes only the new folder. The legacy volume isn't an index root.
func ImportWesternSeason(cfg conf.Config, scope string) error {
	// Do not start the service's background workers from a one-shot import.
	d := &Domain{Cfg: cfg, Store: model.NewStore(cfg, &http.Client{Timeout: time.Minute}),
		mediaMountGuard: mediamount.New(cfg.MediaMountExpectationsPath)}
	if !d.westernImportScope(scope) || !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" {
		return fmt.Errorf("expected a guarded, configured Western season directory")
	}
	pin, err := d.mediaMountGuard.Pin(scope, true)
	if err != nil {
		return err
	}
	defer pin.Close()
	return d.scanMediaOpsIndexScope(scope, func(path string, entries []model.FileEntry) error {
		if len(entries) < 2 || entries[0].Path != path || entries[0].IsDir != 1 {
			return fmt.Errorf("empty or invalid import")
		}
		for _, entry := range entries[1:] {
			if entry.Dir != path || entry.IsDir != 0 || entry.Size <= 0 {
				return fmt.Errorf("expected flat video folder")
			}
		}
		if err := pin.Recheck(scope, true); err != nil {
			return err
		}
		current, err := d.Store.LoadEntriesUnder(path)
		if err != nil {
			return err
		}
		if len(current) == 0 {
			if err := d.Store.InsertNewSubtree(path, entries); err != nil {
				return err
			}
			current, err = d.Store.LoadEntriesUnder(path)
			if err != nil {
				return err
			}
		}
		if len(current) != len(entries) {
			return fmt.Errorf("inventory count mismatch")
		}
		for i, row := range current {
			if row.Path != entries[i].Path || row.Size != entries[i].Size || row.IsDir != entries[i].IsDir {
				return fmt.Errorf("inventory mismatch: %s", row.Path)
			}
		}
		if err := pin.Recheck(scope, true); err != nil {
			return err
		}
		return d.Store.RefreshDirectoryStats([]string{path})
	})
}
