package domain

import (
	"archive/tar"
	"bytes"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"
)

type mutateOnHeader struct {
	bytes.Buffer
	change func()
}

func (w *mutateOnHeader) Write(p []byte) (int, error) {
	if len(p) > 0 && w.change != nil {
		w.change()
		w.change = nil
	}
	return w.Buffer.Write(p)
}

func TestBackupArchiveLiveFile(t *testing.T) {
	for _, op := range []string{"grow", "shrink", "touch"} {
		t.Run(op, func(t *testing.T) {
			root := t.TempDir()
			t.Setenv("TMPDIR", root)
			path := filepath.Join(root, "live")
			const size = 9 << 20
			if err := os.WriteFile(path, []byte("original"), 0600); err != nil {
				t.Fatal(err)
			}
			if err := os.Truncate(path, size); err != nil {
				t.Fatal(err)
			}
			old := time.Now().Add(-48 * time.Hour)
			if err := os.Chtimes(path, old, old); err != nil {
				t.Fatal(err)
			}
			w := &mutateOnHeader{change: func() {
				var err error
				switch op {
				case "grow":
					err = os.Truncate(path, size+100)
				case "shrink":
					err = os.Truncate(path, 0)
				case "touch":
					err = os.Chtimes(path, time.Now(), time.Now())
				}
				if err != nil {
					t.Fatal(err)
				}
			}}
			tw := tar.NewWriter(w)
			if err := new(Domain).writeBackupTar(tw, path, nil); err != nil {
				t.Fatal(err)
			}
			if err := tw.Close(); err != nil {
				t.Fatal(err)
			}
			tr := tar.NewReader(&w.Buffer)
			h, err := tr.Next()
			if err != nil || h.Size != size {
				t.Fatal("wrong captured size")
			}
			head := make([]byte, 8)
			if _, err := io.ReadFull(tr, head); err != nil || string(head) != "original" {
				t.Fatal("lost original bytes")
			}
			if _, err := tr.Next(); err != io.EOF {
				t.Fatal(err)
			}
		})
	}
}
