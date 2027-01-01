package domain

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"indexer/mediaops"
	"indexer/model"
)

var ErrMediaLibraryIndexRebuilding = errors.New("media library index is rebuilding")

func (d *Domain) MediaLibrarySnapshot(roots []string) ([]model.LibraryIndexEntry, error) {
	return d.mediaLibrarySnapshot(roots, nil, false)
}

func (d *Domain) MediaLibrarySnapshotForTitleHints(roots, titleHints []string) ([]model.LibraryIndexEntry, error) {
	return d.mediaLibrarySnapshot(roots, titleHints, true)
}

func (d *Domain) mediaLibrarySnapshot(roots, titleHints []string, titleScoped bool) ([]model.LibraryIndexEntry, error) {
	if titleScoped {
		if len(titleHints) > model.MaxLibrarySnapshotTitleHints {
			return nil, fmt.Errorf("provide no more than %d library title hints", model.MaxLibrarySnapshotTitleHints)
		}
		for _, hint := range titleHints {
			if len(hint) > model.MaxLibrarySnapshotTitleHintBytes {
				return nil, fmt.Errorf("library title hint exceeds %d bytes", model.MaxLibrarySnapshotTitleHintBytes)
			}
		}
	}
	if _, err := d.CheckMediaMounts(roots, false); err != nil {
		return nil, fmt.Errorf("media mount preflight: %w", err)
	}
	if d.Status().Running {
		return nil, ErrMediaLibraryIndexRebuilding
	}
	if d.Store == nil {
		return nil, fmt.Errorf("index store unavailable")
	}
	key := mediaLibrarySnapshotKey(roots, d.Cfg.MoviesExts)
	if titleScoped {
		key += "\x02titleHints\x00" + strings.Join(model.NormalizeLibraryTitleHints(titleHints), "\x00")
	}
	d.mediaLibrarySnapshotMu.Lock()
	defer d.mediaLibrarySnapshotMu.Unlock()
	if d.mediaLibrarySnapshotKey == key && d.mediaLibrarySnapshotRows != nil && time.Since(d.mediaLibrarySnapshotAt) < 30*time.Second {
		return append([]model.LibraryIndexEntry(nil), d.mediaLibrarySnapshotRows...), nil
	}
	var entries []model.LibraryIndexEntry
	var err error
	if titleScoped {
		entries, err = d.Store.LibrarySnapshotByTitleHints(roots, d.Cfg.MoviesExts, titleHints)
	} else {
		entries, err = d.Store.LibrarySnapshot(roots, d.Cfg.MoviesExts)
	}
	if err != nil {
		return nil, err
	}
	d.mediaLibrarySnapshotKey = key
	d.mediaLibrarySnapshotRows = append([]model.LibraryIndexEntry(nil), entries...)
	d.mediaLibrarySnapshotAt = time.Now()
	return entries, nil
}

func (d *Domain) MediaSortManualTitleAliases() (string, error) {
	if d.Store == nil {
		return "", fmt.Errorf("index store unavailable")
	}
	return d.Store.MediaTextArtifactBySuffix("/data/media-sort/asnew_title_alias_manual.tsv")
}

func mediaLibrarySnapshotKey(roots, extensions []string) string {
	cleanRoots := make([]string, 0, len(roots))
	for _, root := range roots {
		root = filepath.Clean(strings.TrimSpace(root))
		if root != "." && root != "" {
			cleanRoots = append(cleanRoots, root)
		}
	}
	sort.Strings(cleanRoots)
	cleanExtensions := make([]string, 0, len(extensions))
	for _, extension := range extensions {
		extension = strings.ToLower(strings.TrimSpace(extension))
		if extension != "" {
			cleanExtensions = append(cleanExtensions, strings.TrimPrefix(extension, "."))
		}
	}
	sort.Strings(cleanExtensions)
	return strings.Join(cleanRoots, "\x00") + "\x01" + strings.Join(cleanExtensions, "\x00")
}

func (d *Domain) invalidateMediaLibrarySnapshot() {
	d.mediaLibrarySnapshotMu.Lock()
	d.mediaLibrarySnapshotKey = ""
	d.mediaLibrarySnapshotRows = nil
	d.mediaLibrarySnapshotAt = time.Time{}
	d.mediaLibrarySnapshotMu.Unlock()
}

