package domain

import (
	"context"
	"crypto/sha256"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"syscall"
	"time"

	"indexer/conf"
	"indexer/mediamount"
	"indexer/mediaops"
	"indexer/model"
)

const arrivalQueue = "arrival-check"
const arrivalTask = "arrival-decode"

func arrivalItems(scope string, paths []string, rows []model.FileEntry) ([]mediaops.PlanItem, error) {
	if len(paths) == 0 {
		return nil, fmt.Errorf("no arrivals selected")
	}
	seen := map[string]bool{}
	var items []mediaops.PlanItem
	for _, path := range paths {
		if seen[path] || filepath.Clean(path) != path || !filepath.IsAbs(path) || filepath.Dir(path) != scope {
			return nil, fmt.Errorf("expected unique direct children of one title folder")
		}
		seen[path] = true
		var item mediaops.PlanItem
		for _, row := range rows {
			if row.Path != path {
				continue
			}
			modified := row.ModifiedAt.UnixMilli()
			if item.ID != "" || row.IsDir != 0 || row.Size <= 0 || modified <= 0 {
				return nil, fmt.Errorf("ambiguous or incomplete index entry: %s", path)
			}
			item = mediaops.PlanItem{ID: mediaIntegrityItemID(path, row.Size, modified), Title: filepath.Base(path), State: "pending", SourcePath: path, SizeBytes: row.Size, FileModifiedAt: modified}
		}
		if item.ID == "" {
			return nil, fmt.Errorf("not indexed: %s", path)
		}
		items = append(items, item)
	}
	sort.Slice(items, func(i, j int) bool { return items[i].SourcePath < items[j].SourcePath })
	return items, nil
}

func arrivalToken(items []mediaops.PlanItem) string {
	h := sha256.New()
	for _, item := range items {
		h.Write([]byte(item.ID))
	}
	return fmt.Sprintf("%x", h.Sum(nil))
}

func arrivalDomain(cfg conf.Config) *Domain {
	return &Domain{
		Cfg: cfg, Store: model.NewStore(cfg, &http.Client{Timeout: time.Minute}),
		mediaMountGuard: mediamount.New(cfg.MediaMountExpectationsPath),
		mediaMountPins:  map[string]*mediamount.PinnedPath{},
	}
}

// PlanArrivals revalidates the reviewed selection before enqueueing. An empty token is preview-only.
func PlanArrivals(cfg conf.Config, paths []string, token string) (string, []mediaops.PlanItem, error) {
	d := arrivalDomain(cfg)
	if len(paths) == 0 || !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" {
		return "", nil, fmt.Errorf("require video paths, mount guard and ClickHouse")
	}
	scope := filepath.Dir(paths[0])
	root, ok := d.mediaIndexRootFor(scope)
	if !ok || filepath.Dir(scope) != root.Path || !filepath.IsAbs(scope) {
		return "", nil, fmt.Errorf("expected indexed title folder")
	}
	pin, err := d.mediaMountGuard.Pin(scope, false)
	if err != nil {
		return "", nil, err
	}
	defer pin.Close()
	dir, err := pin.Resolve(scope)
	if err != nil {
		return "", nil, err
	}
	rows, err := d.Store.LoadEntriesUnder(scope)
	if err != nil {
		return "", nil, err
	}
	items, err := arrivalItems(scope, paths, rows)
	if err != nil {
		return "", nil, err
	}
	store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
	if err != nil {
		return "", nil, err
	}
	defer store.Close()
	for _, item := range items {
		info, err := os.Lstat(filepath.Join(dir, item.Title))
		if err != nil || !isIndexedIdentity(info, item) || !d.IsIndexableVideoExt(filepath.Ext(item.Title)) {
			return "", nil, fmt.Errorf("unverified arrival: %s", item.Title)
		}
		active, err := store.ActiveItem(item.ID)
		if err != nil {
			return "", nil, err
		}
		if active {
			return "", nil, fmt.Errorf("already scheduled: %s", item.Title)
		}
	}
	if err := pin.Recheck(scope, false); err != nil {
		return "", nil, err
	}
	expected := arrivalToken(items)
	if token == "" {
		return expected, items, nil
	}
	if token != expected {
		return "", nil, fmt.Errorf("selection changed; preview again")
	}
	run, created, err := store.EnqueueRunWithItemsUnique(mediaops.Run{ID: arrivalQueue + "-" + token, Task: arrivalTask, QueueName: arrivalQueue, Priority: 5}, items)
	if err != nil {
		return "", nil, err
	}
	if !created {
		return "", nil, fmt.Errorf("existing arrival run %s; selection not queued", run.ID)
	}
	return run.ID, items, nil
}

// The lock lives on the state directory, not the SQLite database or a disposable lock file.
func lockArrivalWorker(db string) (*os.File, error) {
	dir, err := os.Open(filepath.Dir(db))
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(dir.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		dir.Close()
		return nil, fmt.Errorf("arrival worker lock: %w", err)
	}
	return dir, nil
}

// RunArrivals shares integrity pause controls, device locks and receipts with the live scan.
func RunArrivals(cfg conf.Config, id string) error {
	if id == "" {
		return fmt.Errorf("missing run id")
	}
	d := arrivalDomain(cfg)
	if !d.mediaMountGuard.Enabled() {
		return fmt.Errorf("mount guard required")
	}
	defer d.releaseMediaMountPins()
	lock, err := lockArrivalWorker(cfg.MediaOpsDB)
	if err != nil {
		return err
	}
	defer lock.Close()
	store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
	if err != nil {
		return err
	}
	defer store.Close()
	if err := store.RecoverArrivalClaim(id); err != nil {
		return err
	}
	if err := store.ClaimWorkerRun(arrivalQueue, arrivalTask, id); err != nil {
		return err
	}
	d.runMediaOpsIntegrity(context.Background(), mediaops.Workflow{Dir: cfg.MediaOpsWorkflowDir}, store, id)
	snap, err := store.SnapshotForRun(id)
	if err != nil {
		return err
	}
	if snap.Run.Status != "completed" {
		return fmt.Errorf("arrival check %s: %s", id, snap.Run.Status)
	}
	return nil
}
