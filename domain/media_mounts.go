package domain

import (
	"fmt"
	"path/filepath"
	"strings"

	"indexer/mediamount"
)

func (d *Domain) CheckMediaMounts(paths []string, write bool) ([]mediamount.Status, error) {
	if len(paths) == 0 || len(paths) > 128 {
		return nil, fmt.Errorf("provide between 1 and 128 media paths")
	}
	if !d.mediaMountGuard.Enabled() {
		return nil, nil
	}
	statuses := make([]mediamount.Status, 0, len(paths))
	seen := map[string]bool{}
	for _, rawPath := range paths {
		path := filepath.Clean(strings.TrimSpace(rawPath))
		pin, err := d.mediaMountGuard.Pin(path, write)
		if err != nil {
			return statuses, err
		}
		status := pin.Status()
		d.mediaMountMu.Lock()
		if existing := d.mediaMountPins[status.Mountpoint]; existing != nil {
			if err := existing.Recheck(path, write); err == nil {
				_ = pin.Close()
			} else {
				_ = existing.Close()
				d.mediaMountPins[status.Mountpoint] = pin
			}
		} else {
			d.mediaMountPins[status.Mountpoint] = pin
		}
		d.mediaMountMu.Unlock()
		if !seen[status.Mountpoint] {
			statuses = append(statuses, status)
			seen[status.Mountpoint] = true
		}
	}
	return statuses, nil
}

func (d *Domain) releaseMediaMountPins() {
	d.mediaMountMu.Lock()
	defer d.mediaMountMu.Unlock()
	for mountpoint, pin := range d.mediaMountPins {
		_ = pin.Close()
		delete(d.mediaMountPins, mountpoint)
	}
}

func (d *Domain) mediaPinnedPath(path string, write bool) (*mediamount.PinnedPath, string, error) {
	if !d.mediaMountGuard.Enabled() {
		return nil, filepath.Clean(path), nil
	}
	pin, err := d.mediaMountGuard.Pin(path, write)
	if err != nil {
		return nil, "", err
	}
	pinnedPath, err := pin.Resolve(path)
	if err != nil {
		_ = pin.Close()
		return nil, "", err
	}
	return pin, pinnedPath, nil
}
