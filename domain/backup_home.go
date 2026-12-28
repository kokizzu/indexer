package domain

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"path/filepath"
	"strings"
)

const separateArchiveBytes = 1 << 30
const homeGroupTag = "ab01"

type homeArchive struct {
	paths []string
	bytes int64
	files int64
}

func archiveHome(path string) string {
	rest, ok := strings.CutPrefix(path, "/home/")
	user, child, nested := strings.Cut(rest, "/")
	if !ok || !nested || user == "" || child == "" {
		return ""
	}
	return "/home/" + user
}

func (g *homeArchive) add(path string, size, files int64) {
	g.paths = append(g.paths, path)
	g.bytes += size
	g.files += files
}

// Bind the opaque request to this exact ordered selection. A membership
// change between listing and streaming must not silently omit a source.
func (g *homeArchive) metadata(home string) BackupArchiveSource {
	sum := sha256.Sum256([]byte(strings.Join(g.paths, "\x00")))
	id := homeGroupTag + hex.EncodeToString(sum[:10])
	label := strings.TrimSuffix(backupArchiveSourcePrefix(home), "--"+backupArchiveSourceID(home)[:12])
	return BackupArchiveSource{ID: id, ArchivePrefix: label + "__--" + id[:12], SourceBytes: g.bytes, Files: g.files}
}

func (d *Domain) streamHomeGroup(id string, sources, excludes []string, output io.Writer) error {
	groups := make(map[string]*homeArchive)
	for _, src := range sources {
		path, err := filepath.Abs(src)
		if err != nil {
			continue
		}
		home := archiveHome(path)
		if home == "" {
			continue
		}
		size, files, err := backupArchiveTreeStats(path, excludes, separateArchiveBytes)
		if err != nil || size >= separateArchiveBytes {
			continue
		}
		if groups[home] == nil {
			groups[home] = &homeArchive{}
		}
		groups[home].add(path, size, files)
	}
	for home, group := range groups {
		if group.metadata(home).ID == id {
			return d.streamBackupArchiveTree(group.paths, excludes, output)
		}
	}
	return errors.New("backup home selection changed")
}
