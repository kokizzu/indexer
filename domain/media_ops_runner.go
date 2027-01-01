package domain

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"indexer/mediaops"
)

var ErrMediaOpsRunActive = errors.New("a media sort run is already active")

var mediaEpisodeIDs = regexp.MustCompile(`(?i)S[0-9]{1,2}E[0-9]{1,3}`)
var mediaOpsHnimeHash = regexp.MustCompile(`(?i)^(?:[0-9a-f]{40}|[0-9a-f]{64})$`)

const (
	mediaOpsSortQueue      = "qbt-sort"
	mediaOpsSyncQueue      = "index-sync"
	mediaOpsIntegrityQueue = "integrity-check"
	mediaOpsSortTask       = "completed-qbt-sort"
	mediaOpsHnimeTask      = "hnime-collection-sort"
	mediaOpsSyncTask       = "clickhouse-path-sync"
	mediaOpsIntegrityTask  = "full-video-decode"
)

func (d *Domain) StartMediaOpsSort() (mediaops.Snapshot, error) {
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	if err := workflow.Validate(); err != nil {
		return mediaops.Snapshot{}, err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	runID, err := newMediaOpsRunID("qbt-sort")
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if _, _, err := store.EnqueueRunUnique(mediaops.Run{
		ID: runID, Task: mediaOpsSortTask, QueueName: mediaOpsSortQueue, Priority: 10,
		Activity: "Waiting to refresh completed qBittorrent queue",
	}); err != nil {
		return mediaops.Snapshot{}, err
	}
	d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	return store.Snapshot()
}

func (d *Domain) StartMediaOpsHnimeSort() (mediaops.Snapshot, error) {
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	if err := workflow.Validate(); err != nil {
		return mediaops.Snapshot{}, err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	runID, err := newMediaOpsRunID("hnime-sort")
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	run, _, err := store.EnqueueRunUnique(mediaops.Run{
		ID: runID, Task: mediaOpsHnimeTask, QueueName: mediaOpsSortQueue, Priority: 5,
		Activity: "Waiting for the qBittorrent sort lane before planning HCollection files",
	})
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	return store.SnapshotForRun(run.ID)
}

func (d *Domain) SetMediaOpsQueuePaused(name string, paused bool) error {
	store, err := d.mediaOpsStore()
	if err != nil {
		return err
	}
	return store.SetQueuePaused(name, paused)
}

// Wait between operations, never while holding a device lock or a transaction.
func waitMediaOpsResume(ctx context.Context, store *mediaops.Store, lane string) error {
	for {
		paused, _, err := store.QueueControl(lane)
		if err != nil {
			return err
		}
		if !paused {
			return ctx.Err()
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(time.Second):
		}
	}
}

func (d *Domain) RequestMediaOpsHnimeReplan(runID string) (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if _, err := store.RequestHnimeReplan(runID); err != nil {
		return mediaops.Snapshot{}, err
	}
	return store.SnapshotForRun(runID)
}

func (d *Domain) StartMediaOpsIndexSync() (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	pending, err := store.PendingSyncCount()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if pending > 0 && d.Store != nil && strings.TrimSpace(d.Cfg.ClickHouseURL) != "" {
		if _, _, err := d.enqueueMediaOpsSync(store, pending); err != nil {
			return mediaops.Snapshot{}, err
		}
		d.startMediaOpsQueueWorker(mediaOpsSyncQueue)
	}
	return store.Snapshot()
}

func (d *Domain) StartMediaOpsIntegrityCheck() (mediaops.Snapshot, error) {
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	if err := workflow.Validate(); err != nil {
		return mediaops.Snapshot{}, err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if existing, _, err := store.ResumeInterruptedRun(mediaOpsIntegrityQueue, mediaOpsIntegrityTask); err != nil {
		return mediaops.Snapshot{}, err
	} else if existing.ID != "" {
		d.startMediaOpsQueueWorker(mediaOpsIntegrityQueue)
		return store.SnapshotForRun(existing.ID)
	}

	roots := d.Cfg.AllRoots()
	if len(roots) == 0 {
		return mediaops.Snapshot{}, errors.New("no configured media roots for integrity check")
	}
	if _, err := d.CheckMediaMounts(roots, false); err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount preflight: %w", err)
	}
	entries, err := d.MediaLibrarySnapshot(roots)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	items := make([]mediaops.PlanItem, 0, len(entries))
	for _, entry := range entries {
		path := filepath.Clean(strings.TrimSpace(entry.Path))
		if entry.IsDir != 0 || entry.Size <= 0 || !filepath.IsAbs(path) || !isConfiguredMediaOpsVideo(path, d.Cfg.MoviesExts) {
			continue
		}
		if _, ok := d.mediaIndexRootFor(path); !ok {
			continue
		}
		itemID := mediaIntegrityItemID(path, entry.Size, entry.ModifiedAt)
		items = append(items, mediaops.PlanItem{
			ID: itemID, Title: entry.Base, State: "pending", SourcePath: path,
			SizeBytes: entry.Size, FileModifiedAt: entry.ModifiedAt,
		})
	}
	if len(items) == 0 {
		snapshot, err := store.Snapshot()
		if err != nil {
			return mediaops.Snapshot{}, err
		}
		snapshot.Message = "No eligible videos in the current ClickHouse library snapshot"
		return snapshot, nil
	}
	runID, err := newMediaOpsRunID("integrity-check")
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	run, _, err := store.EnqueueRunWithItemsUnique(mediaops.Run{
		ID: runID, Task: mediaOpsIntegrityTask, QueueName: mediaOpsIntegrityQueue, Priority: 5,
		Activity: fmt.Sprintf("Queued %d indexed videos for full decode", len(items)),
	}, items)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	d.startMediaOpsQueueWorker(mediaOpsIntegrityQueue)
	return store.SnapshotForRun(run.ID)
}

func (d *Domain) StartMediaOpsWorkers() error {
	if err := (mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}).Validate(); err != nil {
		return err
	}
	store, err := d.mediaOpsStore()
	if err != nil {
		return err
	}
	recoveryID, err := newMediaOpsRunID("qbt-sort-recovery")
	if err != nil {
		return err
	}
	if _, _, err := store.RequeueInterruptedRun(mediaOpsSortQueue, mediaOpsSortTask, recoveryID); err != nil {
		return err
	}
	if hnimeRun, _, err := store.ResumeInterruptedRun(mediaOpsSortQueue, mediaOpsHnimeTask); err != nil {
		return err
	} else if hnimeRun.ID != "" {
		d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	}
	d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	if integrityRun, _, err := store.ResumeInterruptedRun(mediaOpsIntegrityQueue, mediaOpsIntegrityTask); err != nil {
		return err
	} else if integrityRun.ID != "" {
		d.startMediaOpsQueueWorker(mediaOpsIntegrityQueue)
	}
	pending, err := store.PendingSyncCount()
	if err != nil {
		return err
	}
	if pending > 0 {
		_, err = d.StartMediaOpsIndexSync()
	}
	d.startMediaFollowUps(store)
	return err
}

func (d *Domain) startMediaFollowUps(store *mediaops.Store) {
	for _, lane := range []string{"episode-coverage", "english-subtitles"} {
		d.mediaOpsWorkerMu.Lock()
		if !d.mediaOpsWorkers[lane] {
			d.mediaOpsWorkers[lane] = true
			go d.runMediaFollowUps(store, lane)
		}
		d.mediaOpsWorkerMu.Unlock()
	}
}

func (d *Domain) runMediaFollowUps(store *mediaops.Store, lane string) {
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	for {
		// Serialize the empty check with wakeups from newly committed merges.
		d.mediaOpsWorkerMu.Lock()
		job, err := store.NextFollowUp(lane)
		if err != nil || job.Scope == "" {
			delete(d.mediaOpsWorkers, lane)
			d.mediaOpsWorkerMu.Unlock()
			if err != nil {
				log.Printf("media-ops %s: %v", lane, err)
			}
			return
		}
		d.mediaOpsWorkerMu.Unlock()
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
		state, reason, err := workflow.ReviewScope(ctx, job)
		cancel()
		if err != nil {
			log.Printf("media-ops %s: %v", lane, err)
			state, reason = "deferred", "Scope review unavailable; check worker logs"
		}
		if err := store.FinishFollowUp(job, state, reason); err != nil {
			log.Printf("media-ops %s: save review: %v", lane, err)
			d.stopMediaOpsQueueWorker(lane)
			return
		}
	}
}

func newMediaOpsRunID(prefix string) (string, error) {
	var entropy [12]byte
	if _, err := rand.Read(entropy[:]); err != nil {
		return "", err
	}
	return prefix + "-" + hex.EncodeToString(entropy[:]), nil
}

func mediaIntegrityItemID(path string, size, modifiedAt int64) string {
	identity := fmt.Sprintf("%s\x00%d\x00%d", filepath.Clean(path), size, modifiedAt)
	digest := sha256.Sum256([]byte(identity))
	return hex.EncodeToString(digest[:])
}

func isConfiguredMediaOpsVideo(path string, extensions []string) bool {
	extension := strings.TrimPrefix(strings.ToLower(filepath.Ext(path)), ".")
	if extension == "" {
		return false
	}
	for _, configured := range extensions {
		configured = strings.TrimPrefix(strings.ToLower(strings.TrimSpace(configured)), ".")
		if configured != "" && extension == configured {
			return true
		}
	}
	return false
}

func (d *Domain) startMediaOpsQueueWorker(queueName string) {
	d.mediaOpsWorkerMu.Lock()
	if d.mediaOpsWorkers[queueName] {
		d.mediaOpsWorkerMu.Unlock()
		return
	}
	d.mediaOpsWorkers[queueName] = true
	d.mediaOpsWorkerMu.Unlock()
	go d.runMediaOpsQueue(context.Background(), queueName)
}

func (d *Domain) runMediaOpsQueue(ctx context.Context, queueName string) {
	store, err := d.mediaOpsStore()
	if err != nil {
		log.Printf("media-ops queue %s: open state: %v", queueName, err)
		d.stopMediaOpsQueueWorker(queueName)
		return
	}
	workflow := mediaops.Workflow{Dir: d.Cfg.MediaOpsWorkflowDir}
	retryCompletedSync := false
	for {
		run, claimed, err := store.ClaimNextRun(queueName)
		if err != nil {
			log.Printf("media-ops queue %s: claim: %v", queueName, err)
			d.stopMediaOpsQueueWorker(queueName)
			return
		}
		if !claimed {
			if queueName == mediaOpsSyncQueue && retryCompletedSync {
				pending, pendingErr := store.PendingSyncCount()
				if pendingErr != nil {
					log.Printf("media-ops queue %s: pending receipt count: %v", queueName, pendingErr)
					d.stopMediaOpsQueueWorker(queueName)
					return
				}
				if pending > 0 {
					if _, _, err := d.enqueueMediaOpsSync(store, pending); err != nil {
						log.Printf("media-ops queue %s: enqueue remaining receipts: %v", queueName, err)
						d.stopMediaOpsQueueWorker(queueName)
						return
					}
					retryCompletedSync = false
					continue
				}
			}
			d.mediaOpsWorkerMu.Lock()
			run, claimed, err = store.ClaimNextRun(queueName)
			if err != nil {
				d.mediaOpsWorkerMu.Unlock()
				log.Printf("media-ops queue %s: final claim: %v", queueName, err)
				d.stopMediaOpsQueueWorker(queueName)
				return
			}
			if !claimed {
				delete(d.mediaOpsWorkers, queueName)
				d.mediaOpsWorkerMu.Unlock()
				return
			}
			d.mediaOpsWorkerMu.Unlock()
		}

		if queueName == mediaOpsSortQueue || queueName == mediaOpsIntegrityQueue {
			if err := waitMediaOpsResume(ctx, store, queueName); err != nil {
				d.finishMediaOpsRun(store, run.ID, "failed", "dispatch", "Could not read queue control", err.Error())
				continue
			}
		}
		switch {
		case queueName == mediaOpsSortQueue && run.Task == mediaOpsSortTask:
			d.runMediaOpsSort(ctx, workflow, store, run.ID)
		case queueName == mediaOpsSortQueue && run.Task == mediaOpsHnimeTask:
			d.runMediaOpsHnimeSort(ctx, workflow, store, run.ID)
		case queueName == mediaOpsSyncQueue && run.Task == mediaOpsSyncTask:
			retryCompletedSync = d.runMediaOpsIndexSync(store, run.ID) == "completed"
		case queueName == mediaOpsIntegrityQueue && run.Task == mediaOpsIntegrityTask:
			d.runMediaOpsIntegrity(ctx, workflow, store, run.ID)
		default:
			d.finishMediaOpsRun(store, run.ID, "failed", "dispatch", "No worker registered for task", fmt.Sprintf("queue=%s task=%s", queueName, run.Task))
		}
	}
}

func (d *Domain) stopMediaOpsQueueWorker(queueName string) {
	d.mediaOpsWorkerMu.Lock()
	delete(d.mediaOpsWorkers, queueName)
	d.mediaOpsWorkerMu.Unlock()
}

func (d *Domain) runMediaOpsIndexSync(store *mediaops.Store, runID string) string {
	_ = store.UpdateRun(runID, mediaops.Run{Status: "running", Phase: "index-sync", Activity: "Applying recorded path changes to ClickHouse"})
	for {
		if err := d.syncMediaOpsMoves(store); err != nil {
			d.finishMediaOpsRun(store, runID, "partial", "index-sync", "ClickHouse sync is pending retry", err.Error())
			return "partial"
		}
		pending, err := store.PendingSyncCount()
		if err != nil {
			d.finishMediaOpsRun(store, runID, "failed", "index-sync", "Could not count remaining index receipts", err.Error())
			return "failed"
		}
		if pending == 0 {
			d.finishMediaOpsRun(store, runID, "completed", "completed", "ClickHouse path index is up to date", "")
			return "completed"
		}
		_ = store.UpdateRun(runID, mediaops.Run{Status: "running", Phase: "index-sync", Activity: fmt.Sprintf("Applying %d remaining path changes", pending)})
	}
}

var integrityStagingFolder = regexp.MustCompile(`/(?:_as-new|_ws2sort|_es2sort|_w2sort)/[^/]+`)

func orderIntegrityItems(items []mediaops.PlanItem) {
	// A season move can be waiting for its last few checks. Count only
	// this volume's pending bytes, including nested files in the same batch.
	folders := make(map[string]string)
	remaining := make(map[string]int64)
	for _, item := range items {
		if match := integrityStagingFolder.FindStringIndex(item.SourcePath); match != nil {
			folder := item.SourcePath[:match[1]]
			folders[item.SourcePath] = folder
			remaining[folder] += item.SizeBytes
		}
	}
	sort.SliceStable(items, func(i, j int) bool {
		a, b := folders[items[i].SourcePath], folders[items[j].SourcePath]
		if a != b {
			if a == "" || b == "" {
				return a != ""
			}
			if remaining[a] != remaining[b] {
				return remaining[a] < remaining[b]
			}
			return a < b
		}
		if items[i].SizeBytes != items[j].SizeBytes {
			return items[i].SizeBytes < items[j].SizeBytes
		}
		return strings.ToLower(items[i].Title) < strings.ToLower(items[j].Title)
	})
}

func (d *Domain) runMediaOpsIntegrity(ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string) {
	items, err := store.PendingItems(runID)
	if err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "full-decode", "Could not load durable integrity items", err.Error())
		return
	}
	groups := map[string][]mediaops.PlanItem{}
	rootDevices := map[string]string{}
	var failures []string
	for _, item := range items {
		root, ok := d.mediaIndexRootFor(item.SourcePath)
		if !ok {
			reason := "indexed video path is outside configured media roots"
			_ = store.UpdateItem(runID, item.ID, "held", reason, "")
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, reason))
			continue
		}
		device, found := rootDevices[root.Path]
		if !found {
			if mountErr := d.checkIntegrityMount(root.Path); mountErr != nil {
				_ = store.UpdateItem(runID, item.ID, "held", "media mount preflight failed", mountErr.Error())
				failures = append(failures, fmt.Sprintf("%s: media mount preflight failed: %v", item.Title, mountErr))
				continue
			}
			info, statErr := os.Stat(root.Path)
			if statErr != nil {
				_ = store.UpdateItem(runID, item.ID, "held", "media volume is unavailable", statErr.Error())
				failures = append(failures, fmt.Sprintf("%s: media volume is unavailable: %v", item.Title, statErr))
				continue
			}
			stat, statOK := info.Sys().(*syscall.Stat_t)
			if !statOK {
				reason := "media filesystem does not expose a device identity"
				_ = store.UpdateItem(runID, item.ID, "held", reason, "")
				failures = append(failures, fmt.Sprintf("%s: %s", item.Title, reason))
				continue
			}
			device = fmt.Sprintf("device-%x", uint64(stat.Dev))
			rootDevices[root.Path] = device
		}
		groups[device] = append(groups[device], item)
	}

	keys := make([]string, 0, len(groups))
	for key := range groups {
		keys = append(keys, key)
		orderIntegrityItems(groups[key])
	}
	sort.Strings(keys)
	if err := store.UpdateRun(runID, mediaops.Run{
		Status: "running", Phase: "full-decode",
		Activity: fmt.Sprintf("Running %d per-volume decode worker(s), one FFmpeg core per volume", len(keys)),
	}); err != nil {
		log.Printf("media-ops integrity run %s: start progress: %v", runID, err)
		if finishErr := store.UpdateRun(runID, mediaops.Run{
			Status: "failed", Phase: "full-decode", Activity: "Could not persist integrity-run start progress",
			LastError: err.Error(),
		}); finishErr != nil {
			log.Printf("media-ops integrity run %s: could not persist failed start state: %v", runID, finishErr)
		}
		return
	}
	var failuresMu sync.Mutex
	var workers sync.WaitGroup
	for _, key := range keys {
		groupKey := key
		groupItems := groups[groupKey]
		workers.Add(1)
		go func() {
			defer workers.Done()
			groupFailures := d.runMediaOpsIntegrityGroup(ctx, workflow, store, runID, groupKey, groupItems)
			if len(groupFailures) == 0 {
				return
			}
			failuresMu.Lock()
			failures = append(failures, groupFailures...)
			failuresMu.Unlock()
		}()
	}
	workers.Wait()

	snapshot, snapshotErr := store.SnapshotForRun(runID)
	if snapshotErr != nil {
		d.finishMediaOpsRun(store, runID, "failed", "completed", "Could not summarize integrity run", snapshotErr.Error())
		return
	}
	status := "completed"
	if snapshot.Run.Pending > 0 || snapshot.Run.Running > 0 || snapshot.Run.Held > 0 || snapshot.Run.Failed > 0 || len(failures) > 0 {
		status = "partial"
	}
	d.finishMediaOpsRun(store, runID, status, "completed", fmt.Sprintf(
		"Full decode finished: %d verified, %d held, %d failed across %d mounted volume(s)", snapshot.Run.Verified, snapshot.Run.Held, snapshot.Run.Failed, len(keys),
	), strings.Join(uniqueStrings(failures), "; "))
}

