package reporter

import (
	"testing"

	"agy-helper/internal/scanner"
)

func fp(v float64) *float64 { return &v }

func TestPersonalLines(t *testing.T) {
	st := LiveStatus{Configured: true, LocalScan: scanner.ScanResult{Pools: map[string]scanner.PoolUsage{
		"gemini":     {TodayEffective: 250_000},
		"claude_gpt": {TodayEffective: 12_345},
	}}}
	if got := st.TodayLine(); got != "今日我：Gemini 250.0K 计费当量 | Claude/GPT 12.3K 计费当量" {
		t.Fatalf("uncalibrated today line: %q", got)
	}
	if got := st.WeekLine(); got != "本周我：等待车队额度数据" {
		t.Fatalf("no server week line: %q", got)
	}

	st.ServerMe = &ServerSelfStatus{MyQuota: []MyPoolQuota{
		{CanonicalGroup: "gemini", TokensPerPct: fp(100_000), MyPct: fp(3.42), WeeklyUsedPct: fp(25), MyShare: fp(0.3)},
		{CanonicalGroup: "claude_gpt", MyShare: fp(0.5)},
	}}
	if got := st.TodayLine(); got != "今日我：Gemini ≈周额度 2.5% | Claude/GPT 12.3K 计费当量" {
		t.Fatalf("calibrated today line: %q", got)
	}
	if got := st.WeekLine(); got != "本周我：Gemini ≈3.4%（池已用 25.0%） | Claude/GPT 占全家 50%（校准中）" {
		t.Fatalf("week line: %q", got)
	}
}
