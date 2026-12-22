package mediamount

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
)

type Expectation struct {
	Mountpoint string `json:"mountpoint"`
	Source     string `json:"source,omitempty"`
	UUID       string `json:"uuid,omitempty"`
	Filesystem string `json:"filesystem"`
}

type Manifest struct {
	Version int           `json:"version"`
	Mounts  []Expectation `json:"mounts"`
}

type Status struct {
	Mountpoint string `json:"mountpoint"`
	Filesystem string `json:"filesystem"`
	MountID    string `json:"mountId"`
	Device     string `json:"device"`
	ReadOnly   bool   `json:"readOnly"`
}

type mountEntry struct {
	ID         string
	Device     string
	Mountpoint string
	Options    map[string]bool
	Filesystem string
	Source     string
	Super      map[string]bool
}

type Guard struct {
	ManifestPath  string
	MountInfoPath string
}

type PinnedPath struct {
	file   *os.File
	guard  Guard
	status Status
}

func New(manifestPath string) Guard {
	return Guard{ManifestPath: manifestPath, MountInfoPath: "/proc/self/mountinfo"}
}

func (g Guard) Enabled() bool {
	return strings.TrimSpace(g.ManifestPath) != ""
}

func (g Guard) Check(path string, write bool) (Status, error) {
	path = filepath.Clean(strings.TrimSpace(path))
	if !filepath.IsAbs(path) || path == string(filepath.Separator) || path == "." {
		return Status{}, fmt.Errorf("media path must be an absolute non-root path")
	}
	manifest, err := g.loadManifest()
	if err != nil {
		return Status{}, err
	}
	resolved, err := resolveMediaPath(path)
	if err != nil {
		return Status{}, fmt.Errorf("media path cannot be resolved: %s: %w", path, err)
	}
	lexicalExpectation, lexicalOK := matchExpectation(manifest.Mounts, path)
	targetExpectation, targetOK := matchExpectation(manifest.Mounts, resolved)
	if !targetOK {
		return Status{}, fmt.Errorf("media path resolves outside configured mounts: %s", path)
	}
	entries, err := g.readMountInfo()
	if err != nil {
		return Status{}, fmt.Errorf("read active mount table: %w", err)
	}
	expectations := []Expectation{targetExpectation}
	if lexicalOK && lexicalExpectation.Mountpoint != targetExpectation.Mountpoint {
		expectations = append(expectations, lexicalExpectation)
	}
	var targetEntry mountEntry
	for _, expectation := range expectations {
		entry, err := selectMount(entries, expectation)
		if err != nil {
			return Status{}, err
		}
		if err := checkAccessMode(entry, write); err != nil {
			return Status{}, err
		}
		if err := verifyMountRoot(expectation, entry); err != nil {
			return Status{}, err
		}
		if expectation.Mountpoint == targetExpectation.Mountpoint {
			targetEntry = entry
		}
	}
	if err := verifyPathAccess(resolved, targetExpectation, targetEntry, write); err != nil {
		return Status{}, err
	}
	return Status{
		Mountpoint: targetExpectation.Mountpoint,
		Filesystem: targetEntry.Filesystem,
		MountID:    targetEntry.ID,
		Device:     targetEntry.Device,
		ReadOnly:   targetEntry.ReadOnly(),
	}, nil
}

func (g Guard) Pin(path string, write bool) (*PinnedPath, error) {
	status, err := g.Check(path, write)
	if err != nil {
		return nil, err
	}
	fd, err := syscall.Open(status.Mountpoint, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_CLOEXEC, 0)
	if err != nil {
		return nil, fmt.Errorf("open verified mountpoint %s: %w", status.Mountpoint, err)
	}
	file := os.NewFile(uintptr(fd), status.Mountpoint)
	if file == nil {
		_ = syscall.Close(fd)
		return nil, fmt.Errorf("open verified mountpoint %s: invalid descriptor", status.Mountpoint)
	}
	if err := verifyPinnedDevice(file, status.Device); err != nil {
		_ = file.Close()
		return nil, err
	}
	current, err := g.Check(path, write)
	if err != nil {
		_ = file.Close()
		return nil, err
	}
	if current.MountID != status.MountID || current.Device != status.Device || current.Mountpoint != status.Mountpoint {
		_ = file.Close()
		return nil, fmt.Errorf("mount changed while pinning %s", status.Mountpoint)
	}
	return &PinnedPath{file: file, guard: g, status: status}, nil
}

