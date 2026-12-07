package localui

import (
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"os/exec"
	"runtime"
	"sync"

	"agy-helper/internal/autostart"
	"agy-helper/internal/config"
	"agy-helper/internal/reporter"
	"agy-helper/internal/updater"
)

//go:embed ui.html
var uiHTML []byte

// WindowController abstracts native desktop window operations without importing desktopwin.
type WindowController interface {
	Show()
	Hide()
	Toggle()
	SetTopmost(bool)
	IsTopmost() bool
	SetCompact(bool)
	IsCompact() bool
	SetTheme(string)
	IsNative() bool
}

type Server struct {
	engine *reporter.Engine
	addr   string
	ln     net.Listener

	winMu sync.RWMutex
	win   WindowController

	updMu   sync.RWMutex
	upd     *updater.Updater
	quitFn  func()
	onFound func(updater.CheckResult)
}

func (s *Server) SetWindow(w WindowController) {
	s.winMu.Lock()
	s.win = w
	s.winMu.Unlock()
}

func (s *Server) getWindow() WindowController {
	s.winMu.RLock()
	w := s.win
	s.winMu.RUnlock()
	return w
}

func (s *Server) SetUpdater(u *updater.Updater) {
	s.updMu.Lock()
	s.upd = u
	s.updMu.Unlock()
}

func (s *Server) GetUpdater() *updater.Updater {
	s.updMu.RLock()
	u := s.upd
	s.updMu.RUnlock()
	return u
}

func (s *Server) SetQuit(fn func()) {
	s.updMu.Lock()
	s.quitFn = fn
	s.updMu.Unlock()
}

func (s *Server) getQuit() func() {
	s.updMu.RLock()
	fn := s.quitFn
	s.updMu.RUnlock()
	return fn
}

func (s *Server) SetOnUpdateAvailable(fn func(updater.CheckResult)) {
	s.updMu.Lock()
	s.onFound = fn
	s.updMu.Unlock()
}

func (s *Server) NotifyUpdateAvailable(res updater.CheckResult) {
	s.updMu.RLock()
	fn := s.onFound
	s.updMu.RUnlock()
	if fn != nil {
		fn(res)
	}
}