// Keep the original per-device order for ordinary items. Removing dispatched
// IDs also skips priority picks when the ordinary cursor reaches them later.
func integrityPicker(items []mediaops.PlanItem) func([]string) mediaops.PlanItem {
	positions := make(map[string]int, len(items))
	for i, item := range items {
		positions[item.ID] = i
	}
	cursor := 0
	return func(priority []string) mediaops.PlanItem {
		for _, id := range priority {
			if i, ok := positions[id]; ok {
				delete(positions, id)
				return items[i]
			}
		}
		for cursor < len(items) {
			item := items[cursor]
			cursor++
			if _, ok := positions[item.ID]; ok {
				delete(positions, item.ID)
				return item
			}
		}
		return mediaops.PlanItem{}
	}
}

func (d *Domain) runMediaOpsIntegrityGroup(
	ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID, device string,
	items []mediaops.PlanItem,
) []string {
	var failures []string
	next := integrityPicker(items)
	warned := false
	for index := range items {
		if err := waitMediaOpsResume(ctx, store, mediaOpsIntegrityQueue); err != nil {
			return append(failures, err.Error())
		}
		priority, err := store.IntegrityPriorities(runID)
		if err != nil && !warned {
			log.Printf("media-ops integrity %s: using ordinary order on %s: %v", runID, device, err)
			warned = true
		}
		item, err := store.ClaimIntegrityItem(runID, next(priority))
		if err != nil {
			failures = append(failures, fmt.Sprintf("%s: could not persist running state: %v", item.Title, err))
			continue
		}
		before, identityErr := d.checkIntegrityItemIdentity(item)
		if identityErr != nil {
			_ = store.UpdateItem(runID, item.ID, "held", identityErr.Error(), "")
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, identityErr.Error()))
			continue
		}

		var progressErr error
		progressErr = store.UpdateItemProgress(runID, item.ID,
			fmt.Sprintf("[%s] waiting for decode slot (%d/%d on this volume)", device, index+1, len(items)), 0, 0)
		if progressErr != nil {
			_ = store.UpdateItem(runID, item.ID, "failed", "Could not persist decode start progress", progressErr.Error())
			failures = append(failures, fmt.Sprintf("%s: could not persist decode start progress: %v", item.Title, progressErr))
			continue
		}
		itemCtx, cancel := context.WithCancel(ctx)
		verifyErr := workflow.VerifyIntegrity(itemCtx, item.SourcePath, func(line string) {
			line = strings.TrimSpace(line)
			if len(line) > 600 {
				line = line[:600]
			}
			if line == "" || progressErr != nil {
				return
			}
			mediaSeconds, speedX := mediaOpsFFmpegProgress(line)
			progressErr = store.UpdateItemProgress(runID, item.ID, line, mediaSeconds, speedX)
			if progressErr != nil {
				cancel()
			}
		})
		cancel()
		if progressErr != nil {
			_ = store.UpdateItem(runID, item.ID, "failed", "Could not persist decode progress", progressErr.Error())
			failures = append(failures, fmt.Sprintf("%s: could not persist decode progress: %v", item.Title, progressErr))
			continue
		}
		if mountErr := d.checkIntegrityMount(item.SourcePath); mountErr != nil {
			_ = store.UpdateItem(runID, item.ID, "held", "mount changed or became unavailable during decode", mountErr.Error())
			failures = append(failures, fmt.Sprintf("%s: mount changed or became unavailable during decode: %v", item.Title, mountErr))
			continue
		}
		after, statErr := os.Lstat(item.SourcePath)
		if afterErr := validateIntegrityAfter(item, before, after, statErr); afterErr != nil {
			_ = store.UpdateItem(runID, item.ID, "held", afterErr.Error(), "")
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, afterErr.Error()))
			continue
		}
		if verifyErr != nil {
			message := verifyErr.Error()
			_ = store.UpdateItem(runID, item.ID, "failed", "Full decode failed", message)
			failures = append(failures, fmt.Sprintf("%s: %s", item.Title, message))
			continue
		}
		reason := "Full video decode passed"
		_ = store.UpdateItem(runID, item.ID, "verified", reason, "")
	}
	return failures
}

