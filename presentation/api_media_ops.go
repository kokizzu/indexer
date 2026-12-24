package presentation

import (
	"errors"
	"net"
	"net/http"
	"strings"

	"indexer/domain"
	"indexer/mediaops"

	"github.com/gofiber/fiber/v2"
)

type mediaLibrarySnapshotRequest struct {
	Roots []string `json:"roots"`
}

type mediaOpsExternalMoveRequest struct {
	SourcePath       string `json:"sourcePath"`
	DestinationPath  string `json:"destinationPath"`
	DestinationScope string `json:"destinationScope"`
}

type mediaOpsMountCheckRequest struct {
	Paths []string `json:"paths"`
	Write bool     `json:"write"`
}

func mediaOpsMountCheckHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		var request mediaOpsMountCheckRequest
		if err := c.BodyParser(&request); err != nil {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "invalid media mount-check request"})
		}
		statuses, err := d.CheckMediaMounts(request.Paths, request.Write)
		if err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": err.Error()})
		}
		return c.JSON(fiber.Map{"mounts": statuses})
	}
}

func mediaLibrarySnapshotHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		var request mediaLibrarySnapshotRequest
		if err := c.BodyParser(&request); err != nil {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "invalid library snapshot request"})
		}
		if len(request.Roots) == 0 || len(request.Roots) > 64 {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "provide between 1 and 64 library roots"})
		}
		for _, root := range request.Roots {
			if strings.TrimSpace(root) == "" {
				return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "library roots must not be empty"})
			}
		}
		entries, err := d.MediaLibrarySnapshot(request.Roots)
		if errors.Is(err, domain.ErrMediaLibraryIndexRebuilding) {
			return c.Status(http.StatusConflict).JSON(fiber.Map{"error": err.Error()})
		}
		if err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": err.Error()})
		}
		return c.JSON(fiber.Map{"entries": entries})
	}
}

func mediaOpsExternalMoveHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		var request mediaOpsExternalMoveRequest
		if err := c.BodyParser(&request); err != nil {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "invalid external path-change request"})
		}
		out, err := d.RecordExternalMediaOpsMove(request.SourcePath, request.DestinationPath, request.DestinationScope)
		if err != nil {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": err.Error()})
		}
		return c.Status(http.StatusAccepted).JSON(out)
	}
}

func mediaOpsProgressHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		runID := strings.TrimSpace(c.Query("runId"))
		var out mediaops.Snapshot
		var err error
		if runID == "" {
			out, err = d.MediaOpsProgress()
		} else {
			out, err = d.MediaOpsStatusForRun(runID)
			if err == nil && out.Run.ID == "" {
				return c.Status(http.StatusNotFound).JSON(fiber.Map{"error": "media operation run not found"})
			}
		}
		if err != nil {
			return c.Status(http.StatusInternalServerError).JSON(fiber.Map{"error": err.Error()})
		}
		return c.JSON(out)
	}
}

func mediaOpsIntegrityStartHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		out, err := d.StartMediaOpsIntegrityCheck()
		if err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": err.Error()})
		}
		return c.Status(http.StatusAccepted).JSON(out)
	}
}

func mediaSortTitleAliasesHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		content, err := d.MediaSortManualTitleAliases()
		if err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": "title alias archive unavailable"})
		}
		if content == "" {
			return c.Status(http.StatusNotFound).JSON(fiber.Map{"error": "title alias archive not found"})
		}
		return c.JSON(fiber.Map{"content": content})
	}
}

func mediaOpsSyncHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		out, err := d.StartMediaOpsIndexSync()
		if err != nil {
			return c.Status(http.StatusInternalServerError).JSON(fiber.Map{"error": err.Error()})
		}
		return c.Status(http.StatusAccepted).JSON(out)
	}
}

func mediaOpsStartHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		out, err := d.StartMediaOpsSort()
		if err != nil {
			return c.Status(http.StatusInternalServerError).JSON(fiber.Map{"error": err.Error()})
		}
		return c.Status(http.StatusAccepted).JSON(out)
	}
}

func mediaOpsLoopbackPeer(c *fiber.Ctx) bool {
	conn := c.Context().Conn()
	if conn == nil || conn.RemoteAddr() == nil {
		return false
	}
	host, _, err := net.SplitHostPort(conn.RemoteAddr().String())
	if err != nil {
		return false
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}
