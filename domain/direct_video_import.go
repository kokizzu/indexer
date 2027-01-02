package domain

import (
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"indexer/conf"
	"indexer/mediamount"
	"indexer/mediaops"
	"indexer/model"
)

// ReconcileMovedReviews repairs pre-upgrade queue paths only. It never replays
// a filesystem operation or submits a new review.
func ReconcileMovedReviews(cfg conf.Config, src, dst, history string, apply bool) error {
	return reconcileMovedReviews(cfg, src, dst, history, apply, nil, false, nil)
}

// SupersedeMovedSubtitleReview is explicitly separate from normal relocation:
// a collision must still block the latter, including other follow-up lanes.
func SupersedeMovedSubtitleReview(cfg conf.Config, src, dst, history, token string, apply bool) (string, error) {
	if apply != (token != "") {
		return "", errors.New("supply a subtitle review token only for apply")
	}
	err := reconcileMovedReviews(cfg, src, dst, history, apply, &token, false, nil)
	return token, err
}

func SupersedeMovedCoverageReview(cfg conf.Config, src, dst, history, token string, apply bool) (string, error) {
	if !strings.HasPrefix(history, "sorter:") || apply != (token != "") {
		return "", errors.New("coverage requires a sorter merge and a token only for apply")
	}
	err := reconcileMovedReviews(cfg, src, dst, history, apply, &token, true, nil)
	return token, err
}

type integritySelection struct {
	run string
	ids []string
}

// RepairMovedIntegrity follows completed whole-folder history, never moves files.
func RepairMovedIntegrity(cfg conf.Config, src, dst, history, run string, ids []string, apply bool) error {
	if run == "" || len(ids) == 0 {
		return errors.New("require exact run and item IDs")
	}
	return reconcileMovedReviews(cfg, src, dst, history, apply, nil, false, &integritySelection{run, ids})
}

