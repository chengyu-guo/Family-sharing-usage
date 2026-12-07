package scanner

import (
	"testing"
	"time"
)

func TestResolveModelNameAndPoolClassification(t *testing.T) {
	if got := ResolveModelName(1532, nil); got != "Gemini 4 Neon (High)" {
		t.Fatalf("expected Gemini 4 Neon (High), got %s", got)
	}
	// No ±1000 aliasing: 532 is a different (unknown) enum.
	if got := ResolveModelName(532, nil); got != "enum-532" {
		t.Fatalf("expected enum-532, got %s", got)
	}
	dyn := map[int]string{1999: "custom-model"}
	if got := ResolveModelName(1999, dyn); got != "custom-model" {
		t.Fatalf("expected custom-model from dynamic map, got %s", got)
	}
	if got := ResolveModelName(1532, map[int]string{1532: "override"}); got != "override" {
		t.Fatalf("dynamic map must win over built-in, got %s", got)
	}
	if got := ResolveModelName(8888, nil); got != "enum-8888" {
		t.Fatalf("expected enum-8888, got %s", got)
	}
	if ClassifyPoolGroup("Claude Opus 5.5") != "claude_gpt" {
		t.Fatalf("expected claude_gpt")
	}
	if ClassifyPoolGroup("Gemini 4 Hydrogen (XHigh)") != "gemini" {
		t.Fatalf("expected gemini")
	}
}

func TestOrchestratorPoolFollowsCommander(t *testing.T) {
	cases := map[string]string{
		"Orchestrator (Neon)":            "gemini",
		"Orchestrator (Carbon)":          "gemini",
		"Orchestrator (Argon)":           "gemini",
		"Orchestrator (Claude Opus 5.5)": "claude_gpt",
		"Orchestrator":                   "other",
	}
	for name, want := range cases {
		if got := ClassifyPoolGroup(name); got != want {
			t.Errorf("ClassifyPoolGroup(%q)=%q want %q", name, got, want)
		}
	}
}

func TestAccumulatePoolsCostWeighted(t *testing.T) {
	now := time.Date(2026, 12, 6, 12, 0, 0, 0, time.UTC)
	b := func(ts time.Time, pool string, p, o, c int64) TimeBucket {
		return TimeBucket{BucketTS: ts.UTC().Format(time.RFC3339), PoolGroup: pool, Prompt: p, Output: o, Cached: c}
	}
	pools := map[string]PoolUsage{}
	accumulatePools(pools, []TimeBucket{
		b(now.Add(-1*time.Hour), "gemini", 1000, 100, 100000), // Neon reference: 1000 + 5*100 + 0.05*100000 = 6500
		b(now.Add(-8*time.Hour), "gemini", 2000, 0, 0),        // today, not last 5h
		b(now.Add(-30*time.Hour), "gemini", 4000, 0, 0),       // week only
		b(now.Add(-8*24*time.Hour), "gemini", 9999999, 0, 0),  // outside 7 days
		b(now.Add(-10*time.Minute), "claude_gpt", 0, 1000, 0), // Sonnet reference: output 5x input = 5000
	}, now)
	g := pools["gemini"]
	if g.Last5hEffective != 6500 || g.TodayEffective != 8500 || g.WeekEffective != 12500 {
		t.Fatalf("gemini pool = %+v", g)
	}
	if g.TodayRaw != 1000+100+100000+2000 {
		t.Fatalf("today raw = %d", g.TodayRaw)
	}
	if c := pools["claude_gpt"]; c.TodayEffective != 5000 {
		t.Fatalf("claude pool = %+v", c)
	}
}
