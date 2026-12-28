package domain

import (
	"testing"

	"indexer/model"
)

func TestDirectVideoRename(t *testing.T) {
	old := []model.FileEntry{{Path: "/old", IsDir: 1}, {Path: "/old/8.mkv", Size: 10, Fingerprint: "a"}}
	fresh := []model.FileEntry{{Path: "/new", IsDir: 1}, {Path: "/new/8.mkv", Size: 10, Fingerprint: "a"}}
	if err := checkRenamedVideos("/old", "/new", old, fresh); err != nil {
		t.Fatal(err)
	}
	for _, bad := range [][]model.FileEntry{nil, old[:1], {old[0], old[0]}, {old[0], {Path: "/old/8.mkv", Size: 10, Fingerprint: "b"}}} {
		if checkRenamedVideos("/old", "/new", bad, fresh) == nil {
			t.Fatal("accepted mismatched old rows")
		}
	}
}

func TestDirectVideoImport(t *testing.T) {
	video := model.FileEntry{Path: "/library/title/episode.mkv", Size: 100, Fingerprint: "abc"}
	parent := model.FileEntry{Path: "/library/title", IsDir: 1}
	if _, err := directVideoPresent(nil, video); err == nil {
		t.Fatal("unindexed parent accepted")
	}
	if exists, err := directVideoPresent([]model.FileEntry{parent}, video); err != nil || exists {
		t.Fatal("new episode rejected")
	}
	if exists, err := directVideoPresent([]model.FileEntry{parent, video}, video); err != nil || !exists {
		t.Fatal("verified episode not reused")
	}
	other := video
	other.Fingerprint = "different"
	for _, rows := range [][]model.FileEntry{{parent, other}, {parent, video, video}} {
		if _, err := directVideoPresent(rows, video); err == nil {
			t.Fatal("conflicting or duplicate inventory accepted")
		}
	}
}
