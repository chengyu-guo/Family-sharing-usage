//go:build windows

package desktopwin

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestDesktopWinLifecycle(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	t.Setenv("USERPROFILE", t.TempDir())

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html")
		_, _ = w.Write([]byte(`<!doctype html><html><body><script>window.__onWinState=function(){};</script></body></html>`))
	}))
	defer srv.Close()

	m := Start(srv.URL, false, nil)
	defer m.Quit()

	if !m.IsNative() {
		t.Skip("WebView2 runtime unavailable in this environment")
	}

	m.Show()
	m.SetTopmost(true)
	if !m.IsTopmost() {
		t.Fatal("expected IsTopmost=true")
	}
	m.SetCompact(true)
	if !m.IsCompact() {
		t.Fatal("expected IsCompact=true")
	}
	m.SetTheme("light")
	m.SetTheme("dark")
	m.SetCompact(false)
	if m.IsCompact() {
		t.Fatal("expected IsCompact=false")
	}
	time.Sleep(50 * time.Millisecond)
	m.Hide()
	m.Quit()
}
