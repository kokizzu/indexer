package domain

import (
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
	if d.Status().Running {
		return nil, ErrMediaLibraryIndexRebuilding
	}
	if d.Store == nil {
		return nil, fmt.Errorf("index store unavailable")
	}
	key := mediaLibrarySnapshotKey(roots, d.Cfg.MoviesExts)
	d.mediaLibrarySnapshotMu.Lock()
	defer d.mediaLibrarySnapshotMu.Unlock()
	if d.mediaLibrarySnapshotKey == key && d.mediaLibrarySnapshotRows != nil && time.Since(d.mediaLibrarySnapshotAt) < 30*time.Second {
		return append([]model.LibraryIndexEntry(nil), d.mediaLibrarySnapshotRows...), nil
	}
	entries, err := d.Store.LibrarySnapshot(roots, d.Cfg.MoviesExts)
	if err != nil {
		return nil, err
	}
	d.mediaLibrarySnapshotKey = key
	d.mediaLibrarySnapshotRows = append([]model.LibraryIndexEntry(nil), entries...)
	d.mediaLibrarySnapshotAt = time.Now()
	return entries, nil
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

func (d *Domain) MediaOpsProgress() (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if err := d.syncMediaOpsMoves(store); err != nil {
		snapshot, snapshotErr := store.Snapshot()
		if snapshotErr != nil {
			return mediaops.Snapshot{}, snapshotErr
		}
		snapshot.SyncError = err.Error()
		return snapshot, nil
	}
	return store.Snapshot()
}

func (d *Domain) MediaOpsStatus() (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	return store.Snapshot()
}

func (d *Domain) RecordMediaOpsMove(move mediaops.Move) (mediaops.Snapshot, error) {
	store, err := d.mediaOpsStore()
	if err != nil {
		return mediaops.Snapshot{}, err
	}
	if err := store.RecordMoveScoped(move.RunID, move.ItemID, move.SourcePath, move.DestinationPath, move.DestinationScope); err != nil {
		return mediaops.Snapshot{}, err
	}
	return d.MediaOpsProgress()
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
	if len(moves) > 0 {
		pathMoves := make([]model.PathMove, 0, len(moves))
		scopes := make(map[string]struct{}, len(moves))
		for _, move := range moves {
			scope := mediaOpsDestinationScope(move)
			root, ok := d.mediaIndexRootFor(scope)
			if !ok {
				return fmt.Errorf("destination is outside configured index roots: %s", scope)
			}
			pathMoves = append(pathMoves, model.PathMove{
				SourcePath: move.SourcePath, DestinationPath: move.DestinationPath,
				DestinationRoot: root.Path, DestinationRootKind: root.Kind,
			})
			scopes[scope] = struct{}{}
		}
		if err := d.Store.RenameEntriesMany(pathMoves); err != nil {
			return fmt.Errorf("update ClickHouse media paths: %w", err)
		}
		orderedScopes := make([]string, 0, len(scopes))
		for scope := range scopes {
			orderedScopes = append(orderedScopes, scope)
		}
		sort.Strings(orderedScopes)
		for _, scope := range orderedScopes {
			if err := d.refreshMediaOpsIndexScope(scope); err != nil {
				return fmt.Errorf("refresh ClickHouse destination scope %s: %w", scope, err)
			}
		}
		changedPaths := make([]string, 0, len(moves)*2)
		for _, move := range moves {
			changedPaths = append(changedPaths, move.SourcePath, mediaOpsDestinationScope(move))
		}
		if err := d.Store.RefreshDirectoryStats(changedPaths); err != nil {
			return fmt.Errorf("refresh ClickHouse ancestor directory stats: %w", err)
		}
		if err := store.MarkMovesIndexed(moves); err != nil {
			return err
		}
		d.invalidateMediaLibrarySnapshot()
	}
	if len(deletes) > 0 {
		paths := make([]string, 0, len(deletes))
		for _, item := range deletes {
			paths = append(paths, item.SourcePath)
		}
		if err := d.Store.RemoveEntries(paths); err != nil {
			return fmt.Errorf("remove deleted media paths from ClickHouse: %w", err)
		}
		if err := d.Store.RefreshDirectoryStats(paths); err != nil {
			return fmt.Errorf("refresh ClickHouse directory stats after deletes: %w", err)
		}
		if err := store.MarkDeletesIndexed(deletes); err != nil {
			return err
		}
		d.invalidateMediaLibrarySnapshot()
	}
	return nil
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
	}{{d.Cfg.UnsortedRoots, "unsorted"}, {d.Cfg.SortedRoots, "sorted"}} {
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
	scope = filepath.Clean(scope)
	if scope == "." || scope == string(os.PathSeparator) {
		return fmt.Errorf("refusing broad destination index scope %q", scope)
	}
	info, err := os.Stat(scope)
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
	err = filepath.WalkDir(scope, func(path string, dirEntry fs.DirEntry, walkErr error) error {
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
				entry.Fingerprint = QuickFingerprint(cleanPath, fileInfo.Size())
			}
		}
		entries = append(entries, entry)
		return nil
	})
	if err != nil {
		return fmt.Errorf("walk destination scope: %w", err)
	}
	computeSubtreeStats(entries)
	return d.Store.ReplaceSubtree(scope, entries)
}