func reconcileMovedReviews(cfg conf.Config, src, dst, history string, apply bool, reviewToken *string, coverage bool, repair *integritySelection) error {
	d := arrivalDomain(cfg)
	if !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" || cfg.MediaOpsDB == "" ||
		src == dst || history == "" || !filepath.IsAbs(src) || !filepath.IsAbs(dst) {
		return fmt.Errorf("require distinct paths, manage IDs, mounts and both databases")
	}
	current := src
	chain := []string{src}
	var started, finished time.Time
	var merge *mediaops.SubtitleMerge
	ids := strings.Split(history, ",")
	if strings.HasPrefix(ids[0], "sorter:") {
		if reviewToken == nil || len(ids) < 2 {
			return errors.New("sorter receipt requires review supersession and subsequent folder history")
		}
		proof, err := mediaops.ReadSubtitleMerge(cfg.MediaOpsWorkflowDir, src, ids[0])
		if err != nil {
			return err
		}
		merge = &proof
		current, started, finished = proof.Destination, proof.Started, proof.Finished
		ids = ids[1:]
	}
	for _, id := range ids {
		if repair != nil && strings.HasPrefix(id, "external-path-") {
			store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
			if err != nil {
				return err
			}
			next, when, err := store.IndexedIntegrityMarker(id, current)
			store.Close()
			if err != nil {
				return fmt.Errorf("indexed marker %s: %w", id, err)
			}
			if !when.After(finished) {
				return errors.New("unordered external marker receipt")
			}
			current, finished = next, when
			chain = append(chain, next)
			continue
		}
		step, err := d.Store.GetManageHistory(id)
		if err != nil {
			return err
		}
		if step.Status != "done" || (step.Action != "rename" && step.Action != "move") || step.SrcPath != current {
			return fmt.Errorf("not a completed move from %s: %s", current, id)
		}
		if repair != nil {
			if !mediaops.IntegrityFolderChange(current, step.DstPath) {
				return errors.New("unsupported integrity history step")
			}
			chain = append(chain, step.DstPath)
		}
		if reviewToken != nil || repair != nil {
			begin, err := time.Parse(manageHistoryTimeLayout, step.StartedAt)
			if err != nil || begin.Before(finished) || step.VideosOnly {
				return errors.New("expected ordered whole-folder moves")
			}
			if started.IsZero() {
				started = begin
			}
			finished, err = time.Parse(manageHistoryTimeLayout, step.FinishedAt)
			if err != nil || finished.Before(begin) {
				return errors.New("invalid move completion time")
			}
		}
		current = step.DstPath
	}
	if current != dst {
		return fmt.Errorf("manage history does not end at reviewed destination")
	}
	for _, intermediate := range chain[1:] {
		if intermediate == dst {
			continue
		}
		p, path, err := d.mediaPinnedPath(intermediate, true)
		if err != nil {
			return err
		}
		_, statErr := os.Lstat(path)
		p.Close()
		if !errors.Is(statErr, os.ErrNotExist) {
			return errors.New("intermediate not confirmed absent")
		}
		if rows, err := d.Store.LoadEntriesUnder(intermediate); err != nil || len(rows) != 0 {
			return errors.New("intermediate index not confirmed empty")
		}
	}
	pin, old, err := d.mediaPinnedPath(src, true)
	if err != nil {
		return err
	}
	defer pin.Close()
	check := func() error {
		if err := pin.Recheck(src, true); err != nil {
			return err
		}
		if _, err := os.Lstat(old); !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("old folder not confirmed absent")
		}
		if merge != nil {
			// The receipt only permits a sibling, under the same pinned parent.
			sibling := filepath.Join(filepath.Dir(old), filepath.Base(merge.Destination))
			if _, err := os.Lstat(sibling); !errors.Is(err, os.ErrNotExist) {
				return errors.New("merge folder not confirmed absent")
			}
			if rows, err := d.Store.LoadEntriesUnder(merge.Destination); err != nil || len(rows) != 0 {
				return errors.New("merge folder index not confirmed empty")
			}
		}
		return nil
	}
	if err := check(); err != nil {
		return err
	}
	if rows, err := d.Store.LoadEntriesUnder(src); err != nil || len(rows) != 0 {
		return fmt.Errorf("source index not confirmed empty: %v", err)
	}
	return d.scanMediaOpsIndexScope(dst, func(_ string, files []model.FileEntry) error {
		rows, err := d.Store.LoadEntriesUnder(dst)
		if err != nil {
			return err
		}
		if repair != nil {
			rows, files = directIntegrityEntries(dst, rows), directIntegrityEntries(dst, files)
		}
		if err := checkRenamedVideos(dst, dst, rows, files); err != nil {
			return err
		}
		if err := check(); err != nil {
			return err
		}
		store, err := mediaops.AttachWorker(cfg.MediaOpsDB)
		if err != nil {
			return err
		}
		defer store.Close()
		if _, err := d.CheckMediaMounts([]string{src, dst}, true); err != nil {
			return err
		}
		if repair != nil {
			return repairIntegrityPaths(store, repair.run, repair.ids, chain, files, apply)
		}
		if reviewToken != nil {
			members := make(map[string]string)
			for _, row := range files {
				if row.IsDir == 0 {
					members[filepath.Base(row.Path)] = fmt.Sprintf("%d:%d:%s", row.Size, row.ModifiedAt.UnixMilli(), row.Fingerprint)
				}
			}
			if coverage && merge != nil {
				*reviewToken, err = store.SupersedeMergedCoverageReview(src, dst, finished, members, *merge, *reviewToken)
			} else if merge != nil {
				*reviewToken, err = store.SupersedeMergedSubtitleReview(src, dst, finished, members, *merge, *reviewToken)
			} else {
				*reviewToken, err = store.SupersedeSubtitleReview(src, dst, started, finished, members, *reviewToken)
			}
			return err
		}
		if !apply {
			return store.CheckFollowUpRelocation(src, dst)
		}
		return store.RelocateFollowUps(src, dst)
	})
}

// Match the live move handler: only direct members, never nested extras.
func directIntegrityEntries(dir string, rows []model.FileEntry) []model.FileEntry {
	var direct []model.FileEntry
	for _, row := range rows {
		if row.Path == dir || (row.IsDir == 0 && filepath.Dir(row.Path) == dir) {
			direct = append(direct, row)
		}
	}
	return direct
}

