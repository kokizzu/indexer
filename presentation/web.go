package presentation

import (
	"io"
	"log"
	"net/http"
	"os"
	"strings"

	"indexer/domain"

	"github.com/gofiber/fiber/v2"
	"github.com/gofiber/fiber/v2/middleware/adaptor"
	"github.com/gofiber/fiber/v2/middleware/logger"
	"github.com/gofiber/fiber/v2/middleware/recover"
	"github.com/rs/zerolog"
)

type WebServer struct {
	Domain *domain.Domain
}

var views *Views

func (w *WebServer) App() *fiber.App {
	app := fiber.New(fiber.Config{
		ProxyHeader: "X-Real-IP",
	})
	app.Use(logger.New(logger.Config{
		Next: func(c *fiber.Ctx) bool {
			return !strings.HasPrefix(c.Path(), "/api/")
		},
	}))
	app.Use(httpErrorLogger(log.Default()))
	app.Use(recover.New())

	views = &Views{}
	views.LoadAll()

	w.WebStatic(app)
	ApiRoutes(app, w.Domain)
	app.Get("/api/media-ops/progress", mediaOpsProgressHandler(w.Domain))
	app.Post("/api/media-ops/integrity/start", mediaOpsIntegrityStartHandler(w.Domain))
	app.Post("/api/media-ops/hnime/start", mediaOpsHnimeStartHandler(w.Domain))
	app.Post("/api/media-ops/queue/pause", mediaOpsQueuePauseHandler(w.Domain))
	app.Post("/api/media-ops/hnime/replan", mediaOpsHnimeReplanHandler(w.Domain))
	app.Get("/api/media-ops/title-aliases", mediaSortTitleAliasesHandler(w.Domain))
	app.Post("/api/media-ops/start", mediaOpsStartHandler(w.Domain))
	app.Post("/api/media-ops/sync", mediaOpsSyncHandler(w.Domain))
	app.Post("/api/media-ops/library-snapshot", mediaLibrarySnapshotHandler(w.Domain))
	app.Post("/api/media-ops/record-external-move", mediaOpsExternalMoveHandler(w.Domain))
	app.Post("/api/media-ops/record-external-delete", mediaOpsExternalDeleteHandler(w.Domain))
	app.Post("/api/media-ops/check-mounts", mediaOpsMountCheckHandler(w.Domain))
	app.Get("/api/internal/backup/archive/sources", backupArchiveSourcesHandler(w.Domain))
	app.Get("/api/internal/backup/archive/:sourceID", backupArchiveStreamHandler(w.Domain))
	return app
}

func (w *WebServer) Start(_ *zerolog.Logger) {
	if err := w.Domain.StartMediaOpsWorkers(); err != nil {
		log.Printf("media-ops worker startup: %v", err)
	}
	log.Fatal(w.App().Listen(w.Domain.Cfg.Addr))
}

func (w *WebServer) Handler() http.Handler {
	return adaptor.FiberApp(w.App())
}

func (w *WebServer) handleIndex(rw http.ResponseWriter, r *http.Request) {
	if r.URL.Path != "/" {
		http.NotFound(rw, r)
		return
	}
	data, err := os.ReadFile(builtSveltePath("index.html"))
	if err != nil {
		http.Error(rw, err.Error(), http.StatusInternalServerError)
		return
	}
	rw.Header().Set("Content-Type", "text/html; charset=utf-8")
	_, _ = io.Copy(rw, strings.NewReader(string(data)))
}