func (d *Domain) runMediaOpsHnimeSort(ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string) {
	snapshot, err := store.SnapshotForRun(runID)
	if err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "planning", "Could not inspect durable Hnime queue", err.Error())
		return
	}
	if snapshot.Run.Total == 0 {
		if err := store.UpdateRun(runID, mediaops.Run{
			Status: "running", Phase: "planning", Activity: "Checking mounts and planning completed HCollection torrents",
		}); err != nil {
			d.finishMediaOpsRun(store, runID, "failed", "planning", "Could not persist Hnime planning state", err.Error())
			return
		}
		items, planErr := workflow.PlanHnime(ctx, func(line string) {
			line = strings.TrimSpace(line)
			if line != "" {
				_ = store.UpdateRunActivity(runID, mediaops.Run{Status: "running", Phase: "planning", Activity: line})
			}
		})
		if planErr != nil {
			d.finishMediaOpsRun(store, runID, "failed", "planning", "Hnime plan failed before any qB or media changes", planErr.Error())
			return
		}
		if len(items) == 0 {
			d.finishMediaOpsRun(store, runID, "completed", "completed", "No eligible completed HCollection torrents were found", "")
			return
		}
		if err := store.UpsertPlan(mediaops.Run{
			ID: runID, Task: mediaOpsHnimeTask, QueueName: mediaOpsSortQueue, Priority: 5,
			Status: "running", Phase: "pipeline", Activity: fmt.Sprintf("Persisting %d HCollection torrent manifests", len(items)),
		}, items); err != nil {
			d.finishMediaOpsRun(store, runID, "failed", "planning", "Could not persist exact Hnime manifests", err.Error())
			return
		}
	}

	items, err := store.PendingItems(runID)
	if err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "applying", "Could not load durable Hnime items", err.Error())
		return
	}
	if replanned, err := d.completeRequestedHnimeReplan(store, runID); err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "replanned", "Could not safely replace the Hnime plan", err.Error())
		return
	} else if replanned {
		return
	}
	sort.SliceStable(items, func(left, right int) bool {
		if items[left].SizeBytes != items[right].SizeBytes {
			return items[left].SizeBytes < items[right].SizeBytes
		}
		return strings.ToLower(items[left].Title) < strings.ToLower(items[right].Title)
	})
	var failures []string
	moved := 0
	for index, item := range items {
		if err := waitMediaOpsResume(ctx, store, mediaOpsSortQueue); err != nil {
			failures = append(failures, err.Error())
			break
		}
		if replanned, err := d.completeRequestedHnimeReplan(store, runID); err != nil {
			d.finishMediaOpsRun(store, runID, "failed", "replanned", "Could not safely replace the Hnime plan", err.Error())
			return
		} else if replanned {
			return
		}
		if err := ctx.Err(); err != nil {
			_ = store.UpdateItem(runID, item.ID, "pending", "", "")
			failures = append(failures, "Hnime run stopped and will resume: "+err.Error())
			for _, remaining := range items[index+1:] {
				_ = store.UpdateItem(runID, remaining.ID, "pending", "", "")
			}
			break
		}
		if err := store.UpdateItem(runID, item.ID, "running", "", ""); err != nil {
			failures = append(failures, fmt.Sprintf("%s: could not persist running state: %v", item.Title, err))
			continue
		}
		_ = store.UpdateRun(runID, mediaops.Run{
			Status: "running", Phase: "applying", CurrentItem: item.Title,
			Activity: fmt.Sprintf("Hnime item %d/%d; %.2f MiB", index+1, len(items), float64(item.SizeBytes)/(1024*1024)),
		})
		progressErr := store.UpdateItemProgress(runID, item.ID, "Applying exact qB manifest; move before optional detach", 0, 0)
		if progressErr != nil {
			_ = store.UpdateItem(runID, item.ID, "failed", "Could not persist Hnime apply progress", progressErr.Error())
			failures = append(failures, fmt.Sprintf("%s: progress persistence failed: %v", item.Title, progressErr))
			continue
		}
		result, applyErr := workflow.ApplyHnimeItem(ctx, item.Payload, func(line string) {
			line = strings.TrimSpace(line)
			if line == "" || progressErr != nil {
				return
			}
			mediaSeconds, speedX := mediaOpsFFmpegProgress(line)
			progressErr = store.UpdateItemProgress(runID, item.ID, line, mediaSeconds, speedX)
		})
		if progressErr != nil {
			applyErr = errors.Join(applyErr, fmt.Errorf("persist Hnime progress: %w", progressErr))
		}
		if applyErr == nil {
			var payload struct {
				Hash            string `json:"qbt_hash"`
				DetachAfterMove bool   `json:"detach_after_move"`
			}
			if err := json.Unmarshal(item.Payload, &payload); err != nil {
				applyErr = fmt.Errorf("decode Hnime apply preconditions: %w", err)
			} else if !mediaOpsHnimeHash.MatchString(payload.Hash) || !strings.EqualFold(result.Hash, payload.Hash) || filepath.Clean(result.SourcePath) != filepath.Clean(item.SourcePath) || filepath.Clean(result.DestinationScope) != filepath.Clean(item.DestinationScope) {
				applyErr = errors.New("Hnime apply receipt does not match the persisted exact hash and paths")
			} else if payload.DetachAfterMove != result.QBTRemoved {
				applyErr = errors.New("Hnime qB removal receipt does not match the persisted detach policy")
			}
		}
		if applyErr != nil {
			_ = store.UpdateItem(runID, item.ID, "failed", "Hnime item was not recorded as complete", applyErr.Error())
			failures = append(failures, fmt.Sprintf("%s: %v", item.Title, applyErr))
			continue
		}
		if result.Changed {
			if err := store.RecordMoveScoped(runID, item.ID, item.SourcePath, item.DestinationPath, item.DestinationScope); err != nil {
				_ = store.UpdateItem(runID, item.ID, "failed", "Verified Hnime move could not be recorded for ClickHouse sync", err.Error())
				failures = append(failures, fmt.Sprintf("%s: could not record path receipt: %v", item.Title, err))
				continue
			}
			moved++
		} else {
			reason := result.Detail
			if reason == "" {
				reason = "Destination manifest already verified; qB record policy applied"
			}
			if err := store.UpdateItem(runID, item.ID, "verified", reason, ""); err != nil {
				failures = append(failures, fmt.Sprintf("%s: could not record verified Hnime state: %v", item.Title, err))
				continue
			}
		}
	}
	if replanned, err := d.completeRequestedHnimeReplan(store, runID); err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "replanned", "Could not safely replace the Hnime plan", err.Error())
		return
	} else if replanned {
		return
	}

	if moved > 0 {
		if _, err := d.StartMediaOpsIndexSync(); err != nil {
			failures = append(failures, "could not enqueue ClickHouse path refresh: "+err.Error())
		}
	}
	snapshot, err = store.SnapshotForRun(runID)
	if err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "completed", "Could not summarize Hnime queue", err.Error())
		return
	}
	status := "completed"
	if snapshot.Run.Pending > 0 || snapshot.Run.Running > 0 || snapshot.Run.Held > 0 || snapshot.Run.Failed > 0 || len(failures) > 0 {
		status = "partial"
	}
	d.finishMediaOpsRun(store, runID, status, "completed", fmt.Sprintf(
		"Hnime organization finished: %d moved, %d verified, %d held, %d failed", snapshot.Run.Moved, snapshot.Run.Verified, snapshot.Run.Held, snapshot.Run.Failed,
	), strings.Join(uniqueStrings(failures), "; "))
}