func (p *PinnedPath) Status() Status {
	if p == nil {
		return Status{}
	}
	return p.status
}

func (p *PinnedPath) Resolve(path string) (string, error) {
	if p == nil || p.file == nil {
		return "", errors.New("mount pin is closed")
	}
	resolved, err := resolveMediaPath(filepath.Clean(strings.TrimSpace(path)))
	if err != nil {
		return "", fmt.Errorf("media path cannot be resolved under pinned mount: %w", err)
	}
	rel, err := filepath.Rel(p.status.Mountpoint, resolved)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) || filepath.IsAbs(rel) {
		return "", fmt.Errorf("path is outside pinned mountpoint %s", p.status.Mountpoint)
	}
	return filepath.Join("/proc/self/fd", strconv.Itoa(int(p.file.Fd())), rel), nil
}

func (p *PinnedPath) Recheck(path string, write bool) error {
	if p == nil || p.file == nil {
		return errors.New("mount pin is closed")
	}
	if err := verifyPinnedDevice(p.file, p.status.Device); err != nil {
		return err
	}
	current, err := p.guard.Check(path, write)
	if err != nil {
		return err
	}
	if current.MountID != p.status.MountID || current.Device != p.status.Device ||
		current.Mountpoint != p.status.Mountpoint || current.Filesystem != p.status.Filesystem {
		return fmt.Errorf("mount identity changed at %s", p.status.Mountpoint)
	}
	return nil
}

func (p *PinnedPath) Close() error {
	if p == nil || p.file == nil {
		return nil
	}
	err := p.file.Close()
	p.file = nil
	return err
}

func (g Guard) loadManifest() (Manifest, error) {
	path := strings.TrimSpace(g.ManifestPath)
	if path == "" {
		return Manifest{}, errors.New("media mount expectation manifest is not configured")
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return Manifest{}, fmt.Errorf("media mount expectation manifest unavailable: %s", path)
	}
	var manifest Manifest
	if err := json.Unmarshal(raw, &manifest); err != nil {
		return Manifest{}, fmt.Errorf("invalid media mount expectation manifest: %s", path)
	}
	if manifest.Version != 1 || len(manifest.Mounts) == 0 {
		return Manifest{}, fmt.Errorf("invalid media mount expectation manifest version or empty mounts: %s", path)
	}
	seen := map[string]bool{}
	for i := range manifest.Mounts {
		item := &manifest.Mounts[i]
		item.Mountpoint = filepath.Clean(strings.TrimSpace(item.Mountpoint))
		item.Source = strings.TrimSpace(item.Source)
		item.UUID = strings.TrimSpace(item.UUID)
		item.Filesystem = strings.TrimSpace(item.Filesystem)
		if !filepath.IsAbs(item.Mountpoint) || item.Mountpoint == string(filepath.Separator) || item.Filesystem == "" ||
			(item.Source == "") == (item.UUID == "") || seen[item.Mountpoint] {
			return Manifest{}, fmt.Errorf("invalid or duplicate mount expectation for %s", item.Mountpoint)
		}
		seen[item.Mountpoint] = true
	}
	return manifest, nil
}

func (g Guard) readMountInfo() ([]mountEntry, error) {
	path := g.MountInfoPath
	if path == "" {
		path = "/proc/self/mountinfo"
	}
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	return parseMountInfo(file)
}