func (d *Domain) mediaOpsStore() (*mediaops.Store, error) {
	d.mediaOpsMu.Lock()
	defer d.mediaOpsMu.Unlock()
	if d.mediaOps != nil {
		return d.mediaOps, nil
	}
	store, err := mediaops.Open(d.Cfg.MediaOpsDB)
	if err != nil {
		return nil, err
	}
	d.mediaOps = store
	return store, nil
}

func followIntegrityRename(store *mediaops.Store, src, dst string, rows []model.FileEntry) error {
	if !mediaops.IntegrityFolderChange(src, dst) {
		return nil
	}
	var changes []mediaops.IntegrityRename
	for _, row := range rows {
		if row.IsDir != 0 || row.Size <= 0 || row.ModifiedAt.UnixMilli() <= 0 || filepath.Dir(row.Path) != dst {
			continue
		}
		makeItem := func(path string) mediaops.PlanItem {
			return mediaops.PlanItem{ID: mediaIntegrityItemID(path, row.Size, row.ModifiedAt.UnixMilli()), SourcePath: path, SizeBytes: row.Size, FileModifiedAt: row.ModifiedAt.UnixMilli()}
		}
		changes = append(changes, mediaops.IntegrityRename{Before: makeItem(filepath.Join(src, filepath.Base(row.Path))), After: makeItem(row.Path)})
	}
	return store.FollowIntegrityRenames(changes)
}

// The filesystem and index have already committed. Surface a reconciliation
// failure in manage history without inviting a second filesystem move.
func (d *Domain) relocateManageFollowUps(task *ManageTask) {
	if d.Cfg.MediaOpsDB == "" {
		return
	}
	store, err := d.mediaOpsStore()
	// Both managed operations use os.Rename, so a successful promotion
	// remains on the same filesystem and keeps its volume worker.
	if err == nil && (task.Action == "rename" || task.Action == "move") && d.Store != nil &&
		d.Cfg.ClickHouseURL != "" && mediaops.IntegrityFolderChange(task.SrcPath, task.DstPath) {
		rows, lookupErr := d.Store.LoadEntriesUnder(task.DstPath)
		if lookupErr == nil {
			lookupErr = followIntegrityRename(store, task.SrcPath, task.DstPath, rows)
		}
		if lookupErr != nil {
			task.Message += "; integrity reconciliation needed: " + lookupErr.Error()
		}
	}
	if err == nil {
		err = store.RelocateFollowUps(task.SrcPath, task.DstPath)
	}
	if err != nil {
		task.Message += "; follow-up reconciliation needed: " + err.Error()
	}
}

func (d *Domain) MediaOpsProgress() (mediaops.Snapshot, error) {
	return d.MediaOpsStatus()
}

func (d *Domain) MediaOpsStatus() (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	return store.Snapshot()
}

func (d *Domain) MediaOpsStatusForRun(runID string) (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	return store.SnapshotForRun(runID)
}

func (d *Domain) RecordMediaOpsMove(move mediaops.Move) (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if err := store.RecordMoveScoped(move.RunID, move.ItemID, move.SourcePath, move.DestinationPath, move.DestinationScope); err != nil {
		return mediaops.Snapshot{}, err
	}
	return d.StartMediaOpsIndexSync()
}