func (d *Domain) completeRequestedHnimeReplan(store *mediaops.Store, runID string) (bool, error) {
	requested, err := store.HnimeReplanRequested(runID)
	if err != nil || !requested {
		return false, err
	}
	nextRunID, err := newMediaOpsRunID("hnime-sort")
	if err != nil {
		return false, err
	}
	completed, superseded, err := store.CompleteHnimeReplan(runID, nextRunID)
	if err != nil || !completed {
		return completed, err
	}
	log.Printf("media-ops Hnime replan: run=%s superseded=%d next=%s", runID, superseded, nextRunID)
	if _, err := d.StartMediaOpsIndexSync(); err != nil {
		log.Printf("media-ops Hnime replan: ClickHouse sync enqueue for prior receipts: %v", err)
	}
	return true, nil
}

func mediaOpsFFmpegProgress(line string) (float64, float64) {
	var mediaSeconds, speedX float64
	for _, field := range strings.Fields(line) {
		if value, ok := strings.CutPrefix(field, "time="); ok {
			value = strings.TrimSuffix(value, "s")
			mediaSeconds, _ = strconv.ParseFloat(value, 64)
		}
		if value, ok := strings.CutPrefix(field, "speed="); ok {
			value = strings.TrimSuffix(value, "x")
			speedX, _ = strconv.ParseFloat(value, 64)
		}
	}
	return mediaSeconds, speedX
}

