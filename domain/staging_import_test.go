package domain

import (
	"os"
	"path/filepath"
	"testing"
)

func TestStagingImport(t *testing.T) {
	var d Domain
	d.Cfg.MoviesExts = []string{"mkv"}
	root := filepath.Join(t.TempDir(), "_es2sort")
	d.Cfg.UnsortedRoots = []string{root}
	if !d.stagingRoot(root) || d.stagingRoot(root+"/.") || d.stagingRoot(root+"/show") || d.stagingRoot("/unknown/_es2sort") {
		t.Fatal("expected only the configured staging root")
	}
	show := filepath.Join(root, "Show")
	if err := os.MkdirAll(show, 0700); err != nil {
		t.Fatal(err)
	}
	video := filepath.Join(show, "episode.mkv")
	write := func(s string) {
		t.Helper()
		if err := os.WriteFile(video, []byte(s), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write("first")
	first, err := d.stagingPlan(root, root)
	if err != nil || len(first.Entries) != 3 {
		t.Fatalf("nested preview: %+v %v", first, err)
	}
	write("changed")
	next, err := d.stagingPlan(root, root)
	if err != nil || first.Digest == next.Digest {
		t.Fatal("changed preview not detected", err)
	}
	write("")
	if _, err := d.stagingPlan(root, root); err == nil {
		t.Fatal("accepted empty video")
	}
	write("first")
	if err := os.Symlink(video, video+".mkv"); err != nil {
		t.Fatal(err)
	}
	if _, err := d.stagingPlan(root, root); err == nil {
		t.Fatal("accepted symlink")
	}
}