func repairIntegrityPaths(store *mediaops.Store, run string, ids, chain []string, files []model.FileEntry, apply bool) error {
	// Read the selected pending items without changing dispatch order.
	items, err := store.PrioritizeIntegrity(run, ids, false)
	if err != nil {
		return err
	}
	byPath := make(map[string]model.FileEntry, len(files))
	for _, row := range files {
		byPath[row.Path] = row
	}
	var changes []mediaops.IntegrityRename
	var unmatched []string
	for _, item := range items {
		base := filepath.Base(item.SourcePath)
		final := filepath.Join(chain[len(chain)-1], base)
		row, ok := byPath[final]
		if !ok || row.IsDir != 0 || filepath.Dir(item.SourcePath) != chain[0] ||
			item.SizeBytes != row.Size || item.FileModifiedAt != row.ModifiedAt.UnixMilli() ||
			item.ID != mediaIntegrityItemID(item.SourcePath, item.SizeBytes, item.FileModifiedAt) {
			unmatched = append(unmatched, item.ID)
			continue
		}
		for _, dir := range chain[1:] {
			next := item
			next.SourcePath = filepath.Join(dir, base)
			next.ID = mediaIntegrityItemID(next.SourcePath, next.SizeBytes, next.FileModifiedAt)
			if active, err := store.ActiveItem(next.ID); err != nil || active {
				return fmt.Errorf("cannot confirm unclaimed destination %s: %v", next.SourcePath, err)
			}
			changes = append(changes, mediaops.IntegrityRename{Before: item, After: next})
			item = next
		}
	}
	if len(unmatched) != 0 {
		return fmt.Errorf("unmatched original integrity identity: %s", strings.Join(unmatched, ","))
	}
	if apply {
		return store.RepairIntegrityRenames(run, changes)
	}
	for _, change := range changes {
		fmt.Printf("%s %q -> %q (%d bytes)\n", change.Before.ID, change.Before.SourcePath, change.After.SourcePath, change.After.SizeBytes)
	}
	return nil
}

func checkRenamedVideos(src, dst string, old, fresh []model.FileEntry) error {
	if len(old) < 2 || len(old) != len(fresh) {
		return fmt.Errorf("expected matching nonempty title inventories, got %d and %d", len(old), len(fresh))
	}
	expected := make(map[string]model.FileEntry, len(old))
	for _, row := range old {
		if row.Path == src && row.IsDir == 1 {
			expected[dst] = row
		} else if filepath.Dir(row.Path) == src && row.IsDir == 0 && row.Fingerprint != "" && row.Size > 0 {
			expected[filepath.Join(dst, filepath.Base(row.Path))] = row
		} else {
			return fmt.Errorf("unexpected indexed entry %s", row.Path)
		}
	}
	if len(expected) != len(old) || expected[dst].IsDir != 1 {
		return fmt.Errorf("duplicate entries or missing title directory")
	}
	for _, row := range fresh {
		prev, ok := expected[row.Path]
		if !ok || prev.IsDir != row.IsDir || (row.IsDir == 0 && (prev.Size != row.Size || prev.Fingerprint != row.Fingerprint)) {
			return fmt.Errorf("inventory mismatch at %s", row.Path)
		}
		delete(expected, row.Path)
	}
	return nil
}