func (d *Domain) checkIntegrityItemIdentity(item mediaops.PlanItem) (os.FileInfo, error) {
	path := filepath.Clean(strings.TrimSpace(item.SourcePath))
	if !filepath.IsAbs(path) || path == string(filepath.Separator) {
		return nil, errors.New("indexed video path is not a non-root absolute path")
	}
	if _, ok := d.mediaIndexRootFor(path); !ok {
		return nil, errors.New("indexed video path is outside configured media roots")
	}
	if err := d.checkIntegrityMount(path); err != nil {
		return nil, fmt.Errorf("media mount preflight: %w", err)
	}
	info, err := os.Lstat(path)
	if err != nil {
		return nil, fmt.Errorf("indexed video is unavailable; held without inferring deletion: %w", err)
	}
	if !info.Mode().IsRegular() || info.Mode()&os.ModeSymlink != 0 {
		return nil, errors.New("indexed video is not a regular non-symlink file")
	}
	if !isIndexedIdentity(info, item) {
		return nil, errors.New("indexed video size or modification time changed; refresh inventory before retrying")
	}
	return info, nil
}

func (d *Domain) checkIntegrityMount(path string) error {
	_, err := d.CheckMediaMounts([]string{path}, false)
	return err
}

func isIndexedIdentity(info os.FileInfo, item mediaops.PlanItem) bool {
	if info == nil || !info.Mode().IsRegular() || info.Size() != item.SizeBytes {
		return false
	}
	return item.FileModifiedAt <= 0 || info.ModTime().UnixMilli() == item.FileModifiedAt
}