func Start(engine *reporter.Engine, preferredPort int) (*Server, error) {
	bind := fmt.Sprintf("127.0.0.1:%d", preferredPort)
	ln, err := net.Listen("tcp", bind)
	if err != nil {
		ln, err = net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			return nil, err
		}
	}
	s := &Server{
		engine: engine,
		addr:   "http://" + ln.Addr().String(),
		ln:     ln,
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = w.Write(uiHTML)
	})

	mux.HandleFunc("/api/status", func(w http.ResponseWriter, r *http.Request) {
		st := engine.GetStatus()
		type resp struct {
			reporter.LiveStatus
			Autostart bool `json:"autostart"`
		}
		writeJSON(w, 200, resp{
			LiveStatus: st,
			Autostart:  autostart.IsEnabled(),
		})
	})

	// Small, frequently polled endpoint for the current-session card.
	mux.HandleFunc("/api/live", func(w http.ResponseWriter, r *http.Request) {
		st := engine.GetStatus()
		sessions := st.LiveSessions
		if sessions == nil {
			sessions = []reporter.LiveView{}
		}
		writeJSON(w, 200, map[string]any{"sessions": sessions})
	})

	mux.HandleFunc("/api/pair", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		var body struct {
			InviteCode string `json:"invite_code"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, 400, map[string]any{"ok": false, "error": "请求格式错误"})
			return
		}
		parsed, err := config.ParseInviteCode(body.InviteCode)
		if err != nil {
			writeJSON(w, 400, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		old := engine.GetConfig()
		parsed.MachineID = old.MachineID
		parsed.NotifyOverQuota = old.NotifyOverQuota
		parsed.OverQuotaThresholdPct = old.OverQuotaThresholdPct
		parsed.NotifyReset = old.NotifyReset
		parsed.AgyPath = old.AgyPath
		parsed.AgyProxy = old.AgyProxy
		parsed.QuotaSampling = old.QuotaSampling
		parsed.ContextLimits = old.ContextLimits
		if err := engine.UpdateConfig(parsed); err != nil {
			writeJSON(w, 500, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		// Enable autostart cleanly on first pairing (best effort)
		_ = autostart.SetEnabled(true)
		syncErr := engine.SyncOnce()
		if syncErr != nil {
			writeJSON(w, 200, map[string]any{"ok": true, "warning": syncErr.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/sync", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false})
			return
		}
		err := engine.SyncOnce()
		if err != nil {
			writeJSON(w, 200, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/prefs", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false})
			return
		}
		var body struct {
			Autostart             bool `json:"autostart"`
			NotifyOverQuota       bool `json:"notify_over_quota"`
			OverQuotaThresholdPct int  `json:"over_quota_threshold_pct"`
			NotifyReset           bool `json:"notify_reset"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, 400, map[string]any{"ok": false})
			return
		}
		_ = autostart.SetEnabled(body.Autostart)
		cfg := engine.GetConfig()
		cfg.NotifyOverQuota = body.NotifyOverQuota
		if body.OverQuotaThresholdPct >= 50 && body.OverQuotaThresholdPct <= 150 {
			cfg.OverQuotaThresholdPct = body.OverQuotaThresholdPct
		}
		cfg.NotifyReset = body.NotifyReset
		_ = engine.UpdateConfig(cfg)
		writeJSON(w, 200, map[string]any{"ok": true})
	})

	mux.HandleFunc("/api/window", func(w http.ResponseWriter, r *http.Request) {
		wc := s.getWindow()
		snapshot := func() map[string]any {
			if wc == nil {
				return map[string]any{"ok": true, "native": false, "topmost": false, "compact": false}
			}
			return map[string]any{
				"ok":      true,
				"native":  wc.IsNative(),
				"topmost": wc.IsTopmost(),
				"compact": wc.IsCompact(),
			}
		}
		if r.Method == http.MethodGet {
			writeJSON(w, 200, snapshot())
			return
		}
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		var body struct {
			Action string `json:"action"`
			Value  *bool  `json:"value"`
			Theme  string `json:"theme"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, 400, map[string]any{"ok": false, "error": "invalid json"})
			return
		}
		if wc != nil {
			switch body.Action {
			case "toggle_topmost":
				wc.SetTopmost(!wc.IsTopmost())
			case "set_topmost":
				if body.Value != nil {
					wc.SetTopmost(*body.Value)
				}
			case "toggle_compact":
				wc.SetCompact(!wc.IsCompact())
			case "set_compact":
				if body.Value != nil {
					wc.SetCompact(*body.Value)
				}
			case "hide":
				wc.Hide()
			case "show":
				wc.Show()
			case "theme":
				wc.SetTheme(body.Theme)
			default:
				writeJSON(w, 400, map[string]any{"ok": false, "error": "unknown action"})
				return
			}
		}
		writeJSON(w, 200, snapshot())
	})

	mux.HandleFunc("/api/update", func(w http.ResponseWriter, r *http.Request) {
		u := s.GetUpdater()
		if u == nil {
			writeJSON(w, 200, updater.Status{State: updater.StateIdle})
			return
		}
		writeJSON(w, 200, u.Status())
	})

	mux.HandleFunc("/api/update/check", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false})
			return
		}
		u := s.GetUpdater()
		if u == nil {
			writeJSON(w, 200, map[string]any{"ok": false, "error": "更新器未启用"})
			return
		}
		res, err := u.Check(r.Context())
		if err != nil {
			writeJSON(w, 200, map[string]any{"ok": false, "error": err.Error(), "status": u.Status()})
			return
		}
		if res.HasUpdate {
			s.NotifyUpdateAvailable(res)
		}
		writeJSON(w, 200, map[string]any{"ok": true, "status": u.Status()})
	})

	mux.HandleFunc("/api/update/apply", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false})
			return
		}
		u := s.GetUpdater()
		if u == nil {
			writeJSON(w, 200, map[string]any{"ok": false, "error": "更新器未启用"})
			return
		}
		st := u.Status()
		if st.State == updater.StateDownloading || st.State == updater.StateVerifying || st.State == updater.StateRestarting {
			writeJSON(w, 200, map[string]any{"ok": true, "status": st})
			return
		}
		quitFn := s.getQuit()
		go func() {
			_ = u.Apply(context.Background(), quitFn)
		}()
		writeJSON(w, 200, map[string]any{"ok": true, "status": u.Status()})
	})

	mux.HandleFunc("/api/transfer", func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSON(w, 405, map[string]any{"ok": false, "error": "method not allowed"})
			return
		}
		var body struct {
			Action     string  `json:"action"`
			ToMemberID int     `json:"to_member_id"`
			AmountPct  float64 `json:"amount_pct"`
			Note       string  `json:"note"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, 400, map[string]any{"ok": false, "error": "请求格式错误"})
			return
		}
		res, err := engine.SubmitTransfer(body.Action, body.ToMemberID, body.AmountPct, body.Note)
		if err != nil {
			writeJSON(w, 400, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true, "result": res})
	})

	go func() {
		_ = http.Serve(ln, mux)
	}()
	return s, nil
}

func (s *Server) URL() string {
	return s.addr
}

func (s *Server) Close() {
	if s != nil && s.ln != nil {
		_ = s.ln.Close()
	}
}

func OpenBrowser(url string) {
	switch runtime.GOOS {
	case "windows":
		_ = exec.Command("rundll32", "url.dll,FileProtocolHandler", url).Start()
	case "darwin":
		_ = exec.Command("open", url).Start()
	default:
		_ = exec.Command("xdg-open", url).Start()
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}
