package mediamount

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
)

func TestSelectMountIgnoresAutofsAndRequiresExactIdentity(t *testing.T) {
	info := strings.Join([]string{
		"40 1 0:41 / /media/kyz/sshhlashtor rw,relatime - autofs systemd-1 rw,fd=56",
		"41 40 0:83 / /media/kyz/sshhlashtor rw,nosuid - fuse.sshfs kokizzu@host:/volume/home rw,user_id=1000",
		"42 1 0:84 / /media/kyz/sshhlashtor-old rw - fuse.sshfs other@host:/volume/home rw",
	}, "\n")
	entries, err := parseMountInfo(strings.NewReader(info))
	if err != nil {
		t.Fatal(err)
	}
	got, err := selectMount(entries, Expectation{
		Mountpoint: "/media/kyz/sshhlashtor",
		Source:     "kokizzu@host:/volume/home",
		Filesystem: "fuse.sshfs",
	})
	if err != nil {
		t.Fatal(err)
	}
	if got.ID != "41" || got.Device != "0:83" {
		t.Fatalf("selected unexpected mount: %+v", got)
	}
	if _, err := selectMount(entries, Expectation{
		Mountpoint: "/media/kyz/sshhlashtor",
		Source:     "other@host:/volume/home",
		Filesystem: "fuse.sshfs",
	}); err == nil {
		t.Fatal("expected wrong mount source to fail closed")
	}
}

func TestSelectMountRejectsOnlyAutofsAndReadOnlyWrites(t *testing.T) {
	info := strings.Join([]string{
		"40 1 0:41 / /media/library rw,relatime - autofs systemd-1 rw,fd=56",
		"41 40 8:65 / /media/archive ro,nosuid - ext4 /dev/sde1 ro,errors=remount-ro",
	}, "\n")
	entries, err := parseMountInfo(strings.NewReader(info))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := selectMount(entries, Expectation{
		Mountpoint: "/media/library", Source: "systemd-1", Filesystem: "fuse.sshfs",
	}); err == nil {
		t.Fatal("expected autofs-only mount to fail closed")
	}
	entry, err := selectMount(entries, Expectation{
		Mountpoint: "/media/archive", Source: "/dev/sde1", Filesystem: "ext4",
	})
	if err != nil {
		t.Fatal(err)
	}
	if !entry.ReadOnly() {
		t.Fatalf("read-only mount not recognized: %+v", entry)
	}
	if err := checkAccessMode(entry, true); err == nil {
		t.Fatal("expected write access check to reject read-only mount")
	}
	if err := checkAccessMode(entry, false); err != nil {
		t.Fatalf("read access should be allowed on read-only mount: %v", err)
	}
}

func TestParseMountInfoUnescapesMountpoint(t *testing.T) {
	entries, err := parseMountInfo(strings.NewReader(
		"57 1 8:32 / /media/kyz/Sea\\0408TBG rw - ext4 /dev/sdc rw\n",
	))
	if err != nil {
		t.Fatal(err)
	}
	if len(entries) != 1 || entries[0].Mountpoint != "/media/kyz/Sea 8TBG" {
		t.Fatalf("mountpoint was not unescaped: %+v", entries)
	}
}