func validateIntegrityAfter(item mediaops.PlanItem, before, after os.FileInfo, statErr error) error {
	if statErr != nil {
		return fmt.Errorf("video disappeared after decode; held without changing inventory: %w", statErr)
	}
	if before == nil || after == nil || !isIndexedIdentity(after, item) || !os.SameFile(before, after) || before.ModTime() != after.ModTime() {
		return errors.New("video identity changed during decode; result not recorded as verified")
	}
	return nil
}

func (d *Domain) enqueueMediaOpsSync(store *mediaops.Store, pending int) (mediaops.Run, bool, error) {
	runID, err := newMediaOpsRunID("index-sync")
	if err != nil {
		return mediaops.Run{}, false, err
	}
	return store.EnqueueRunUnique(mediaops.Run{
		ID: runID, Task: mediaOpsSyncTask, QueueName: mediaOpsSyncQueue, Priority: 10,
		Activity: fmt.Sprintf("Waiting to index %d recorded path changes", pending),
	})
}

func (d *Domain) runMediaOpsSort(ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string) {
	var activityMu sync.Mutex
	current := ""
	currentPhase := ""
	activity := func(phase string, items []mediaops.PlanItem, line string) {
		line = strings.TrimSpace(line)
		if line == "" {
			return
		}
		if len(line) > 600 {
			line = line[:600]
		}
		activityMu.Lock()
		defer activityMu.Unlock()
		if phase == "planning" && currentPhase != "planning" {
			return
		}
		if phase != "planning" {
			currentPhase = phase
		}
		if len(items) == 1 && (phase == "applying" || phase == "verifying") {
			current = items[0].Title
		}
		// A verification log may include the old source after the move receipt
		// is committed. Only the apply lifecycle can change the item state.
		_ = store.UpdateRunActivity(runID, mediaops.Run{
			Status: "running", Phase: phase, CurrentItem: current,
			Activity: line,
		})
	}

	attempted := map[string]mediaops.PlanItem{}
	deferred := map[string]mediaops.PlanItem{}
	attempts := map[string]int{}
	var runErrors []string
	for pass := 1; ; pass++ {
		if err := waitMediaOpsResume(ctx, store, mediaOpsSortQueue); err != nil {
			runErrors = append(runErrors, err.Error())
			break
		}
		paused, revision, err := store.QueueControl(mediaOpsSortQueue)
		if err != nil {
			runErrors = append(runErrors, err.Error())
			break
		}
		if paused {
			continue
		}
		passActions := 0
		passRetries := 0
		_ = store.UpdateRun(runID, mediaops.Run{
			Status: "running", Phase: "planning",
			Activity: fmt.Sprintf("Planning completed qBittorrent titles (pass %d)", pass),
		})
		activityMu.Lock()
		currentPhase, current = "planning", ""
		activityMu.Unlock()
		// A hold is not an apply attempt. Skip unchanged groups during sibling
		// passes, then re-read their evidence once the ready work drains.
		skippedHolds := len(deferred) > 0
		exclusions := maps.Clone(attempted)
		maps.Copy(exclusions, deferred)
		siblingsPending := false
		planErr := workflow.AfterAttempts(exclusions).PlanGroupsBuffered(ctx, func(line string) { activity("planning", nil, line) }, func(group []mediaops.PlanItem) error {
			guardPlanItems(group)
			sort.SliceStable(group, func(left, right int) bool {
				if group[left].State != group[right].State {
					return group[left].State == "pending"
				}
				if group[left].SizeBytes != group[right].SizeBytes {
					return group[left].SizeBytes < group[right].SizeBytes
				}
				return group[left].ID < group[right].ID
			})
			if err := store.UpsertPlan(mediaops.Run{
				ID: runID, Task: "completed-qbt-sort", Status: "running", Phase: "pipeline",
				Activity: fmt.Sprintf("Queued %d items from title group %q", len(group), firstPlanTitle(group)),
			}, group); err != nil {
				return fmt.Errorf("persist streamed title group: %w", err)
			}
			for i, item := range group {
				if item.State == "held" {
					deferred[item.ID] = item
				} else {
					delete(deferred, item.ID)
				}
				if prior, ok := attempted[item.ID]; ok {
					_ = store.UpdateItem(runID, item.ID, prior.State, prior.Reason, prior.Error)
					continue
				}
				if item.State != "pending" {
					continue
				}
				// Drain the planner without applying stale paths, even if the user
				// resumed while the previous operation was still finishing.
				paused, currentRevision, err := store.QueueControl(mediaOpsSortQueue)
				if err != nil {
					return err
				}
				if paused || currentRevision != revision {
					passRetries++
					break
				}
				activity("applying", []mediaops.PlanItem{item}, "Starting selected qBittorrent action")
				processed, changed, retryable, itemErr := d.applyMediaOpsSortItem(ctx, workflow, store, runID, item, activity)
				attempts[item.ID]++
				if changed {
					passActions++
				}
				if retryable && attempts[item.ID] < 2 {
					passRetries++
					continue
				}
				attempted[item.ID] = processed
				if itemErr != "" {
					runErrors = append(runErrors, itemErr)
				}
				// A move or merge can invalidate every sibling's destination or
				// keeper. Continue independent groups; passActions already ensures
				// a fresh streaming plan before any remaining sibling is applied.
				if changed {
					for _, sibling := range group[i+1:] {
						if _, done := attempted[sibling.ID]; done {
							continue
						}
						// A removed intermediate keeper can release a playback hold.
						// Refresh its group before draining unrelated held titles.
						if sibling.State == "pending" || (sibling.State == "held" &&
							strings.Contains(sibling.Reason, "duplicate awaiting cached playback evidence")) {
							delete(deferred, sibling.ID)
							siblingsPending = true
						}
					}
					break
				}
			}
			return nil
		})
		if planErr != nil {
			runErrors = append(runErrors, planErr.Error())
			break
		}
		if !siblingsPending {
			clear(deferred)
		}
		if passActions == 0 && passRetries == 0 && !skippedHolds {
			break
		}
	}

	lastError := strings.Join(uniqueStrings(runErrors), "; ")
	snapshot, snapshotErr := store.Snapshot()
	if snapshotErr != nil {
		d.finishMediaOpsRun(store, runID, "failed", "completed", "Could not summarize sorter run", snapshotErr.Error())
		return
	}
	status := "completed"
	if snapshot.Run.Pending > 0 || snapshot.Run.Running > 0 || snapshot.Run.Held > 0 || snapshot.Run.Failed > 0 || lastError != "" {
		status = "partial"
	}
	d.finishMediaOpsRun(store, runID, status, "completed", fmt.Sprintf("Sort pass finished: %d moved, %d deleted, %d verified, %d held, %d failed", snapshot.Run.Moved, snapshot.Run.Deleted, snapshot.Run.Verified, snapshot.Run.Held, snapshot.Run.Failed), lastError)
	_, _ = d.StartMediaOpsIndexSync()
}

