package domain

import (
	"testing"
	"time"

	"indexer/conf"
	"indexer/model"
)

func TestArrivalWorkerExclusive(t *testing.T) {
	db := t.TempDir() + "/progress.sqlite"
	first, err := lockArrivalWorker(db)
	if err != nil {
		t.Fatal(err)
	}
	defer first.Close()
	if second, err := lockArrivalWorker(db); err == nil {
		second.Close()
		t.Fatal("concurrent recovery allowed")
	}
}

func TestArrivalWorkerMountPins(t *testing.T) {
	d := arrivalDomain(conf.Config{})
	defer d.releaseMediaMountPins()
	if d.mediaMountPins == nil {
		t.Fatal("cannot retain verified mounts during decode")
	}
}

func TestArrivalItemsExactSelection(t *testing.T) {
	const scope = "/media/series"
	a, b := scope+"/S01E15.mkv", scope+"/S01E16.mkv"
	rows := []model.FileEntry{{Path: a, Size: 123, ModifiedAt: time.UnixMilli(45)}, {Path: b, Size: 234, ModifiedAt: time.UnixMilli(67)}}
	first, err := arrivalItems(scope, []string{b, a}, rows)
	if err != nil || len(first) != 2 || first[0].ID != mediaIntegrityItemID(a, 123, 45) {
		t.Fatalf("unexpected items: %+v %v", first, err)
	}
	next, err := arrivalItems(scope, []string{a, b}, rows)
	if err != nil || arrivalToken(first) != arrivalToken(next) {
		t.Fatal("unstable preview")
	}
	for _, paths := range [][]string{nil, {a, a}, {"/other/file.mkv"}, {scope + "/../series/S01E15.mkv"}, {scope + "/missing.mkv"}} {
		if _, err := arrivalItems(scope, paths, rows); err == nil {
			t.Fatalf("accepted %v", paths)
		}
	}
	if _, err := arrivalItems(scope, []string{a}, append(rows, rows[0])); err == nil {
		t.Fatal("ambiguous entry")
	}
	rows[0].ModifiedAt = rows[0].ModifiedAt.Add(time.Millisecond)
	changed, err := arrivalItems(scope, []string{a, b}, rows)
	if err != nil || arrivalToken(first) == arrivalToken(changed) {
		t.Fatal("reused stale preview")
	}
}
