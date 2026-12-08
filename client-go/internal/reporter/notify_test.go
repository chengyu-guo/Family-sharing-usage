package reporter

import (
	"testing"
	"time"

	"agy-helper/internal/config"
)

func floatPtr(v float64) *float64 { return &v }

func TestEvaluatePersonalOverQuota(t *testing.T) {
	now := time.Date(2026, 12, 7, 10, 0, 0, 0, time.UTC)

	// 1. Low shared pool (5h remaining = 10%) while personal usage (5%) is well below expected share (25%) -> 0 alerts.
	cfg := config.DefaultConfig()
	cfg.NotifyOverQuota = true
	cfg.OverQuotaThresholdPct = 100
	notified := map[string]string{}
	stLowPool := &ServerSelfStatus{
		Me: map[string]any{
			"expected_share": 0.25,
			"actual_share":   0.10,
			"share_exceeded": false,
		},
		MyQuota: []MyPoolQuota{
			{
				CanonicalGroup: "gemini",
				WindowStart:    "2026-12-01T00:00:00Z",
				H5RemainingPct: floatPtr(10),
				MyPct:          floatPtr(5),
			},
		},
	}
	if got := evaluatePersonalOverQuota(stLowPool, cfg, notified, now); len(got) != 0 {
		t.Fatalf("expected 0 alerts when shared pool is low but personal usage is under share, got %v", got)
	}

	// 2. Personal usage hits expected share (25% vs 25%) -> 1 alert, deduped in same window, fires again in next window.
	stOver := &ServerSelfStatus{
		Me: map[string]any{
			"expected_share": 0.25,
		},
		MyQuota: []MyPoolQuota{
			{
				CanonicalGroup: "gemini",
				WindowStart:    "2026-12-01T00:00:00Z",
				MyPct:          floatPtr(26.4),
			},
		},
	}
	alerts := evaluatePersonalOverQuota(stOver, cfg, notified, now)
	if len(alerts) != 1 {
		t.Fatalf("expected 1 alert when exceeding expected share, got %d: %v", len(alerts), alerts)
	}
	if alerts := evaluatePersonalOverQuota(stOver, cfg, notified, now.Add(5*time.Minute)); len(alerts) != 0 {
		t.Fatalf("expected deduplicated 0 alerts within same window, got %v", alerts)
	}
	stOver.MyQuota[0].WindowStart = "2026-12-08T00:00:00Z"
	if alerts := evaluatePersonalOverQuota(stOver, cfg, notified, now.Add(24*time.Hour)); len(alerts) != 1 {
		t.Fatalf("expected new alert after window reset, got %v", alerts)
	}

	// 3. Custom early threshold (80% of 25% = 20%) triggers at 20.5%.
	cfgEarly := config.DefaultConfig()
	cfgEarly.NotifyOverQuota = true
	cfgEarly.OverQuotaThresholdPct = 80
	earlyNotified := map[string]string{}
	stEarly := &ServerSelfStatus{
		Me: map[string]any{
			"expected_share": 0.25,
		},
		MyQuota: []MyPoolQuota{
			{
				CanonicalGroup: "claude_gpt",
				WindowStart:    "2026-12-01T00:00:00Z",
				MyPct:          floatPtr(20.5),
			},
		},
	}
	if alerts := evaluatePersonalOverQuota(stEarly, cfgEarly, earlyNotified, now); len(alerts) != 1 {
		t.Fatalf("expected 1 alert at 80%% threshold (20.5%% >= 20%%), got %v", alerts)
	}

	// 4. Uncalibrated fallback: share_exceeded=false -> 0 alerts; share_exceeded=true -> 1 alert per day.
	fbNotified := map[string]string{}
	stUncalOk := &ServerSelfStatus{
		Me: map[string]any{
			"expected_share": 0.25,
			"actual_share":   0.22,
			"share_exceeded": false,
		},
	}
	if alerts := evaluatePersonalOverQuota(stUncalOk, cfg, fbNotified, now); len(alerts) != 0 {
		t.Fatalf("expected 0 alerts when uncalibrated share_exceeded=false, got %v", alerts)
	}

	stUncalOver := &ServerSelfStatus{
		Me: map[string]any{
			"expected_share": 0.25,
			"actual_share":   0.40,
			"share_exceeded": true,
		},
	}
	if alerts := evaluatePersonalOverQuota(stUncalOver, cfg, fbNotified, now); len(alerts) != 1 {
		t.Fatalf("expected 1 alert when uncalibrated share_exceeded=true, got %v", alerts)
	}
	if alerts := evaluatePersonalOverQuota(stUncalOver, cfg, fbNotified, now.Add(time.Hour)); len(alerts) != 0 {
		t.Fatalf("expected deduplicated 0 alerts on same UTC day, got %v", alerts)
	}
	if alerts := evaluatePersonalOverQuota(stUncalOver, cfg, fbNotified, now.Add(24*time.Hour)); len(alerts) != 1 {
		t.Fatalf("expected 1 alert on next UTC day, got %v", alerts)
	}
}

func TestEvaluatePersonalOverQuota7d(t *testing.T) {
	now := time.Date(2026, 12, 8, 10, 0, 0, 0, time.UTC)
	cfg := config.DefaultConfig()
	cfg.NotifyOverQuota = true
	cfg.OverQuotaThresholdPct = 100
	notified := map[string]string{}
	st := func(used, allowance float64) *ServerSelfStatus {
		return &ServerSelfStatus{
			Me: map[string]any{"expected_share": 0.25, "share_exceeded": used > allowance},
			MyQuota: []MyPoolQuota{{
				CanonicalGroup:      "gemini",
				WindowStart:         now.Format(time.RFC3339), // rolling: changes every call, must not re-alert
				MyPct:               floatPtr(1),              // since-reset view says fine; the 7-day check wins
				Share7dUsedPct:      floatPtr(used),
				Share7dAllowancePct: floatPtr(allowance),
			}},
		}
	}
	if got := evaluatePersonalOverQuota(st(30, 25), cfg, notified, now); len(got) != 1 {
		t.Fatalf("expected 1 alert at 30%% of a 25%% allowance, got %v", got)
	}
	if got := evaluatePersonalOverQuota(st(31, 25), cfg, notified, now.Add(time.Hour)); len(got) != 0 {
		t.Fatalf("expected no repeat alert while still over, got %v", got)
	}
	// An early reset raises the 7-day total (allowance 32.5%): back under, then over again -> alerts again.
	if got := evaluatePersonalOverQuota(st(28, 32.5), cfg, notified, now.Add(2*time.Hour)); len(got) != 0 {
		t.Fatalf("expected 0 alerts under the raised allowance, got %v", got)
	}
	if got := evaluatePersonalOverQuota(st(33, 32.5), cfg, notified, now.Add(3*time.Hour)); len(got) != 1 {
		t.Fatalf("expected a new alert after dropping below and exceeding again, got %v", got)
	}
}
