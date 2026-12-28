package domain

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io/fs"
	"net/http"
	"path/filepath"
	"time"

	"indexer/conf"
	"indexer/mediamount"
	"indexer/model"
)

type stagingEntry struct {
	Path string
	Size int64
	Time int64
	Dir  bool
}

type StagingPreview struct {
	Entries []stagingEntry
	Digest  string
}

func (d *Domain) stagingRoot(scope string) bool {
	root, ok := d.mediaIndexRootFor(scope)
	return ok && root.Path == scope && root.Kind == "unsorted" &&
		filepath.IsAbs(scope) && filepath.Base(scope) == "_es2sort"
}

// Preview metadata only. Fingerprint reads are deferred until the reviewed apply.
func (d *Domain) stagingPlan(scope, pinned string) (StagingPreview, error) {
	var p StagingPreview
	videos := 0
	err := filepath.WalkDir(pinned, func(path string, item fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		info, err := item.Info()
		if err != nil {
			return err
		}
		if !info.IsDir() {
			if !info.Mode().IsRegular() {
				return fmt.Errorf("unexpected file type: %s", path)
			}
			if !d.IsIndexableVideoExt(filepath.Ext(path)) {
				return nil
			}
			if info.Size() == 0 {
				return fmt.Errorf("empty video: %s", path)
			}
			videos++
		}
		rel, err := filepath.Rel(pinned, path)
		if err != nil {
			return err
		}
		p.Entries = append(p.Entries, stagingEntry{filepath.Join(scope, rel), info.Size(), info.ModTime().UnixNano(), info.IsDir()})
		return nil
	})
	if err != nil {
		return p, err
	}
	if videos == 0 {
		return p, fmt.Errorf("no staging videos")
	}
	data, err := json.Marshal(p.Entries)
	if err != nil {
		return p, err
	}
	p.Digest = fmt.Sprintf("%x", sha256.Sum256(data))
	return p, nil
}

// ImportStaging bootstraps an empty index only. An empty digest is preview-only.
func ImportStaging(cfg conf.Config, scope, digest string) (StagingPreview, error) {
	var p StagingPreview
	d := &Domain{Cfg: cfg, Store: model.NewStore(cfg, &http.Client{Timeout: time.Minute}),
		mediaMountGuard: mediamount.New(cfg.MediaMountExpectationsPath)}
	if !d.stagingRoot(scope) || !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" {
		return p, fmt.Errorf("expected a guarded configured Eastern staging root")
	}
	pin, err := d.mediaMountGuard.Pin(scope, digest != "")
	if err != nil {
		return p, err
	}
	defer pin.Close()
	pinned, err := pin.Resolve(scope)
	if err != nil || filepath.Dir(scope) != pin.Status().Mountpoint || filepath.Base(pinned) != filepath.Base(scope) {
		return p, fmt.Errorf("expected direct staging directory under verified mount")
	}
	old, err := d.Store.LoadEntriesUnder(scope)
	if err != nil {
		return p, err
	}
	if len(old) != 0 {
		return p, fmt.Errorf("already indexed: %d entries", len(old))
	}
	p, err = d.stagingPlan(scope, pinned)
	if err != nil {
		return p, err
	}
	if digest == "" {
		return p, pin.Recheck(scope, false)
	}
	if p.Digest != digest {
		return p, fmt.Errorf("staging selection changed; review again")
	}
	err = d.scanMediaOpsIndexScope(scope, func(path string, entries []model.FileEntry) error {
		if len(entries) != len(p.Entries) {
			return fmt.Errorf("selection changed during scan")
		}
		expected := make(map[string]model.FileEntry, len(entries))
		for i, e := range entries {
			if (stagingEntry{e.Path, e.Size, e.ModifiedAt.UnixNano(), e.IsDir == 1}) != p.Entries[i] ||
				(e.IsDir == 0 && e.Fingerprint == "") {
				return fmt.Errorf("changed or unreadable: %s", e.Path)
			}
			expected[e.Path] = e
		}
		fresh, err := d.stagingPlan(scope, pinned)
		if err != nil || fresh.Digest != digest {
			return fmt.Errorf("staging changed during fingerprinting: %v", err)
		}
		if err := pin.Recheck(scope, true); err != nil {
			return err
		}
		if err := d.Store.InsertNewSubtree(path, entries); err != nil {
			return err
		}
		rows, err := d.Store.LoadEntriesUnder(path)
		if err != nil {
			return err
		}
		for _, row := range rows {
			e, ok := expected[row.Path]
			if !ok || e.Size != row.Size || e.IsDir != row.IsDir || e.Fingerprint != row.Fingerprint {
				return fmt.Errorf("inventory mismatch: %s", row.Path)
			}
			delete(expected, row.Path)
		}
		if len(expected) != 0 {
			return fmt.Errorf("missing %d inventory rows", len(expected))
		}
		return pin.Recheck(scope, true)
	})
	return p, err
}
