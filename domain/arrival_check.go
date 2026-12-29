package domain

import (
	"context"
	"crypto/sha256"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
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
	groups := map[string][]string{}
	for _, path := range paths {
		scope := filepath.Dir(path)
		if !filepath.IsAbs(path) || filepath.Clean(path) != path {
			return "", nil, fmt.Errorf("unclean arrival path")
		}
		groups[scope] = append(groups[scope], path)
	}
	store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
	if err != nil {
		return "", nil, err
	}
	defer store.Close()
	var items []mediaops.PlanItem
	var mount string
	for scope, selection := range groups {
		group, volume, err := d.reviewArrivalScope(store, scope, selection)
		if err != nil {
			return "", nil, err
		}
		if mount != "" && mount != volume {
			return "", nil, fmt.Errorf("review each volume separately")
		}
		mount = volume
		items = append(items, group...)
	}
	sort.Slice(items, func(i, j int) bool { return items[i].SourcePath < items[j].SourcePath })
	lane := arrivalLane(mount)
	expected := arrivalToken(items)
	if token == "" {
		return expected, items, nil
	}
	if token != expected {
		return "", nil, fmt.Errorf("selection changed; preview again")
	}
	run, created, err := store.EnqueueRunWithItemsUnique(mediaops.Run{ID: lane + "-" + token, Task: arrivalTask, QueueName: lane, Priority: 5}, items)
	if err != nil {
		return "", nil, err
	}
	if !created {
		return "", nil, fmt.Errorf("existing arrival run %s; selection not queued", run.ID)
	}
	return run.ID, items, nil
}

func looseAnimeScope(scope string, root RootInfo) bool {
	return root.Kind == "unsorted" && root.Path == scope && filepath.Base(scope) == "_as-new"
}

func (d *Domain) reviewArrivalScope(store *mediaops.Store, scope string, paths []string) ([]mediaops.PlanItem, string, error) {
	root, ok := d.mediaIndexRootFor(scope)
	loose := looseAnimeScope(scope, root)
	if !ok || (!loose && filepath.Dir(scope) != root.Path) || !filepath.IsAbs(scope) {
		return nil, "", fmt.Errorf("expected indexed title folder")
	}
	pin, err := d.mediaMountGuard.Pin(scope, false)
	if err != nil {
		return nil, "", err
	}
	defer pin.Close()
	dir, err := pin.Resolve(scope)
	if err != nil {
		return nil, "", err
	}
	var rows []model.FileEntry
	if loose {
		rows, err = d.Store.LoadExactEntries(paths)
	} else {
		rows, err = d.Store.LoadEntriesUnder(scope)
	}
	if err != nil {
		return nil, "", err
	}
	items, err := arrivalItems(scope, paths, rows)
	if err != nil {
		return nil, "", err
	}
	for _, item := range items {
		info, err := os.Lstat(filepath.Join(dir, item.Title))
		if err != nil || !isIndexedIdentity(info, item) || !d.IsIndexableVideoExt(filepath.Ext(item.Title)) {
			return nil, "", fmt.Errorf("unverified arrival: %s", item.Title)
		}
		active, err := store.ActiveItem(item.ID)
		if err != nil {
			return nil, "", err
		}
		if active {
			return nil, "", fmt.Errorf("already scheduled: %s", item.Title)
		}
	}
	if err := pin.Recheck(scope, false); err != nil {
		return nil, "", err
	}
	return items, pin.Status().Mountpoint, nil
}

func arrivalLane(mount string) string {
	sum := sha256.Sum256([]byte(mount))
	return fmt.Sprintf("%s-%x", arrivalQueue, sum[:8])
}

// ArrivalLane also recognizes the original single-lane run IDs for restart recovery.
func ArrivalLane(id string) (string, error) {
	if !regexp.MustCompile("^arrival-check(-[0-9a-f]{16})?-[0-9a-f]{64}$").MatchString(id) {
		return "", fmt.Errorf("invalid arrival run")
	}
	return id[:len(id)-65], nil
}

// The abstract datagram address provides a process-lifetime lock without
// leaving lock files or requiring a writable media mount.
func lockArrivalLane(db, lane string) (io.Closer, error) {
	if lane == arrivalQueue {
		return lockArrivalWorker(db)
	}
	name := fmt.Sprintf("@indexer-%d-%s", os.Getuid(), lane)
	return net.ListenUnixgram("unixgram", &net.UnixAddr{Name: name, Net: "unixgram"})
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
	lane, err := ArrivalLane(id)
	if err != nil {
		return err
	}
	d := arrivalDomain(cfg)
	if !d.mediaMountGuard.Enabled() {
		return fmt.Errorf("mount guard required")
	}
	defer d.releaseMediaMountPins()
	lock, err := lockArrivalLane(cfg.MediaOpsDB, lane)
	if err != nil {
		return err
	}
	defer lock.Close()
	store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
	if err != nil {
		return err
	}
	defer store.Close()
	if err := store.RecoverArrivalClaim(lane, id); err != nil {
		return err
	}
	if err := store.ClaimWorkerRun(lane, arrivalTask, id); err != nil {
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
