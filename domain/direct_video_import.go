package domain

import (
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"time"

	"indexer/conf"
	"indexer/mediamount"
	"indexer/model"
)

func directVideoPresent(rows []model.FileEntry, video model.FileEntry) (bool, error) {
	parent, found := false, false
	for _, row := range rows {
		switch row.Path {
		case filepath.Dir(video.Path):
			if parent || row.IsDir != 1 {
				return false, fmt.Errorf("ambiguous parent directory")
			}
			parent = true
		case video.Path:
			if found || row.IsDir != 0 || row.Size != video.Size || row.Fingerprint != video.Fingerprint {
				return false, fmt.Errorf("conflicting inventory for %s", video.Path)
			}
			found = true
		}
	}
	if !parent {
		return false, fmt.Errorf("destination directory is not indexed")
	}
	return found, nil
}

// ImportDirectVideo adds one qB arrival without claiming a move from an unindexed temp root.
func ImportDirectVideo(cfg conf.Config, path string, size int64) error {
	d := &Domain{Cfg: cfg, Store: model.NewStore(cfg, &http.Client{Timeout: time.Minute}),
		mediaMountGuard: mediamount.New(cfg.MediaMountExpectationsPath)}
	scope := filepath.Dir(path)
	root, ok := d.mediaIndexRootFor(scope)
	if !ok || !filepath.IsAbs(path) || filepath.Clean(path) != path || filepath.Dir(scope) != root.Path ||
		size <= 0 || !d.IsIndexableVideoExt(filepath.Ext(path)) || !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" {
		return fmt.Errorf("expected an exact video in a mounted title folder with a positive size")
	}
	pin, err := d.mediaMountGuard.Pin(scope, true)
	if err != nil {
		return err
	}
	defer pin.Close()
	dir, err := pin.Resolve(scope)
	if err != nil {
		return err
	}
	file := filepath.Join(dir, filepath.Base(path))
	before, err := os.Lstat(file)
	if err != nil || !before.Mode().IsRegular() || before.Size() != size {
		return fmt.Errorf("not a regular file of the expected size: %s", path)
	}
	return d.scanMediaOpsIndexScope(scope, func(_ string, entries []model.FileEntry) error {
		for _, video := range entries {
			if video.Path != path || video.IsDir != 0 || video.Size != size || video.Fingerprint == "" {
				continue
			}
			for attempt := 0; attempt < 2; attempt++ {
				rows, err := d.Store.LoadEntriesUnder(scope)
				if err != nil {
					return err
				}
				present, err := directVideoPresent(rows, video)
				if err != nil {
					return err
				}
				if err := pin.Recheck(scope, true); err != nil {
					return err
				}
				after, err := os.Lstat(file)
				if err != nil || !os.SameFile(before, after) || after.Size() != size || !after.ModTime().Equal(before.ModTime()) {
					return fmt.Errorf("video changed during import")
				}
				if present {
					return d.Store.RefreshDirectoryStats([]string{path})
				}
				if attempt == 0 {
					if err := d.Store.InsertNewSubtree(path, []model.FileEntry{video}); err != nil {
						return err
					}
				}
			}
		}
		return fmt.Errorf("could not verify indexed video: %s", path)
	})
}
