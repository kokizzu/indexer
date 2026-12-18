package presentation

import (
	"errors"
	"net"
	"net/http"

	"indexer/domain"

	"github.com/gofiber/fiber/v2"
)

func mediaOpsProgressHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		out, err := d.MediaOpsStatus()
		if err != nil {
			return c.Status(http.StatusInternalServerError).JSON(fiber.Map{"error": err.Error()})
		}
		return c.JSON(out)
	}
}

func mediaOpsSyncHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		out, err := d.MediaOpsProgress()
		if err != nil {
			return c.Status(http.StatusInternalServerError).JSON(fiber.Map{"error": err.Error()})
		}
		return c.JSON(out)
	}
}

func mediaOpsStartHandler(d *domain.Domain) fiber.Handler {
	return func(c *fiber.Ctx) error {
		if !mediaOpsLoopbackPeer(c) {
			return c.Status(http.StatusForbidden).JSON(fiber.Map{"error": "loopback access required"})
		}
		out, err := d.StartMediaOpsSort()
		if errors.Is(err, domain.ErrMediaOpsRunActive) {
			return c.Status(http.StatusConflict).JSON(out)
		}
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