func parseMountInfo(reader io.Reader) ([]mountEntry, error) {
	out := make([]mountEntry, 0, 32)
	scanner := bufio.NewScanner(reader)
	for scanner.Scan() {
		fields := strings.Fields(scanner.Text())
		separator := -1
		for i, field := range fields {
			if field == "-" {
				separator = i
				break
			}
		}
		if separator < 6 || separator+3 >= len(fields) {
			return nil, errors.New("malformed mountinfo row")
		}
		out = append(out, mountEntry{
			ID:         fields[0],
			Device:     fields[2],
			Mountpoint: unescapeMountField(fields[4]),
			Options:    parseOptions(fields[5]),
			Filesystem: fields[separator+1],
			Source:     unescapeMountField(fields[separator+2]),
			Super:      parseOptions(fields[separator+3]),
		})
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return out, nil
}

func selectMount(entries []mountEntry, expectation Expectation) (mountEntry, error) {
	active := make([]mountEntry, 0, 1)
	for _, entry := range entries {
		if entry.Mountpoint == expectation.Mountpoint && entry.Filesystem != "autofs" {
			active = append(active, entry)
		}
	}
	if len(active) != 1 {
		return mountEntry{}, fmt.Errorf("expected one active mount at %s; found %d", expectation.Mountpoint, len(active))
	}
	entry := active[0]
	if entry.Filesystem != expectation.Filesystem {
		return mountEntry{}, fmt.Errorf("filesystem identity mismatch at %s", expectation.Mountpoint)
	}
	if expectation.Source != "" && entry.Source != expectation.Source {
		return mountEntry{}, fmt.Errorf("mount source identity mismatch at %s", expectation.Mountpoint)
	}
	if expectation.UUID != "" {
		device, err := deviceForUUID(expectation.UUID)
		if err != nil || device != entry.Device {
			return mountEntry{}, fmt.Errorf("block-device identity mismatch at %s", expectation.Mountpoint)
		}
	}
	return entry, nil
}

func (entry mountEntry) ReadOnly() bool {
	return entry.Options["ro"] || entry.Super["ro"]
}

func checkAccessMode(entry mountEntry, write bool) error {
	if write && entry.ReadOnly() {
		return fmt.Errorf("mount is read-only for a write at %s", entry.Mountpoint)
	}
	return nil
}

func verifyMountRoot(expectation Expectation, entry mountEntry) error {
	info, err := os.Stat(expectation.Mountpoint)
	if err != nil {
		return fmt.Errorf("verified mountpoint is inaccessible: %s", expectation.Mountpoint)
	}
	if !info.IsDir() {
		return fmt.Errorf("verified mountpoint is not a directory: %s", expectation.Mountpoint)
	}
	device, ok := info.Sys().(*syscall.Stat_t)
	if !ok || formatDevice(device.Dev) != entry.Device {
		return fmt.Errorf("mounted filesystem does not match its active mount entry at %s", expectation.Mountpoint)
	}
	return nil
}

func verifyPathAccess(path string, expectation Expectation, entry mountEntry, write bool) error {
	rel, err := filepath.Rel(expectation.Mountpoint, path)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) || filepath.IsAbs(rel) {
		return fmt.Errorf("path escapes expected mountpoint %s", expectation.Mountpoint)
	}
	probe := path
	for {
		if _, statErr := os.Lstat(probe); statErr == nil {
			break
		}
		if probe == expectation.Mountpoint {
			return fmt.Errorf("verified mountpoint is inaccessible: %s", expectation.Mountpoint)
		}
		parent := filepath.Dir(probe)
		if parent == probe || (parent != expectation.Mountpoint && !strings.HasPrefix(parent, expectation.Mountpoint+string(filepath.Separator))) {
			return fmt.Errorf("media path has no accessible ancestor under %s", expectation.Mountpoint)
		}
		probe = parent
	}
	resolved, err := filepath.EvalSymlinks(probe)
	if err != nil {
		return fmt.Errorf("media path cannot be resolved under %s: %w", expectation.Mountpoint, err)
	}
	resolved = filepath.Clean(resolved)
	resolvedRel, err := filepath.Rel(expectation.Mountpoint, resolved)
	if err != nil || resolvedRel == ".." || strings.HasPrefix(resolvedRel, ".."+string(filepath.Separator)) || filepath.IsAbs(resolvedRel) {
		return fmt.Errorf("media path resolves outside expected mountpoint %s", expectation.Mountpoint)
	}
	info, err := os.Stat(resolved)
	if err != nil {
		return fmt.Errorf("resolved media path is inaccessible under %s", expectation.Mountpoint)
	}
	if !info.IsDir() {
		resolved = filepath.Dir(resolved)
		info, err = os.Stat(resolved)
		if err != nil {
			return fmt.Errorf("media path parent is inaccessible under %s", expectation.Mountpoint)
		}
	}
	device, ok := info.Sys().(*syscall.Stat_t)
	if !ok || formatDevice(device.Dev) != entry.Device {
		return fmt.Errorf("media path crosses a different filesystem below %s", expectation.Mountpoint)
	}
	mode := uint32(4 | 1)
	if write {
		mode |= 2
	}
	if err := syscall.Access(resolved, mode); err != nil {
		return fmt.Errorf("mount path access check failed at %s: %w", resolved, err)
	}
	return nil
}

