package domain

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"log"
	"path/filepath"
	"regexp"
	"sort"
	"strings"

	"indexer/mediaops"
)

var ErrMediaOpsRunActive = errors.New("a media sort run is already active")

var mediaEpisodeIDs = regexp.MustCompile(`(?i)S[0-9]{1,2}E[0-9]{1,3}`)

const (
	mediaOpsSortQueue = "qbt-sort"
	mediaOpsSyncQueue = "index-sync"
	mediaOpsSortTask  = "completed-qbt-sort"
	mediaOpsSyncTask  = "clickhouse-path-sync"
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
	d.startMediaOpsQueueWorker(mediaOpsSortQueue)
	pending, err := store.PendingSyncCount()
	if err != nil {
		return err
	}
	if pending > 0 {
		_, err = d.StartMediaOpsIndexSync()
	}
	return err
}

func newMediaOpsRunID(prefix string) (string, error) {
	var entropy [12]byte
	if _, err := rand.Read(entropy[:]); err != nil {
		return "", err
	}
	return prefix + "-" + hex.EncodeToString(entropy[:]), nil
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

		switch {
		case queueName == mediaOpsSortQueue && run.Task == mediaOpsSortTask:
			d.runMediaOpsSort(ctx, workflow, store, run.ID)
		case queueName == mediaOpsSyncQueue && run.Task == mediaOpsSyncTask:
			retryCompletedSync = d.runMediaOpsIndexSync(store, run.ID) == "completed"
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
	activity := func(phase string, items []mediaops.PlanItem, line string) {
		line = strings.TrimSpace(line)
		if line == "" {
			return
		}
		if len(line) > 600 {
			line = line[:600]
		}
		current := ""
		for _, item := range items {
			if item.SourcePath != "" && strings.Contains(line, item.SourcePath) {
				current = item.Title
				_ = store.UpdateItem(runID, item.ID, "running", "", "")
				break
			}
			if strings.HasPrefix(line, "verify ") && strings.HasSuffix(line, item.Title) {
				current = item.Title
			}
		}
		previous, _ := store.Snapshot()
		if current == "" && previous.Run.Phase == phase {
			current = previous.Run.CurrentItem
		}
		_ = store.UpdateRun(runID, mediaops.Run{
			Status: "running", Phase: phase, CurrentItem: current,
			Activity: line, LastError: previous.Run.LastError,
		})
	}

	items, err := workflow.Plan(ctx, func(line string) { activity("planning", nil, line) })
	if err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "planning", "Sorter plan failed", err.Error())
		return
	}
	guardPlanItems(items)
	if err := store.UpsertPlan(mediaops.Run{
		ID: runID, Task: "completed-qbt-sort", Status: "running", Phase: "applying",
		Activity: fmt.Sprintf("Plan loaded: %d completed qBittorrent entries", len(items)),
	}, items); err != nil {
		d.finishMediaOpsRun(store, runID, "failed", "planning", "Could not persist sorter plan", err.Error())
		return
	}
	attempted := map[string]mediaops.PlanItem{}
	var runErrors []string
	for {
		batch := nextPendingMediaOpsBatch(items)
		hashes := make([]string, 0)
		for _, item := range batch {
			hashes = append(hashes, item.ID)
		}
		if len(batch) == 0 {
			break
		}
		_ = store.UpdateRun(runID, mediaops.Run{Status: "running", Phase: "applying", CurrentItem: batch[0].Title, Activity: fmt.Sprintf("Applying %d safety-approved qBittorrent hashes", len(batch))})
		for _, item := range batch {
			_ = store.UpdateItem(runID, item.ID, "running", "", "")
		}
		results, applyErr := workflow.ApplySelected(ctx, hashes, func(line string) { activity("applying", items, line) })
		resultByID := make(map[string]mediaops.ApplyResult, len(results))
		for _, result := range results {
			resultByID[result.ID] = result
		}
		verifyHashes := make([]string, 0)
		verifyTitles := make(map[string][]string)
		for _, item := range batch {
			result, found := resultByID[item.ID]
			if !found {
				message := "No apply receipt was written for this selected hash"
				if applyErr != nil {
					message = applyErr.Error()
				}
				item.State, item.Error = "failed", message
				_ = store.UpdateItem(runID, item.ID, item.State, "", message)
				runErrors = append(runErrors, message)
				attempted[item.ID] = item
				continue
			}
			state, reason := applyResultState(result), result.Detail
			var receiptErr error
			switch state {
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
				runErrors = append(runErrors, receiptErr.Error())
			} else if (state == "moved" || state == "deleted") && reason != "" {
				_ = store.UpdateItem(runID, item.ID, state, reason, "")
			}
			if state == "moved" || state == "deleted" {
				verifyHashes = append(verifyHashes, item.ID)
				verifyTitles[item.Title] = append(verifyTitles[item.Title], item.ID)
			}
			if result.Result == "error" && !sorterGuardHold(reason) {
				runErrors = append(runErrors, reason)
			}
			item.State, item.Reason = state, reason
			attempted[item.ID] = item
		}
		if applyErr != nil {
			runErrors = append(runErrors, applyErr.Error())
		}
		if len(verifyHashes) > 0 {
			if _, syncErr := d.StartMediaOpsIndexSync(); syncErr != nil {
				runErrors = append(runErrors, "could not queue ClickHouse path sync: "+syncErr.Error())
			}
		}
		if len(verifyHashes) > 0 {
			verifyFailures := map[string]bool{}
			verifyErr := workflow.VerifySelected(ctx, verifyHashes, func(line string) {
				activity("verifying", items, line)
				if strings.HasPrefix(line, "verify FAIL ") {
					verifyFailures[strings.TrimPrefix(line, "verify FAIL ")] = true
				}
			})
			if verifyErr != nil {
				runErrors = append(runErrors, verifyErr.Error())
				if len(verifyFailures) == 0 {
					for _, hash := range verifyHashes {
						verifyFailures[attempted[hash].Title] = true
					}
				}
				for title := range verifyFailures {
					for _, hash := range verifyTitles[title] {
						prior := attempted[hash]
						prior.State, prior.Error = "failed", "Selected post-apply verification failed"
						prior.Reason = verifyErr.Error()
						attempted[hash] = prior
						_ = store.UpdateItem(runID, hash, prior.State, prior.Reason, verifyErr.Error())
					}
				}
			}
		}

		_ = store.UpdateRun(runID, mediaops.Run{Status: "running", Phase: "planning", CurrentItem: "", Activity: "Refreshing qBittorrent plan for new completions"})
		refreshed, planErr := workflow.Plan(ctx, func(line string) { activity("planning", nil, line) })
		if planErr != nil {
			runErrors = append(runErrors, planErr.Error())
			break
		}
		guardPlanItems(refreshed)
		present := make(map[string]bool, len(refreshed))
		for index := range refreshed {
			item := &refreshed[index]
			present[item.ID] = true
			if prior, ok := attempted[item.ID]; ok {
				item.State, item.Reason, item.Error = prior.State, prior.Reason, prior.Error
			}
		}
		for _, prior := range items {
			if prior.State != "pending" || present[prior.ID] {
				continue
			}
			if _, wasAttempted := attempted[prior.ID]; wasAttempted {
				continue
			}
			prior.State = "held"
			prior.Reason = "safety hold: hash disappeared from refreshed plan before apply; verify current qBittorrent state"
			attempted[prior.ID] = prior
			_ = store.UpdateItem(runID, prior.ID, prior.State, prior.Reason, "")
		}
		items = refreshed
		if err := store.UpsertPlan(mediaops.Run{ID: runID, Task: "completed-qbt-sort", Status: "running", Phase: "planning", Activity: fmt.Sprintf("Refreshed plan: %d completed qBittorrent entries", len(items))}, items); err != nil {
			runErrors = append(runErrors, err.Error())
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
	d.finishMediaOpsRun(store, runID, status, "completed", fmt.Sprintf("Sort pass finished: %d moved, %d deleted, %d held, %d failed", snapshot.Run.Moved, snapshot.Run.Deleted, snapshot.Run.Held, snapshot.Run.Failed), lastError)
	_, _ = d.StartMediaOpsIndexSync()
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
	if item.MergeCount > 0 {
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