func (d *Domain) applyMediaOpsSortItem(
	ctx context.Context, workflow mediaops.Workflow, store *mediaops.Store, runID string,
	item mediaops.PlanItem, activity func(string, []mediaops.PlanItem, string),
) (mediaops.PlanItem, bool, bool, string) {
	if err := store.UpdateRun(runID, mediaops.Run{
		Status: "running", Phase: "applying", CurrentItem: item.Title,
		Activity: fmt.Sprintf("Applying completed qBittorrent item %q", item.Title),
	}); err != nil {
		item.State, item.Error = "failed", err.Error()
		_ = store.UpdateItem(runID, item.ID, item.State, "", err.Error())
		return item, false, false, err.Error()
	}
	if err := store.UpdateItem(runID, item.ID, "running", "", ""); err != nil {
		item.State, item.Error = "failed", err.Error()
		return item, false, false, err.Error()
	}

	results, applyErr := workflow.ApplySelected(ctx, []string{item.ID}, func(line string) {
		if strings.HasPrefix(line, "FULL DECODE PROGRESS ") {
			seconds, speed := mediaOpsFFmpegProgress(line)
			_ = store.UpdateItemProgress(runID, item.ID, line, seconds, speed)
		} else if strings.HasPrefix(line, "QB MOVE PROGRESS ") || strings.Contains(line, "qB move ") || strings.Contains(line, "qB batch move ") {
			_ = store.UpdateItemProgress(runID, item.ID, line, 0, 0)
		}
		activity("applying", []mediaops.PlanItem{item}, line)
	})
	result, found := selectedResult(results, item.ID)
	if !found {
		message := "No apply receipt was written for this selected hash"
		if applyErr != nil {
			message = applyErr.Error()
		}
		item.State, item.Error = "failed", message
		_ = store.UpdateItem(runID, item.ID, item.State, "", message)
		return item, false, false, message
	}

	state, reason := applyResultState(result), result.Detail
	var receiptErr error
	switch state {
	case "detached":
		// Keep the item running until the selected verifier confirms the keeper.
	case "moved":
		receiptErr = store.RecordMoveScoped(runID, item.ID, item.SourcePath, item.DestinationPath, item.DestinationScope)
	case "deleted":
		if result.Result == "deleted_qbt_duplicate_and_merged" {
			receiptErr = store.RecordDeleteAndPathChanges(runID, item.ID, item.SourcePath, item.PathChanges)
		} else {
			receiptErr = store.RecordDelete(runID, item.ID, item.SourcePath)
		}
	default:
		receiptErr = store.UpdateItem(runID, item.ID, state, reason, "")
	}
	if receiptErr != nil {
		state, reason = "failed", "Could not persist operation receipt"
		_ = store.UpdateItem(runID, item.ID, state, reason, receiptErr.Error())
	} else if (state == "moved" || state == "deleted") && reason != "" {
		_ = store.UpdateItem(runID, item.ID, state, reason, "")
	}
	item.State, item.Reason = state, reason
	pathChanged := state == "moved" || state == "deleted"
	changed := pathChanged || state == "detached"
	var errorsFound []string
	if receiptErr != nil {
		errorsFound = append(errorsFound, receiptErr.Error())
	}
	if applyErr != nil {
		errorsFound = append(errorsFound, applyErr.Error())
	}
	if result.Result == "error" && !sorterGuardHold(reason) {
		errorsFound = append(errorsFound, reason)
	}
	if pathChanged {
		if _, syncErr := d.StartMediaOpsIndexSync(); syncErr != nil {
			errorsFound = append(errorsFound, "could not queue ClickHouse path sync: "+syncErr.Error())
		}
	}
	if changed {
		var verifyFailure, verifyPass bool
		verifyErr := workflow.VerifySelected(ctx, []string{item.ID}, func(line string) {
			activity("verifying", []mediaops.PlanItem{item}, line)
			if line == "verify PASS "+item.Title {
				verifyPass = true
			}
			if strings.HasPrefix(line, "verify FAIL ") {
				verifyFailure = true
			}
		})
		if state == "detached" && verifyErr == nil && !verifyFailure {
			switch {
			case applyErr != nil:
				verifyErr = applyErr
			case !verifyPass:
				verifyErr = errors.New("missing retained-file verification receipt")
			default:
				verifyErr = store.RecordVerifiedDetach(runID, item.ID, reason)
				if verifyErr == nil {
					item.State = "verified"
					d.startMediaFollowUps(store)
				}
			}
		}
		if verifyErr != nil || verifyFailure {
			if verifyErr == nil {
				verifyErr = errors.New("selected post-apply verification failed")
			}
			item.State, item.Error, item.Reason = "failed", "Selected post-apply verification failed", verifyErr.Error()
			_ = store.UpdateItem(runID, item.ID, item.State, item.Reason, item.Error)
			errorsFound = append(errorsFound, verifyErr.Error())
		}
	}
	if state == "failed" && mediaOpsStalePlanFailure(reason) {
		return item, changed, true, strings.Join(uniqueStrings(errorsFound), "; ")
	}
	return item, changed, false, strings.Join(uniqueStrings(errorsFound), "; ")
}

