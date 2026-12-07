package localui

import (
	"bytes"
	"encoding/json"
	"net/http"
	"strings"
	"testing"

	"agy-helper/internal/config"
	"agy-helper/internal/reporter"
)

type mockWindow struct {
	native  bool
	topmost bool
	compact bool
	visible bool
	theme   string
}

func (m *mockWindow) Show()              { m.visible = true }
func (m *mockWindow) Hide()              { m.visible = false }
func (m *mockWindow) Toggle()            { m.visible = !m.visible }
func (m *mockWindow) SetTopmost(on bool) { m.topmost = on }
func (m *mockWindow) IsTopmost() bool    { return m.topmost }
func (m *mockWindow) SetCompact(on bool) { m.compact = on }
func (m *mockWindow) IsCompact() bool    { return m.compact }
func (m *mockWindow) SetTheme(t string)  { m.theme = t }
func (m *mockWindow) IsNative() bool     { return m.native }

func TestLocalUIWindowAndHTML(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("USERPROFILE", t.TempDir())

	store, err := reporter.OpenStateStore()
	if err != nil {
		t.Fatalf("OpenStateStore: %v", err)
	}
	cfg := config.DefaultConfig()
	engine := reporter.NewEngine(cfg, "", store)

	srv, err := Start(engine, 0)
	if err != nil {
		t.Fatalf("Start: %v", err)
	}
	defer srv.Close()

	// Verify HTML endpoint
	resp, err := http.Get(srv.URL() + "/")
	if err != nil {
		t.Fatalf("GET /: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("GET / status = %d", resp.StatusCode)
	}
	var buf bytes.Buffer
	_, _ = buf.ReadFrom(resp.Body)
	html := buf.String()
	if !strings.Contains(html, "compact-hud") || !strings.Contains(html, "__onWinState") {
		t.Fatalf("expected redesigned desktop HUD HTML")
	}

	// Verify /api/window without WindowController attached
	r0, err := http.Get(srv.URL() + "/api/window")
	if err != nil {
		t.Fatalf("GET /api/window: %v", err)
	}
	var st0 map[string]any
	_ = json.NewDecoder(r0.Body).Decode(&st0)
	_ = r0.Body.Close()
	if st0["native"] != false {
		t.Fatalf("expected native=false before SetWindow, got %v", st0)
	}

	// Attach mock WindowController
	mw := &mockWindow{native: true, visible: true}
	srv.SetWindow(mw)

	post := func(body string) map[string]any {
		t.Helper()
		r, err := http.Post(srv.URL()+"/api/window", "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatalf("POST /api/window: %v", err)
		}
		defer r.Body.Close()
		var out map[string]any
		if err := json.NewDecoder(r.Body).Decode(&out); err != nil {
			t.Fatalf("decode: %v", err)
		}
		return out
	}

	st := post(`{"action":"toggle_topmost"}`)
	if st["native"] != true || st["topmost"] != true || !mw.topmost {
		t.Fatalf("toggle_topmost failed: %v", st)
	}

	st = post(`{"action":"set_compact","value":true}`)
	if st["compact"] != true || !mw.compact {
		t.Fatalf("set_compact failed: %v", st)
	}

	st = post(`{"action":"toggle_compact"}`)
	if st["compact"] != false || mw.compact {
		t.Fatalf("toggle_compact failed: %v", st)
	}

	st = post(`{"action":"theme","theme":"light"}`)
	if st["ok"] != true || mw.theme != "light" {
		t.Fatalf("theme failed: %v (theme=%q)", st, mw.theme)
	}

	st = post(`{"action":"hide"}`)
	if st["ok"] != true || mw.visible {
		t.Fatalf("hide failed: %v", st)
	}

	// Verify /api/prefs updates NotifyOverQuota / OverQuotaThresholdPct
	pr, err := http.Post(srv.URL()+"/api/prefs", "application/json",
		strings.NewReader(`{"autostart":false,"notify_over_quota":true,"over_quota_threshold_pct":85,"notify_reset":true}`))
	if err != nil {
		t.Fatalf("POST /api/prefs: %v", err)
	}
	pr.Body.Close()
	if got := engine.GetConfig(); !got.NotifyOverQuota || got.OverQuotaThresholdPct != 85 {
		t.Fatalf("prefs mismatch: %+v", got)
	}
}
