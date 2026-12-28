package domain

import (
	"bytes"
	"errors"
	"io"
	"os"
	"syscall"
	"time"
)

type capturedInfo struct {
	os.FileInfo
	size int64
}

func (i capturedInfo) Size() int64 { return i.size }

func openBackupFile(path string) (*os.File, error) {
	return os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
}

// Cap growing files at their initial length. Stage before emitting a header
// so truncation records only the bytes read, without inventing padding.
func backupFileReader(path string, buf *bytes.Buffer, open func(string) (*os.File, error)) (io.Reader, os.FileInfo, func(), error) {
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			time.Sleep(time.Duration(attempt) * 50 * time.Millisecond)
		}
		file, err := open(path)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, nil, nil, errors.New("backup file open failed")
		}
		info, err := file.Stat()
		if err != nil || !info.Mode().IsRegular() {
			file.Close()
			return nil, nil, nil, errors.New("backup file type changed")
		}
		buf.Reset()
		var dst io.Writer = buf
		var src io.Reader = buf
		closeReader := func() {}
		if info.Size() > 8<<20 {
			tmp, err := os.CreateTemp("", ".indexer-backup-*")
			if err != nil || os.Remove(tmp.Name()) != nil {
				file.Close()
				if tmp != nil {
					tmp.Close()
				}
				return nil, nil, nil, errors.New("backup staging unavailable")
			}
			dst = tmp
			src = io.NewSectionReader(tmp, 0, info.Size())
			closeReader = func() { tmp.Close() }
		}
		n, copyErr := io.Copy(dst, io.LimitReader(file, info.Size()))
		closeErr := file.Close()
		if copyErr != nil || closeErr != nil {
			closeReader()
			return nil, nil, nil, errors.New("backup staging read or write failed")
		}
		return src, capturedInfo{info, n}, closeReader, nil
	}
	return nil, nil, nil, errors.New("backup file disappeared")
}