func mediaOpsStalePlanFailure(reason string) bool {
	for _, hint := range []string{
		"source changed since plan", "source size changed since plan",
		"destination is occupied", "planned merge source is qB-managed at apply time",
		"source content is missing or unresolved at apply time", "torrent is no longer complete",
		"qB batch member layout changed since the plan",
	} {
		if strings.Contains(strings.ToLower(reason), strings.ToLower(hint)) {
			return true
		}
	}
	return false
}

func firstPlanTitle(items []mediaops.PlanItem) string {
	for _, item := range items {
		if strings.TrimSpace(item.Title) != "" {
			return item.Title
		}
	}
	return "unknown title"
}

func nextPendingMediaOpsBatch(items []mediaops.PlanItem) []mediaops.PlanItem {
	for _, item := range items {
		if item.State == "pending" {
			return []mediaops.PlanItem{item}
		}
	}
	return nil
}

func guardPlanItems(items []mediaops.PlanItem) {
	for index := range items {
		item := &items[index]
		if item.State != "pending" {
			continue
		}
		if reason := conflictingCleanupEpisodeIdentity(*item); reason != "" {
			item.State = "held"
			item.Reason = strings.TrimSpace(item.Reason + "; " + reason)
		}
	}
}

func conflictingCleanupEpisodeIdentity(item mediaops.PlanItem) string {
	if item.MergeCount > 0 || item.Action == "merge_qbt_batch" {
		return ""
	}
	sourceIDs := episodeIDSet(filepath.Base(item.SourcePath))
	if len(sourceIDs) == 0 {
		return ""
	}
	for _, cleanupPath := range item.CleanupPaths {
		cleanupIDs := episodeIDSet(filepath.Base(cleanupPath))
		if len(cleanupIDs) == 0 || sameEpisodeIDs(sourceIDs, cleanupIDs) {
			continue
		}
		return fmt.Sprintf("safety hold: cleanup candidate episode identity %s conflicts with source %s", joinEpisodeIDs(cleanupIDs), joinEpisodeIDs(sourceIDs))
	}
	return ""
}

func episodeIDSet(value string) map[string]bool {
	ids := map[string]bool{}
	for _, id := range mediaEpisodeIDs.FindAllString(value, -1) {
		ids[strings.ToUpper(id)] = true
	}
	return ids
}

func sameEpisodeIDs(left, right map[string]bool) bool {
	if len(left) != len(right) {
		return false
	}
	for id := range left {
		if !right[id] {
			return false
		}
	}
	return true
}

func joinEpisodeIDs(ids map[string]bool) string {
	values := make([]string, 0, len(ids))
	for id := range ids {
		values = append(values, id)
	}
	sort.Strings(values)
	return strings.Join(values, ",")
}

func selectedResult(results []mediaops.ApplyResult, hash string) (mediaops.ApplyResult, bool) {
	for _, result := range results {
		if result.ID == hash {
			return result, true
		}
	}
	return mediaops.ApplyResult{}, false
}

func applyResultState(result mediaops.ApplyResult) string {
	switch result.Result {
	case "removed_qbt_record_retained_file":
		return "detached"
	case "moved_and_qbt_removed", "merged_qbt_collision", "merged_qbt_batch_and_qbt_removed":
		return "moved"
	case "deleted_qbt_and_file", "deleted_qbt_batch_duplicate", "deleted_qbt_duplicate_and_merged":
		return "deleted"
	case "already_absent":
		return "held"
	case "error":
		if sorterGuardHold(result.Detail) {
			return "held"
		}
	}
	return "failed"
}

func uniqueStrings(values []string) []string {
	seen := map[string]bool{}
	unique := make([]string, 0, len(values))
	for _, value := range values {
		value = strings.TrimSpace(value)
		if value != "" && !seen[value] {
			seen[value] = true
			unique = append(unique, value)
		}
	}
	return unique
}

func sorterGuardHold(detail string) bool {
	lower := strings.ToLower(detail)
	for _, phrase := range []string{
		"no longer complete", "source content is missing", "source changed since plan", "source size changed",
		"destination filename exists", "keeper is missing or changed", "collision", "duplicate retained",
	} {
		if strings.Contains(lower, phrase) {
			return true
		}
	}
	return false
}

func (d *Domain) finishMediaOpsRun(store *mediaops.Store, runID, status, phase, activity, lastError string) {
	_ = store.UpdateRun(runID, mediaops.Run{Status: status, Phase: phase, Activity: activity, LastError: lastError})
}