// IndexRenamedVideos reconciles one already renamed flat title folder. No media is moved.
func IndexRenamedVideos(cfg conf.Config, src, dst string, apply bool) error {
	d := arrivalDomain(cfg)
	parent := filepath.Dir(src)
	if !d.stagingRoot(parent) || !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" ||
		filepath.Clean(src) != src || filepath.Clean(dst) != dst || src == dst || filepath.Dir(dst) != parent {
		return fmt.Errorf("expected distinct sibling title paths in eastern staging")
	}
	pin, err := d.mediaMountGuard.Pin(parent, true)
	if err != nil {
		return err
	}
	defer pin.Close()
	dir, err := pin.Resolve(parent)
	if err != nil {
		return err
	}
	check := func() error {
		if err := pin.Recheck(parent, true); err != nil {
			return err
		}
		if _, err := os.Lstat(filepath.Join(dir, filepath.Base(src))); !errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("source not confirmed absent")
		}
		if fi, err := os.Lstat(filepath.Join(dir, filepath.Base(dst))); err != nil || !fi.IsDir() {
			return fmt.Errorf("destination must be a real directory")
		}
		return nil
	}
	if err := check(); err != nil {
		return err
	}
	return d.scanMediaOpsIndexScope(dst, func(_ string, files []model.FileEntry) error {
		old, err := d.Store.LoadEntriesUnder(src)
		if err != nil {
			return err
		}
		if len(old) > 0 {
			if err := checkRenamedVideos(src, dst, old, files); err != nil {
				return err
			}
			if rows, err := d.Store.LoadEntriesUnder(dst); err != nil || len(rows) != 0 {
				return fmt.Errorf("destination not confirmed unindexed: %v", err)
			}
			if err := check(); err != nil || !apply {
				return err
			}
			if err := d.Store.RenameEntries(src, dst); err != nil {
				return err
			}
		}
		if rows, err := d.Store.LoadEntriesUnder(src); err != nil || len(rows) != 0 {
			return fmt.Errorf("old index not cleared: %v", err)
		}
		rows, err := d.Store.LoadEntriesUnder(dst)
		if err != nil {
			return err
		}
		if err := checkRenamedVideos(dst, dst, rows, files); err != nil {
			return err
		}
		// A completed rename can resume here if refreshing the counts failed.
		if err := check(); err != nil || !apply {
			return err
		}
		if err := d.Store.RefreshDirectoryStats([]string{src, files[1].Path}); err != nil {
			return err
		}
		return check()
	})
}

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

func westernMovieImportScope(scope string, root RootInfo) bool {
	if root.Kind != "sorted" || !filepath.IsAbs(scope) || filepath.Clean(scope) != scope ||
		!filepath.IsAbs(root.Path) || filepath.Clean(root.Path) != root.Path || scope == root.Path {
		return false
	}
	yearLane := root.Path
	if filepath.Dir(scope) != root.Path {
		if filepath.Dir(filepath.Dir(scope)) != root.Path {
			return false
		}
		yearLane = filepath.Dir(scope)
	}
	yearDir := filepath.Base(yearLane)
	if len(yearDir) != 6 || !strings.HasPrefix(yearDir, "_w") {
		return false
	}
	for _, digit := range yearDir[2:] {
		if digit < '0' || digit > '9' {
			return false
		}
	}
	return true
}

func validateWesternMovieImportPath(scope, videoPath string, size int64, root RootInfo) error {
	if !westernMovieImportScope(scope, root) || size <= 0 || !filepath.IsAbs(videoPath) || filepath.Clean(videoPath) != videoPath {
		return errors.New("expected one exact video in a sorted western year/title scope")
	}
	rel, err := filepath.Rel(scope, videoPath)
	if err != nil || rel == "." || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		return errors.New("expected video is outside the reviewed title scope")
	}
	return nil
}

func validateWesternMovieImport(scope, videoPath string, size int64, root RootInfo, entries []model.FileEntry) error {
	if err := validateWesternMovieImportPath(scope, videoPath, size, root); err != nil {
		return err
	}
	seen := make(map[string]struct{}, len(entries))
	rootSeen, videoSeen := false, false
	videoCount := 0
	for _, entry := range entries {
		if _, exists := seen[entry.Path]; exists {
			return fmt.Errorf("duplicate scanned path: %s", entry.Path)
		}
		seen[entry.Path] = struct{}{}
		if (entry.Path != scope && !strings.HasPrefix(entry.Path, scope+string(os.PathSeparator))) ||
			entry.Dir != filepath.Dir(entry.Path) || entry.Base != filepath.Base(entry.Path) ||
			entry.Root != root.Path || entry.RootKind != root.Kind {
			return fmt.Errorf("scanned entry is outside the reviewed title scope: %s", entry.Path)
		}
		if entry.Path == scope {
			if entry.IsDir != 1 {
				return errors.New("reviewed title scope is not an indexed directory")
			}
			rootSeen = true
			continue
		}
		if entry.IsDir == 1 {
			continue
		}
		if entry.IsDir != 0 || entry.Size <= 0 {
			return fmt.Errorf("invalid video inventory entry: %s", entry.Path)
		}
		videoCount++
		if entry.Path == videoPath && entry.Size == size {
			videoSeen = true
		} else {
			return fmt.Errorf("unexpected video or size in reviewed title scope: %s", entry.Path)
		}
	}
	if !rootSeen || !videoSeen || videoCount != 1 {
		return fmt.Errorf("expected one video in reviewed title scope; found %d", videoCount)
	}
	return nil
}