func TestVerifyPathAccessRejectsSymlinkEscapeEvenOnSameDevice(t *testing.T) {
	base := t.TempDir()
	mountpoint := filepath.Join(base, "mount")
	outside := filepath.Join(base, "outside")
	if err := os.Mkdir(mountpoint, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(outside, 0o755); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(mountpoint, "escape")
	if err := os.Symlink(outside, link); err != nil {
		t.Fatal(err)
	}
	info, err := os.Stat(mountpoint)
	if err != nil {
		t.Fatal(err)
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		t.Fatal("mount device stat unavailable")
	}
	entry := mountEntry{Mountpoint: mountpoint, Device: formatDevice(stat.Dev)}
	if err := verifyPathAccess(filepath.Join(link, "new-folder"), Expectation{Mountpoint: mountpoint}, entry, true); err == nil || !strings.Contains(err.Error(), "resolves outside") {
		t.Fatalf("same-device symlink escape was not rejected: %v", err)
	}
	inside := filepath.Join(mountpoint, "inside")
	if err := os.Mkdir(inside, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := verifyPathAccess(filepath.Join(inside, "new-folder"), Expectation{Mountpoint: mountpoint}, entry, true); err != nil {
		t.Fatalf("in-mount destination should pass: %v", err)
	}
}

func TestGuardChecksConfiguredSymlinkTargetAndPinsResolvedMount(t *testing.T) {
	base := t.TempDir()
	sourceMount := filepath.Join(base, "source-mount")
	targetMount := filepath.Join(base, "target-mount")
	targetDir := filepath.Join(targetMount, "_ws2sort")
	if err := os.MkdirAll(filepath.Join(sourceMount, "Downloads"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(targetDir, 0o755); err != nil {
		t.Fatal(err)
	}
	alias := filepath.Join(sourceMount, "Downloads", "_ws2sort")
	if err := os.Symlink(targetDir, alias); err != nil {
		t.Fatal(err)
	}

	info, err := os.Stat(sourceMount)
	if err != nil {
		t.Fatal(err)
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		t.Fatal("source mount device stat unavailable")
	}
	device := formatDevice(stat.Dev)
	targetInfo, err := os.Stat(targetMount)
	if err != nil {
		t.Fatal(err)
	}
	targetStat, ok := targetInfo.Sys().(*syscall.Stat_t)
	if !ok || formatDevice(targetStat.Dev) != device {
		t.Fatal("test mounts are not on the same fixture filesystem")
	}

	manifestPath := filepath.Join(base, "mounts.json")
	manifest := Manifest{Version: 1, Mounts: []Expectation{
		{Mountpoint: sourceMount, Source: "test-source-a", Filesystem: "ext4"},
		{Mountpoint: targetMount, Source: "test-source-b", Filesystem: "ext4"},
	}}
	manifestBytes, err := json.Marshal(manifest)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(manifestPath, manifestBytes, 0o600); err != nil {
		t.Fatal(err)
	}
	mountInfoPath := filepath.Join(base, "mountinfo")
	mountInfo := strings.Join([]string{
		"50 1 " + device + " / " + sourceMount + " rw - ext4 test-source-a rw",
		"51 1 " + device + " / " + targetMount + " rw - ext4 test-source-b rw",
	}, "\n")
	if err := os.WriteFile(mountInfoPath, []byte(mountInfo), 0o600); err != nil {
		t.Fatal(err)
	}
	guard := Guard{ManifestPath: manifestPath, MountInfoPath: mountInfoPath}

	status, err := guard.Check(filepath.Join(alias, "new-folder"), true)
	if err != nil {
		t.Fatal(err)
	}
	if status.Mountpoint != targetMount {
		t.Fatalf("alias should resolve to target mount %s, got %+v", targetMount, status)
	}

	pin, err := guard.Pin(alias, true)
	if err != nil {
		t.Fatal(err)
	}
	defer pin.Close()
	pinned, err := pin.Resolve(alias)
	if err != nil {
		t.Fatal(err)
	}
	expectedPrefix := filepath.Join("/proc/self/fd", strconv.Itoa(int(pin.file.Fd()))) + string(filepath.Separator)
	if !strings.HasPrefix(pinned, expectedPrefix) {
		t.Fatalf("resolved alias is not anchored to target mount descriptor: %s", pinned)
	}
	resolved, err := filepath.EvalSymlinks(pinned)
	if err != nil {
		t.Fatal(err)
	}
	if resolved != targetDir {
		t.Fatalf("pinned alias target=%s want=%s", resolved, targetDir)
	}

	externalAlias := filepath.Join(base, "sea8TB-downloads")
	if err := os.Symlink(targetDir, externalAlias); err != nil {
		t.Fatal(err)
	}
	status, err = guard.Check(externalAlias, false)
	if err != nil || status.Mountpoint != targetMount {
		t.Fatalf("external alias to configured target should pass: status=%+v err=%v", status, err)
	}

	outside := filepath.Join(base, "outside")
	if err := os.Mkdir(outside, 0o755); err != nil {
		t.Fatal(err)
	}
	unsafeAlias := filepath.Join(sourceMount, "Downloads", "outside")
	if err := os.Symlink(outside, unsafeAlias); err != nil {
		t.Fatal(err)
	}
	if _, err := guard.Check(unsafeAlias, true); err == nil || !strings.Contains(err.Error(), "resolves outside configured mounts") {
		t.Fatalf("symlink outside configured mounts was accepted: %v", err)
	}
}