func resolveMediaPath(path string) (string, error) {
	probe := filepath.Clean(path)
	missing := make([]string, 0)
	for {
		if _, err := os.Lstat(probe); err == nil {
			break
		} else if !os.IsNotExist(err) {
			return "", err
		}
		parent := filepath.Dir(probe)
		if parent == probe {
			return "", fmt.Errorf("no existing ancestor for %s", path)
		}
		missing = append(missing, filepath.Base(probe))
		probe = parent
	}
	resolved, err := filepath.EvalSymlinks(probe)
	if err != nil {
		return "", err
	}
	for index := len(missing) - 1; index >= 0; index-- {
		resolved = filepath.Join(resolved, missing[index])
	}
	return filepath.Clean(resolved), nil
}

func deviceForUUID(uuid string) (string, error) {
	info, err := os.Stat(filepath.Join("/dev/disk/by-uuid", uuid))
	if err != nil {
		return "", err
	}
	device, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return "", errors.New("device stat is unavailable")
	}
	return formatDevice(device.Rdev), nil
}

func verifyPinnedDevice(file *os.File, expected string) error {
	info, err := file.Stat()
	if err != nil {
		return fmt.Errorf("verify pinned mount descriptor: %w", err)
	}
	device, ok := info.Sys().(*syscall.Stat_t)
	if !ok || formatDevice(device.Dev) != expected {
		return errors.New("pinned mount descriptor no longer matches expected device")
	}
	return nil
}

func matchExpectation(expectations []Expectation, path string) (Expectation, bool) {
	best := Expectation{}
	for _, expectation := range expectations {
		if path == expectation.Mountpoint || strings.HasPrefix(path, expectation.Mountpoint+string(filepath.Separator)) {
			if len(expectation.Mountpoint) > len(best.Mountpoint) {
				best = expectation
			}
		}
	}
	return best, best.Mountpoint != ""
}

func parseOptions(value string) map[string]bool {
	out := map[string]bool{}
	for _, option := range strings.Split(value, ",") {
		out[option] = true
	}
	return out
}

func unescapeMountField(value string) string {
	value = strings.ReplaceAll(value, `\040`, " ")
	value = strings.ReplaceAll(value, `\011`, "\t")
	value = strings.ReplaceAll(value, `\012`, "\n")
	return strings.ReplaceAll(value, `\134`, `\`)
}

func formatDevice(device uint64) string {
	major := (device >> 8) & 0xfff
	major |= (device >> 32) & 0xfffff000
	minor := device & 0xff
	minor |= (device >> 12) & 0xffffff00
	return strconv.FormatUint(major, 10) + ":" + strconv.FormatUint(minor, 10)
}
