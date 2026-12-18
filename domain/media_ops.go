package domain

import (
	"fmt"

	"indexer/mediaops"
	"indexer/model"
)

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
	if err := store.RecordMove(move.RunID, move.ItemID, move.SourcePath, move.DestinationPath); err != nil {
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
		for _, move := range moves {
			pathMoves = append(pathMoves, model.PathMove{SourcePath: move.SourcePath, DestinationPath: move.DestinationPath})
		}
		if err := d.Store.RenameEntriesMany(pathMoves); err != nil {
			return fmt.Errorf("update ClickHouse media paths: %w", err)
		}
		if err := store.MarkMovesIndexed(moves); err != nil {
			return err
		}
	}
	if len(deletes) > 0 {
		paths := make([]string, 0, len(deletes))
		for _, item := range deletes {
			paths = append(paths, item.SourcePath)
		}
		if err := d.Store.RemoveEntries(paths); err != nil {
			return fmt.Errorf("remove deleted media paths from ClickHouse: %w", err)
		}
		if err := store.MarkDeletesIndexed(deletes); err != nil {
			return err
		}
	}
	return nil
}