func sameImportedInventory(current, scanned []model.FileEntry) bool {
	if len(current) != len(scanned) {
		return false
	}
	byPath := make(map[string]model.FileEntry, len(current))
	for _, row := range current {
		if _, exists := byPath[row.Path]; exists {
			return false
		}
		byPath[row.Path] = row
	}
	for _, row := range scanned {
		old, exists := byPath[row.Path]
		if !exists || old.IsDir != row.IsDir || old.Size != row.Size ||
			old.ModifiedAt.UnixMilli() != row.ModifiedAt.UnixMilli() || old.Fingerprint != row.Fingerprint {
			return false
		}
	}
	return true
}

func rejectSymlinks(scope string) error {
	return filepath.WalkDir(scope, func(path string, entry fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if entry.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("symlink in reviewed import scope: %s", path)
		}
		return nil
	})
}

// ImportWesternMovieScope imports one exact nested western movie folder without
// scanning its year root or replacing any existing inventory.
func ImportWesternMovieScope(cfg conf.Config, scope, videoPath string, size int64, apply bool) (string, error) {
	d := &Domain{Cfg: cfg, Store: model.NewStore(cfg, &http.Client{Timeout: time.Minute}),
		mediaMountGuard: mediamount.New(cfg.MediaMountExpectationsPath)}
	root, ok := d.mediaIndexRootFor(scope)
	if !ok || !westernMovieImportScope(scope, root) || !d.mediaMountGuard.Enabled() || cfg.ClickHouseURL == "" {
		return "", errors.New("expected a bounded title folder below a sorted western _wYYYY lane")
	}
	if err := validateWesternMovieImportPath(scope, videoPath, size, root); err != nil {
		return "", err
	}
	pin, err := d.mediaMountGuard.Pin(scope, true)
	if err != nil {
		return "", err
	}
	defer pin.Close()
	walkScope, err := pin.Resolve(scope)
	if err != nil {
		return "", err
	}
	videoFile, err := pin.Resolve(videoPath)
	if err != nil {
		return "", err
	}
	before, err := os.Lstat(videoFile)
	if err != nil || !before.Mode().IsRegular() || before.Size() != size {
		return "", fmt.Errorf("expected regular video of %d bytes at %s", size, videoPath)
	}
	if err := rejectSymlinks(walkScope); err != nil {
		return "", err
	}
	result := ""
	err = d.scanMediaOpsIndexScope(scope, func(scannedScope string, entries []model.FileEntry) error {
		if scannedScope != scope {
			return errors.New("scanner returned an unexpected scope")
		}
		if err := validateWesternMovieImport(scope, videoPath, size, root, entries); err != nil {
			return err
		}
		if err := pin.Recheck(scope, true); err != nil {
			return err
		}
		after, err := os.Lstat(videoFile)
		if err != nil || !os.SameFile(before, after) || after.Size() != size || !after.ModTime().Equal(before.ModTime()) {
			return errors.New("expected video changed during import")
		}
		current, err := d.Store.LoadEntriesUnder(scope)
		if err != nil {
			return err
		}
		if len(current) != 0 && !sameImportedInventory(current, entries) {
			return errors.New("existing ClickHouse inventory conflicts with the reviewed title folder")
		}
		if len(current) == 0 {
			result = fmt.Sprintf("planned import of %d indexed entries", len(entries))
			if !apply {
				return nil
			}
			if err := pin.Recheck(scope, true); err != nil {
				return err
			}
			if err := d.Store.InsertNewSubtree(scope, entries); err != nil {
				return err
			}
			result = fmt.Sprintf("imported %d indexed entries", len(entries))
		} else {
			result = fmt.Sprintf("already indexed %d entries", len(entries))
			if !apply {
				return nil
			}
		}
		if err := d.Store.RefreshDirectoryStats([]string{scope}); err != nil {
			return err
		}
		verified, err := d.Store.LoadEntriesUnder(scope)
		if err != nil {
			return err
		}
		if !sameImportedInventory(verified, entries) {
			return errors.New("post-import ClickHouse inventory mismatch")
		}
		if err := pin.Recheck(scope, true); err != nil {
			return err
		}
		if apply && result == fmt.Sprintf("already indexed %d entries", len(entries)) {
			result = fmt.Sprintf("refreshed %d indexed entries", len(entries))
		}
		return nil
	})
	return result, err
}

