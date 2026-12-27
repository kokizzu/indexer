package presentation

import (
	"errors"
	"net"
	"net/http"
	"strings"

	"indexer/domain"
	"indexer/mediaops"
	"indexer/model"

	"github.com/gofiber/fiber/v2"
)

type mediaLibrarySnapshotRequest struct {
	Roots      []string `json:"roots"`
	TitleHints []string `json:"titleHints"`
}

type mediaOpsExternalMoveRequest struct {
	SourcePath       string `json:"sourcePath"`
	DestinationPath  string `json:"destinationPath"`
	DestinationScope string `json:"destinationScope"`
}

type mediaOpsExternalDeleteRequest struct {
	SourcePath string `json:"sourcePath"`
}

type mediaOpsHnimeReplanRequest struct {
	RunID string `json:"runId"`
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
		titleScoped := len(request.TitleHints) > 0
		if titleScoped && len(request.TitleHints) > model.MaxLibrarySnapshotTitleHints {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "provide no more than 512 library title hints"})
		}
		for _, root := range request.Roots {
			if strings.TrimSpace(root) == "" {
				return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "library roots must not be empty"})
			}
			if titleScoped && len(root) > model.MaxLibrarySnapshotRootBytes {
				return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "library root exceeds 4096 bytes"})
			}
		}
		for _, hint := range request.TitleHints {
			if len(hint) > model.MaxLibrarySnapshotTitleHintBytes {
				return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "library title hint exceeds 256 bytes"})
			}
		}
		var entries []model.LibraryIndexEntry
		var err error
		if titleScoped {
			entries, err = d.MediaLibrarySnapshotForTitleHints(request.Roots, request.TitleHints)
		} else {
			entries, err = d.MediaLibrarySnapshot(request.Roots)
		}
		if errors.Is(err, domain.ErrMediaLibraryIndexRebuilding) {
			return c.Status(http.StatusConflict).JSON(fiber.Map{"error": err.Error()})
		}
		if err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": err.Error()})
		}
		response := fiber.Map{"entries": entries}
		if titleScoped {
			response["titleScoped"] = true
		}
		return c.JSON(response)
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

func mediaOpsExternalDeleteHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		var request mediaOpsExternalDeleteRequest
		if err := c.BodyParser(&request); err != nil {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "invalid external deletion request"})
		}
		out, err := d.RecordExternalMediaOpsDelete(request.SourcePath)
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

func mediaOpsHnimeStartHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		out, err := d.StartMediaOpsHnimeSort()
		if err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": err.Error()})
		}
		return c.Status(http.StatusAccepted).JSON(out)
	}
}

func mediaOpsQueuePauseHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		var req struct {
			Queue  string `json:"queue"`
			Paused *bool  `json:"paused"`
		}
		if err := c.BodyParser(&req); err != nil || req.Paused == nil ||
			(req.Queue != "qbt-sort" && req.Queue != "integrity-check") {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "expected qbt-sort or integrity-check and a boolean paused value"})
		}
		if err := d.SetMediaOpsQueuePaused(req.Queue, *req.Paused); err != nil {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": "could not persist queue state"})
		}
		return c.JSON(req)
	}
}

func mediaOpsHnimeReplanHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		var request mediaOpsHnimeReplanRequest
		if err := c.BodyParser(&request); err != nil || strings.TrimSpace(request.RunID) == "" {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "an active Hnime run id is required"})
		}
		out, err := d.RequestMediaOpsHnimeReplan(request.RunID)
		if err != nil {
			return c.Status(http.StatusConflict).JSON(fiber.Map{"error": err.Error()})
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