func (d *Domain) RecordExternalMediaOpsMove(sourcePath, destinationPath, destinationScope string) (mediaops.Snapshot, error) {
	sourcePath = filepath.Clean(strings.TrimSpace(sourcePath))
	destinationPath = filepath.Clean(strings.TrimSpace(destinationPath))
	destinationScope = filepath.Clean(strings.TrimSpace(destinationScope))
	if !filepath.IsAbs(sourcePath) || !filepath.IsAbs(destinationPath) || !filepath.IsAbs(destinationScope) ||
		sourcePath == string(os.PathSeparator) || destinationPath == string(os.PathSeparator) || destinationScope == string(os.PathSeparator) {
		return mediaops.Snapshot{}, fmt.Errorf("source, destination, and destination scope must be non-root absolute paths")
	}
	if sourcePath == destinationPath {
		return mediaops.Snapshot{}, fmt.Errorf("source and destination paths must differ")
	}
	if destinationPath != destinationScope && !strings.HasPrefix(destinationPath, destinationScope+string(os.PathSeparator)) {
		return mediaops.Snapshot{}, fmt.Errorf("destination scope must contain the destination path")
	}
	if _, ok := d.mediaIndexRootFor(sourcePath); !ok {
		return mediaops.Snapshot{}, fmt.Errorf("source path is outside configured index roots: %s", sourcePath)
	}
	if _, ok := d.mediaIndexRootFor(destinationScope); !ok {
		return mediaops.Snapshot{}, fmt.Errorf("destination scope is outside configured index roots: %s", destinationScope)
	}
	if _, err := d.CheckMediaMounts([]string{sourcePath, destinationScope}, true); err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount preflight: %w", err)
	}
	pin, pinnedScope, err := d.mediaPinnedPath(destinationScope, false)
	if err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount preflight for external destination: %w", err)
	}
	if pin != nil {
		defer pin.Close()
	}
	info, err := os.Stat(pinnedScope)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if !info.IsDir() {
		return mediaops.Snapshot{}, fmt.Errorf("destination scope is not a directory: %s", destinationScope)
	}
	if d.Store == nil || strings.TrimSpace(d.Cfg.ClickHouseURL) == "" {
		return mediaops.Snapshot{}, fmt.Errorf("ClickHouse index store is unavailable")
	}
	if _, err := d.CheckMediaMounts([]string{sourcePath, destinationScope}, true); err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount changed before inventory update: %w", err)
	}

	digest := sha256.Sum256([]byte(sourcePath + "\x00" + destinationPath + "\x00" + destinationScope))
	changeID := hex.EncodeToString(digest[:16])
	runID, itemID := "external-path-"+changeID, "reconcile"
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	found, indexed, err := store.MoveStatus(runID, itemID)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if found {
		if indexed {
			return d.MediaOpsStatus()
		}
		return d.StartMediaOpsIndexSync()
	}
	run := mediaops.Run{
		ID: runID, Task: "external-path-change", QueueName: "index-sync", Status: "completed",
		Phase: "completed", Activity: "Recorded an external filesystem path change",
	}
	item := mediaops.PlanItem{
		ID: itemID, Title: filepath.Base(destinationPath), State: "pending", SourcePath: sourcePath,
		DestinationPath: destinationPath, DestinationScope: destinationScope,
		Category: "path-change", Reason: "External filesystem reconciliation",
	}
	if err := store.UpsertPlan(run, []mediaops.PlanItem{item}); err != nil {
		return mediaops.Snapshot{}, err
	}
	if err := store.RecordMoveScoped(runID, itemID, sourcePath, destinationPath, destinationScope); err != nil {
		return mediaops.Snapshot{}, err
	}
	return d.StartMediaOpsIndexSync()
}

func (d *Domain) RecordExternalMediaOpsDelete(sourcePath string) (mediaops.Snapshot, error) {
	sourcePath = filepath.Clean(strings.TrimSpace(sourcePath))
	if !filepath.IsAbs(sourcePath) || sourcePath == string(os.PathSeparator) {
		return mediaops.Snapshot{}, fmt.Errorf("source path must be a non-root absolute path")
	}
	if _, ok := d.mediaIndexRootFor(sourcePath); !ok {
		return mediaops.Snapshot{}, fmt.Errorf("source path is outside configured index roots: %s", sourcePath)
	}
	if _, err := os.Lstat(sourcePath); err == nil {
		return mediaops.Snapshot{}, fmt.Errorf("source path still exists; refusing to record deletion: %s", sourcePath)
	} else if !errors.Is(err, fs.ErrNotExist) {
		return mediaops.Snapshot{}, err
	}
	if _, err := d.CheckMediaMounts([]string{sourcePath}, true); err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount preflight: %w", err)
	}
	if d.Store == nil || strings.TrimSpace(d.Cfg.ClickHouseURL) == "" {
		return mediaops.Snapshot{}, fmt.Errorf("ClickHouse index store is unavailable")
	}
	if _, err := d.CheckMediaMounts([]string{sourcePath}, true); err != nil {
		return mediaops.Snapshot{}, fmt.Errorf("media mount changed before inventory update: %w", err)
	}

	digest := sha256.Sum256([]byte(sourcePath + "\x00delete"))
	runID, itemID := "external-delete-"+hex.EncodeToString(digest[:16]), "delete"
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	found, indexed, err := store.DeleteStatus(runID, itemID)
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if found {
		if indexed {
			return d.MediaOpsStatus()
		}
		return d.StartMediaOpsIndexSync()
	}
	run := mediaops.Run{
		ID: runID, Task: "external-path-delete", QueueName: "index-sync", Status: "completed",
		Phase: "completed", Activity: "Recorded an external filesystem deletion",
	}
	item := mediaops.PlanItem{
		ID: itemID, Title: filepath.Base(sourcePath), State: "pending", SourcePath: sourcePath,
		Category: "path-delete", Reason: "External filesystem reconciliation",
	}
	if err := store.UpsertPlan(run, []mediaops.PlanItem{item}); err != nil {
		return mediaops.Snapshot{}, err
	}
	if err := store.RecordDelete(runID, itemID, sourcePath); err != nil {
		return mediaops.Snapshot{}, err
	}
	return d.StartMediaOpsIndexSync()
}

