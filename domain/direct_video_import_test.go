package domain

import (
	"testing"

	"indexer/model"
)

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
