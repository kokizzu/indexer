package presentation

import (
	"bufio"
	"log"
	"net/http"

	"indexer/domain"

	"github.com/gofiber/fiber/v2"
)

func backupArchiveSourcesHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		manifest, rc := d.BackupArchiveManifestResult()
		if rc.HasError() {
			return c.Status(http.StatusServiceUnavailable).JSON(fiber.Map{"error": "backup archive sources are unavailable"})
		}
		return c.JSON(manifest)
	}
}

func backupArchiveStreamHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		sourceID := c.Params("sourceID")
		if !validBackupArchiveSourceID(sourceID) {
			return c.Status(http.StatusBadRequest).JSON(fiber.Map{"error": "backup archive source is invalid"})
		}
		c.Set(fiber.HeaderContentType, "application/zstd")
		c.Set("Cache-Control", "no-store")
		c.Context().SetBodyStreamWriter(func(output *bufio.Writer) {
			if err := d.BackupArchiveStreamResult(sourceID, output); err != nil {
				log.Print("backup archive stream failed")
			}
		})
		return nil
	}
}

func validBackupArchiveSourceID(sourceID string) bool {
	if len(sourceID) != 24 {
		return false
	}
	for _, char := range sourceID {
		if !((char >= '0' && char <= '9') || (char >= 'a' && char <= 'f')) {
			return false
		}
	}
	return true
}
