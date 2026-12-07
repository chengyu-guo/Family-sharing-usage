package reporter

import (
	"strings"
	"testing"
	"time"

	"agy-helper/internal/scanner"
)

func TestLiveLine(t *testing.T) {
	if got := (LiveStatus{}).LiveLine(); got != "当前会话：暂无" {
		t.Fatalf("empty: %q", got)
	}
	now := time.Date(2026, 12, 6, 12, 0, 0, 0, time.UTC)
	ls := scanner.LiveSession{Model: "Gemini 4 Hydrogen (Medium)", ContextTokens: 99_700, OutputRate: 363.3,
		LastActive: now.Add(-30 * time.Second).Format(time.RFC3339)}
	v := buildLiveView(ls, map[string]int64{"hydrogen": 512_000}, nil, now)
	got := LiveStatus{Live: &v}.LiveLine()
	want := "当前：Gemini 4 Hydrogen · 上下文 19.5%（99.7K） · 363 tok/s"
	if got != want {
		t.Fatalf("active:\n got %q\nwant %q", got, want)
	}
	v.Title = "Testing Orchestrator Mode Extra Long"
	got = LiveStatus{Live: &v}.LiveLine()
	want = "当前：Testing Orchest… · 上下文 19.5%（99.7K） · 363 tok/s"
	if got != want {
		t.Fatalf("active:\n got %q\nwant %q", got, want)
	}
	v.Title = ""
	v.setAge(now.Add(2 * time.Hour))
	got = LiveStatus{Live: &v}.LiveLine()
	if !strings.HasPrefix(got, "最近会话：Gemini 4 Hydrogen") || !strings.HasSuffix(got, "2 小时前") {
		t.Fatalf("inactive: %q", got)
	}
}

func TestActivitySince(t *testing.T) {
	base := time.Date(2026, 12, 6, 12, 0, 0, 0, time.UTC)
	scan := scanner.ScanResult{Sessions: []scanner.SessionUsage{{LastTS: base.Format(time.RFC3339)}}}
	if !activitySince(scan, base.Add(-time.Minute)) {
		t.Fatal("expected activity after t-1m")
	}
	if activitySince(scan, base) {
		t.Fatal("no activity strictly after base")
	}
}

func TestRunningStaysActive(t *testing.T) {
	now := time.Date(2026, 12, 6, 12, 0, 0, 0, time.UTC)
	ls := scanner.LiveSession{Running: true, LastActive: now.Add(-time.Hour).Format(time.RFC3339)}
	if v := buildLiveView(ls, nil, nil, now); !v.Active {
		t.Fatal("a running session must count as active even after a long tool call")
	}
}