// A qB-created title folder can precede its first index row. Never bootstrap
// a partial inventory, or import unreviewed siblings alongside the arrival.
func firstStagingArrival(scope string, rows, scan []model.FileEntry, video model.FileEntry) bool {
	root := filepath.Base(filepath.Dir(scope))
	return (root == "_as-new" || root == "_ws2sort" || root == "_em") && len(rows) == 0 &&
		len(scan) == 2 && scan[0].Path == scope && scan[0].IsDir == 1 &&
		filepath.Dir(video.Path) == scope && scan[1].Path == video.Path &&
		scan[1].IsDir == 0 && scan[1].Size == video.Size && scan[1].Fingerprint == video.Fingerprint
}

// ImportDirectVideo adds one qB arrival without claiming a move from an unindexed temp root.
func ImportDirectVideo(cfg conf.Config, path string, size int64) error {
	d := &Domain{Cfg: cfg, Store: model.NewStore(cfg, &http.Client{Timeout: time.Minute}),
		mediaMountGuard: mediamount.New(cfg.MediaMountExpectationsPath)}
	scope := filepath.Dir(path)
	root, ok := d.mediaIndexRootFor(scope)
	loose := looseAnimeScope(scope, root)
	if !ok || !filepath.IsAbs(path) || filepath.Clean(path) != path || (!loose && filepath.Dir(scope) != root.Path) ||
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
	load := func() ([]model.FileEntry, error) {
		if loose {
			return d.Store.LoadExactEntries([]string{scope, path})
		}
		return d.Store.LoadEntriesUnder(scope)
	}
	save := func(_ string, entries []model.FileEntry) error {
		for _, video := range entries {
			if video.Path != path || video.IsDir != 0 || video.Size != size || video.Fingerprint == "" {
				continue
			}
			for attempt := 0; attempt < 2; attempt++ {
				rows, err := load()
				if err != nil {
					return err
				}
				insertPath, insertRows := path, []model.FileEntry{video}
				present := false
				if !loose && attempt == 0 && firstStagingArrival(scope, rows, entries, video) {
					insertPath, insertRows = scope, entries
				} else {
					present, err = directVideoPresent(rows, video)
					if err != nil {
						return err
					}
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
					if err := d.Store.InsertNewSubtree(insertPath, insertRows); err != nil {
						return err
					}
				}
			}
		}
		return fmt.Errorf("could not verify indexed video: %s", path)
	}
	if !loose {
		return d.scanMediaOpsIndexScope(scope, save)
	}
	// Never walk a staging root to import a single completed file.
	video := model.FileEntry{
		Path: path, Dir: scope, Base: filepath.Base(path), Ext: strings.ToLower(filepath.Ext(path)),
		Root: root.Path, RootKind: root.Kind, Size: size, ModifiedAt: before.ModTime().UTC(),
		Content: strings.ToLower(IndexableText(root.Path, path, false)), Fingerprint: QuickFingerprint(file, size),
	}
	return save(scope, []model.FileEntry{video})
}
