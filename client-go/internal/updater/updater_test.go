package updater

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"agy-helper/internal/version"
)

func TestVersionCompareAndParseSums(t *testing.T) {
	cases := []struct {
		a, b string
		want int
	}{
		{"v1.0.1", "v1.0.0", 1},
		{"v1.1.0", "v1.0.9", 1},
		{"v2.0.0", "v1.9.9", 1},
		{"v1.0.0", "v1.0.0", 0},
		{"v1.0.0", "1.0.0", 0},
		{"v1.0.0-beta.1", "v1.0.0", -1},
		{"v1.0.0", "v1.0.0-beta.1", 1},
		{"v1.0.0", "dev", 1},
		{"dev", "v1.0.0", -1},
	}
	for _, tc := range cases {
		if got := version.Compare(tc.a, tc.b); got != tc.want {
			t.Fatalf("Compare(%q, %q) = %d, want %d", tc.a, tc.b, got, tc.want)
		}
	}

	sums := "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa  agy-helper-linux-amd64\n" +
		"BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB *dist/agy-helper-windows-amd64.exe\n"
	h, ok := ParseSHA256Sums(sums, "agy-helper-windows-amd64.exe")
	if !ok || h != "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" {
		t.Fatalf("ParseSHA256Sums failed: ok=%v h=%q", ok, h)
	}
	if _, ok := ParseSHA256Sums(sums, "missing.bin"); ok {
		t.Fatal("expected missing.bin not found")
	}
}

func TestUpdaterCheckAndApply(t *testing.T) {
	assetName := AssetNameFor(runtime.GOOS, runtime.GOARCH)
	if assetName == "" {
		t.Skip("unsupported platform for asset test")
	}

	newBin := []byte("MZ\x90\x00" + string(make([]byte, 4096)))
	if runtime.GOOS == "linux" {
		copy(newBin[:4], "\x7fELF")
	} else if runtime.GOOS == "darwin" {
		copy(newBin[:4], []byte{0xcf, 0xfa, 0xed, 0xfe})
	}
	sum := sha256.Sum256(newBin)
	goodHex := hex.EncodeToString(sum[:])

	var badChecksum bool
	var notFound bool
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/repos/chengyu-guo/Family-sharing-usage/releases/latest":
			if notFound {
				http.NotFound(w, r)
				return
			}
			_ = json.NewEncoder(w).Encode(map[string]any{
				"tag_name":     "v1.2.0",
				"body":         "Bug fixes and mini HUD",
				"html_url":     srv.URL + "/release",
				"published_at": "2026-12-08T00:00:00Z",
				"assets": []map[string]any{
					{
						"name":                 assetName,
						"size":                 len(newBin),
						"browser_download_url": srv.URL + "/download/" + assetName,
					},
					{
						"name":                 "SHA256SUMS.txt",
						"size":                 128,
						"browser_download_url": srv.URL + "/download/SHA256SUMS.txt",
					},
				},
			})
		case "/download/" + assetName:
			_, _ = w.Write(newBin)
		case "/download/SHA256SUMS.txt":
			h := goodHex
			if badChecksum {
				h = "0000000000000000000000000000000000000000000000000000000000000000"
			}
			fmt.Fprintf(w, "%s  %s\n", h, assetName)
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	// 1. 404 case
	notFound = true
	u := New("v1.0.0", "chengyu-guo/Family-sharing-usage", nil)
	u.apiBase = srv.URL
	u.minBinarySize = 1024
	if _, err := u.Check(context.Background()); err == nil {
		t.Fatal("expected error on 404 release")
	}

	// 2. Check finds v1.2.0
	notFound = false
	res, err := u.Check(context.Background())
	if err != nil {
		t.Fatalf("Check: %v", err)
	}
	if !res.HasUpdate || res.LatestVersion != "v1.2.0" || res.AssetName != assetName {
		t.Fatalf("unexpected check result: %+v", res)
	}

	// 3. Bad checksum must fail without overwriting target exe
	dir := t.TempDir()
	fakeExe := filepath.Join(dir, assetName)
	origContent := []byte("ORIGINAL_BINARY_BYTES")
	if err := os.WriteFile(fakeExe, origContent, 0o755); err != nil {
		t.Fatal(err)
	}
	u.exePathOverride = fakeExe
	badChecksum = true
	if err := u.Apply(context.Background(), nil); err == nil {
		t.Fatal("expected SHA256 mismatch error")
	}
	gotOrig, _ := os.ReadFile(fakeExe)
	if string(gotOrig) != string(origContent) {
		t.Fatalf("original exe modified on checksum failure")
	}

	// 4. Good checksum succeeds and swaps binary cleanly
	badChecksum = false
	quitCalled := false
	if err := u.Apply(context.Background(), func() { quitCalled = true }); err != nil {
		t.Fatalf("Apply failed: %v", err)
	}
	if !quitCalled {
		t.Fatal("expected onQuit callback")
	}
	gotNew, err := os.ReadFile(fakeExe)
	if err != nil || string(gotNew) != string(newBin) {
		t.Fatalf("swapped binary mismatch (err=%v, len=%d)", err, len(gotNew))
	}
	if u.Status().State != StateRestarting {
		t.Fatalf("expected StateRestarting, got %s", u.Status().State)
	}
}
