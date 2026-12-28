package domain

import (
	"bytes"
	"errors"
	"io"
	"os"
	"syscall"
	"time"
)

var errBackupChanged = errors.New("backup source changed while being archived")

func openBackupFile(path string) (*os.File, error) {
	return os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
}

func backupFileStable(file *os.File, before os.FileInfo) bool {
	after, err := file.Stat()
	return err == nil && before.Size() == after.Size() && before.ModTime().Equal(after.ModTime())
}

// Retry before writing the tar header. Once a header is emitted the stream
// cannot be rewound. Keep at most one recently modified large file on disk.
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
			if info.Size() > 1<<30 || time.Since(info.ModTime()) > 24*time.Hour {
				return file, info, func() { file.Close() }, nil
			}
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
		_, copyErr := io.CopyN(dst, file, info.Size())
		stable := backupFileStable(file, info)
		closeErr := file.Close()
		if stable && copyErr == nil && closeErr == nil {
			return src, info, closeReader, nil
		}
		closeReader()
		if stable {
			return nil, nil, nil, errors.New("backup staging read or write failed")
		}
	}
	return nil, nil, nil, errBackupChanged
}