const mediaOpsMountPreflightLimit = 128

func (d *Domain) checkMediaOpsMounts(paths []string, write bool) error {
	for start := 0; start < len(paths); start += mediaOpsMountPreflightLimit {
		end := start + mediaOpsMountPreflightLimit
		if end > len(paths) {
			end = len(paths)
		}
		if _, err := d.CheckMediaMounts(paths[start:end], write); err != nil {
			return err
		}
	}
	return nil
}

func (d *Domain) syncMediaOpsMoves(store *mediaops.Store) error {
	d.mediaOpsSyncMu.Lock()
	defer d.mediaOpsSyncMu.Unlock()

	moves, err := store.PendingMoves(500)
	if err != nil {
		return err
	}
	deletes, err := store.PendingDeletes(500)
	if err != nil {
		return err
	}
	if len(moves) == 0 && len(deletes) == 0 {
		return nil
	}
	if d.Store == nil {
		return fmt.Errorf("index store unavailable; %d media path changes await sync", len(moves)+len(deletes))
	}
	var syncErrors []error
	if len(moves) > 0 {
		movesByScope := make(map[string][]mediaops.Move, len(moves))
		for _, move := range moves {
			scope := mediaOpsDestinationScope(move)
			_, ok := d.mediaIndexRootFor(scope)
			if !ok {
				syncErrors = append(syncErrors, fmt.Errorf("destination is outside configured index roots: %s", scope))
				continue
			}
			if err := d.checkMediaOpsMounts([]string{move.SourcePath, scope}, true); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("media mount preflight for %s: %w", move.SourcePath, err))
				continue
			}
			movesByScope[scope] = append(movesByScope[scope], move)
		}
		orderedScopes := make([]string, 0, len(movesByScope))
		for scope := range movesByScope {
			orderedScopes = append(orderedScopes, scope)
		}
		sort.Strings(orderedScopes)
		for _, scope := range orderedScopes {
			scopeMoves := movesByScope[scope]
			sourcePaths := make([]string, 0, len(scopeMoves))
			changedPaths := make([]string, 0, len(scopeMoves)*2)
			for _, move := range scopeMoves {
				sourcePaths = append(sourcePaths, move.SourcePath)
				changedPaths = append(changedPaths, move.SourcePath, scope)
			}
			if err := d.checkMediaOpsMounts(append(append([]string{}, sourcePaths...), scope), true); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("media mount changed before move inventory update for %s: %w", scope, err))
				continue
			}
			if err := d.Store.RemoveEntries(sourcePaths); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("remove old ClickHouse media paths for %s: %w", scope, err))
				continue
			}
			if err := d.refreshMediaOpsIndexScope(scope); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("refresh ClickHouse destination scope %s: %w", scope, err))
				continue
			}
			if err := d.checkMediaOpsMounts(append(append([]string{}, sourcePaths...), scope), true); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("media mount changed before move receipt update for %s: %w", scope, err))
				continue
			}
			if err := d.Store.RefreshDirectoryStats(changedPaths); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("refresh ClickHouse ancestor directory stats for %s: %w", scope, err))
				continue
			}
			if err := store.MarkMovesIndexed(scopeMoves); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("mark ClickHouse path receipts indexed for %s: %w", scope, err))
				continue
			}
			d.invalidateMediaLibrarySnapshot()
			d.startMediaFollowUps(store)
		}
	}
	if len(deletes) > 0 {
		for _, item := range deletes {
			if err := d.checkMediaOpsMounts([]string{item.SourcePath}, true); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("media mount preflight for delete %s: %w", item.SourcePath, err))
				continue
			}
			if err := d.Store.RemoveEntries([]string{item.SourcePath}); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("remove deleted media path from ClickHouse %s: %w", item.SourcePath, err))
				continue
			}
			if err := d.Store.RefreshDirectoryStats([]string{item.SourcePath}); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("refresh ClickHouse directory stats after delete %s: %w", item.SourcePath, err))
				continue
			}
			if err := store.MarkDeletesIndexed([]mediaops.Delete{item}); err != nil {
				syncErrors = append(syncErrors, fmt.Errorf("mark ClickHouse delete receipt indexed for %s: %w", item.SourcePath, err))
				continue
			}
			d.invalidateMediaLibrarySnapshot()
		}
	}
	return errors.Join(syncErrors...)
}

