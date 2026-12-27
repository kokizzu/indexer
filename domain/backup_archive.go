package domain

import (
	"archive/tar"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

const (
	BackupArchiveSourcesAction = "backup/archive-sources"
	BackupArchiveStreamAction  = "backup/archive-stream"
	backupArchiveTimeout       = 24 * time.Hour
)

type BackupArchiveSource struct {
	ID            string `json:"id"`
	ArchivePrefix string `json:"archivePrefix"`
	SourceBytes   int64  `json:"sourceBytes"`
	Files         int64  `json:"files"`
}

type BackupArchiveManifest struct {
	Sources        []BackupArchiveSource `json:"sources"`
	SkippedSources int                   `json:"skippedSources,omitempty"`
}

type BackupArchiveStreamIn struct {
	SourceID string `json:"sourceId"`
}

func (d *Domain) BackupArchiveManifestResult() (BackupArchiveManifest, ResponseCommon) {
	if d.shouldUseBackupSudoHelper() {
		var out BackupArchiveManifest
		rc := d.runBackupSudoHelper(BackupArchiveSourcesAction, []byte(`{}`), &out)
		if rc.HasError() {
			return BackupArchiveManifest{}, rc
		}
		return out, rc
	}
	out, err := d.backupArchiveManifest()
	if err != nil {
		return BackupArchiveManifest{}, responseError(http.StatusInternalServerError, "backup archive sources are unavailable")
	}
	return out, ResponseCommon{}
}

func (d *Domain) BackupArchiveStreamResult(sourceID string, output io.Writer) error {
	if output == nil {
		return errors.New("backup archive output is unavailable")
	}
	if d.shouldUseBackupSudoHelper() {
		helper, err := backupSudoHelperBinaryPath()
		if err != nil {
			return errors.New("backup archive helper is unavailable")
		}
		if err := backupSudoPreflight(); err != nil {
			return errors.New("backup archive helper is unavailable")
		}
		payload, err := archiveSourcePayload(sourceID)
		if err != nil {
			return errors.New("backup archive request is invalid")
		}
		ctx, cancel := context.WithTimeout(context.Background(), backupArchiveTimeout)
		defer cancel()
		cmd := exec.CommandContext(ctx, "sudo", "-n", helper, "backup-helper", BackupArchiveStreamAction, string(payload))
		cmd.Stdout = output
		cmd.Stderr = io.Discard
		if err := cmd.Run(); err != nil {
			return errors.New("backup archive stream failed")
		}
		return nil
	}
	return d.streamBackupArchive(sourceID, output)
}

func (d *Domain) backupArchiveManifest() (BackupArchiveManifest, error) {
	sources, warnings, err := d.backupSources()
	if err != nil {
		return BackupArchiveManifest{}, errors.New("backup archive sources are unavailable")
	}
	manifest := BackupArchiveManifest{SkippedSources: len(warnings)}
	excludes := backupExcludes(d.Cfg.ExcludeSources)
	for _, source := range sources {
		absolute, err := filepath.Abs(source)
		if err != nil {
			manifest.SkippedSources++
			continue
		}
		bytes, files, err := backupArchiveTreeStats(absolute, excludes)
		if err != nil {
			manifest.SkippedSources++
			continue
		}
		manifest.Sources = append(manifest.Sources, BackupArchiveSource{
			ID:            backupArchiveSourceID(absolute),
			ArchivePrefix: backupArchiveSourcePrefix(absolute),
			SourceBytes:   bytes,
			Files:         files,
		})
	}
	if len(manifest.Sources) == 0 {
		return BackupArchiveManifest{}, errors.New("backup archive sources are unavailable")
	}
	return manifest, nil
}

func (d *Domain) streamBackupArchive(sourceID string, output io.Writer) error {
	if len(sourceID) != 24 {
		return errors.New("backup archive source is unavailable")
	}
	sources, _, err := d.backupSources()
	if err != nil {
		return errors.New("backup archive source is unavailable")
	}
	for _, source := range sources {
		absolute, err := filepath.Abs(source)
		if err != nil || backupArchiveSourceID(absolute) != sourceID {
			continue
		}
		return streamBackupArchiveTree(absolute, backupExcludes(d.Cfg.ExcludeSources), output)
	}
	return errors.New("backup archive source is unavailable")
}

func backupArchiveSourceID(source string) string {
	hash := sha256.Sum256([]byte(filepath.Clean(source)))
	return hex.EncodeToString(hash[:12])
}

func backupArchiveSourcePrefix(source string) string {
	path := strings.TrimLeft(filepath.ToSlash(filepath.Clean(source)), "/")
	var label strings.Builder
	for _, char := range path {
		switch {
		case char == '/':
			label.WriteString("__")
		case char >= 'a' && char <= 'z', char >= 'A' && char <= 'Z', char >= '0' && char <= '9', char == '.', char == '_', char == '-':
			label.WriteRune(char)
		default:
			label.WriteByte('_')
		}
		if label.Len() >= 96 {
			break
		}
	}
	clean := strings.Trim(label.String(), "._-")
	if clean == "" {
		clean = "source"
	}
	return clean + "--" + backupArchiveSourceID(source)[:12]
}

func backupArchiveTreeStats(source string, excludes []string) (int64, int64, error) {
	var sourceBytes int64
	var files int64
	err := filepath.WalkDir(source, func(path string, entry fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return errors.New("backup source could not be read")
		}
		if backupPathExcluded(path, excludes) {
			if entry.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		info, err := entry.Info()
		if err != nil {
			return errors.New("backup source could not be read")
		}
		if info.Mode().IsRegular() {
			sourceBytes += info.Size()
			files++
		} else if info.Mode()&os.ModeSymlink != 0 {
			files++
		} else if !info.IsDir() {
			return nil
		}
		return nil
	})
	if err != nil {
		return 0, 0, errors.New("backup source could not be read")
	}
	return sourceBytes, files, nil
}

func streamBackupArchiveTree(source string, excludes []string, output io.Writer) error {
	zstd, err := exec.LookPath("zstd")
	if err != nil {
		return errors.New("zstd is unavailable")
	}
	ctx, cancel := context.WithTimeout(context.Background(), backupArchiveTimeout)
	defer cancel()
	command := exec.CommandContext(ctx, zstd, "-q", "-1", "-T0", "-c")
	command.Stdout = output
	command.Stderr = io.Discard
	input, err := command.StdinPipe()
	if err != nil {
		return errors.New("backup compressor could not start")
	}
	if err := command.Start(); err != nil {
		_ = input.Close()
		return errors.New("backup compressor could not start")
	}
	tarWriter := tar.NewWriter(input)
	walkErr := writeBackupTar(tarWriter, source, excludes)
	if walkErr != nil {
		cancel()
		_ = input.Close()
		_ = command.Wait()
		return errors.New("backup source could not be archived")
	}
	if err := tarWriter.Close(); err != nil {
		cancel()
		_ = input.Close()
		_ = command.Wait()
		return errors.New("backup archive could not be finalized")
	}
	if err := input.Close(); err != nil {
		cancel()
		_ = command.Wait()
		return errors.New("backup archive could not be finalized")
	}
	if err := command.Wait(); err != nil {
		return errors.New("backup compressor failed")
	}
	return nil
}

func writeBackupTar(output *tar.Writer, source string, excludes []string) error {
	return filepath.WalkDir(source, func(path string, entry fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return errors.New("backup source could not be read")
		}
		if backupPathExcluded(path, excludes) {
			if entry.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		info, err := entry.Info()
		if err != nil {
			return errors.New("backup source could not be read")
		}
		if !info.IsDir() && !info.Mode().IsRegular() && info.Mode()&os.ModeSymlink == 0 {
			return nil
		}
		link := ""
		if info.Mode()&os.ModeSymlink != 0 {
			link, err = os.Readlink(path)
			if err != nil {
				return errors.New("backup source could not be read")
			}
		}
		header, err := tar.FileInfoHeader(info, link)
		if err != nil {
			return errors.New("backup source could not be archived")
		}
		relative, err := filepath.Rel(string(filepath.Separator), path)
		if err != nil || relative == ".." || strings.HasPrefix(relative, ".."+string(filepath.Separator)) {
			return errors.New("backup source path is invalid")
		}
		header.Name = filepath.ToSlash(relative)
		if info.IsDir() && !strings.HasSuffix(header.Name, "/") {
			header.Name += "/"
		}
		header.Uid = 0
		header.Gid = 0
		header.Uname = ""
		header.Gname = ""
		if err := output.WriteHeader(header); err != nil {
			return errors.New("backup archive output failed")
		}
		if !info.Mode().IsRegular() {
			return nil
		}
		file, err := os.Open(path)
		if err != nil {
			return errors.New("backup source could not be read")
		}
		written, copyErr := io.CopyN(output, file, info.Size())
		after, statErr := file.Stat()
		closeErr := file.Close()
		changed := copyErr != nil || written != info.Size() || statErr != nil || closeErr != nil
		if !changed {
			changed = after.Size() != info.Size() || !after.ModTime().Equal(info.ModTime())
		}
		if changed {
			return errors.New("backup source changed while being archived")
		}
		return nil
	})
}

func archiveSourcePayload(sourceID string) ([]byte, error) {
	if len(sourceID) != 24 {
		return nil, errors.New("invalid backup source ID")
	}
	for _, char := range sourceID {
		if !((char >= '0' && char <= '9') || (char >= 'a' && char <= 'f')) {
			return nil, errors.New("invalid backup source ID")
		}
	}
	return json.Marshal(BackupArchiveStreamIn{SourceID: sourceID})
}