func mediaOpsDestinationScope(move mediaops.Move) string {
	if scope := strings.TrimSpace(move.DestinationScope); scope != "" {
		return filepath.Clean(scope)
	}
	return filepath.Dir(filepath.Clean(move.DestinationPath))
}

func (d *Domain) mediaIndexRootFor(path string) (RootInfo, bool) {
	path = filepath.Clean(path)
	var best RootInfo
	for _, candidate := range []struct {
		paths []string
		kind  string
	}{{d.Cfg.UnsortedRoots, "unsorted"}, {d.Cfg.SortedRoots, "sorted"}, {[]string{d.Cfg.HnimeRoot}, "hnime"}} {
		for _, rawRoot := range candidate.paths {
			root := filepath.Clean(rawRoot)
			if root == "." || (path != root && !strings.HasPrefix(path, root+string(os.PathSeparator))) {
				continue
			}
			if len(root) > len(best.Path) {
				best = RootInfo{Path: root, Kind: candidate.kind}
			}
		}
	}
	return best, best.Path != ""
}

func (d *Domain) refreshMediaOpsIndexScope(scope string) error {
	return d.scanMediaOpsIndexScope(scope, d.Store.ReplaceSubtree)
}

func (d *Domain) scanMediaOpsIndexScope(scope string, save func(string, []model.FileEntry) error) error {
	scope = filepath.Clean(scope)
	if scope == "." || scope == string(os.PathSeparator) {
		return fmt.Errorf("refusing broad destination index scope %q", scope)
	}
	pin, walkScope, err := d.mediaPinnedPath(scope, false)
	if err != nil {
		return fmt.Errorf("media mount preflight for index scope: %w", err)
	}
	if pin != nil {
		defer pin.Close()
	}
	info, err := os.Stat(walkScope)
	if err != nil {
		return err
	}
	if !info.IsDir() {
		return fmt.Errorf("destination scope is not a directory: %s", scope)
	}
	root, ok := d.mediaIndexRootFor(scope)
	if !ok {
		return fmt.Errorf("destination scope is outside configured roots: %s", scope)
	}
	previous, err := d.Store.LoadEntriesUnder(scope)
	if err != nil {
		return fmt.Errorf("load existing scoped entries: %w", err)
	}
	previousByPath := make(map[string]model.FileEntry, len(previous))
	for _, entry := range previous {
		previousByPath[entry.Path] = entry
	}
	entries := make([]model.FileEntry, 0, len(previous)+16)
	err = filepath.WalkDir(walkScope, func(path string, dirEntry fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		fileInfo, err := dirEntry.Info()
		if err != nil {
			return err
		}
		isDir := fileInfo.IsDir()
		if !isDir && !d.IsIndexableVideoExt(filepath.Ext(path)) {
			return nil
		}
		cleanPath := filepath.Clean(path)
		fingerprintPath := cleanPath
		if pin != nil {
			relative, relErr := filepath.Rel(walkScope, cleanPath)
			if relErr != nil {
				return relErr
			}
			cleanPath = scope
			if relative != "." {
				cleanPath = filepath.Join(scope, relative)
			}
		}
		entry := model.FileEntry{
			Path: cleanPath, Dir: filepath.Dir(cleanPath), Base: filepath.Base(cleanPath),
			Ext: strings.ToLower(filepath.Ext(cleanPath)), Root: root.Path, RootKind: root.Kind,
			Size: fileInfo.Size(), ModifiedAt: fileInfo.ModTime().UTC(), Content: strings.ToLower(IndexableText(root.Path, cleanPath, isDir)),
		}
		if isDir {
			entry.IsDir = 1
		} else {
			old, exists := previousByPath[cleanPath]
			if exists && old.IsDir == 0 && old.Size == fileInfo.Size() && sameModTime(old.ModifiedAt, fileInfo.ModTime()) {
				entry.Fingerprint = old.Fingerprint
			} else {
				entry.Fingerprint = QuickFingerprint(fingerprintPath, fileInfo.Size())
			}
		}
		entries = append(entries, entry)
		return nil
	})
	if err != nil {
		return fmt.Errorf("walk destination scope: %w", err)
	}
	computeSubtreeStats(entries)
	if pin != nil {
		if err := pin.Recheck(scope, true); err != nil {
			return err
		}
	}
	return save(scope, entries)
}
