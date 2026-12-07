package reporter

import (
	"fmt"
	"strings"
)

// PoolOrder is the display order of quota pools.
var PoolOrder = []string{"gemini", "claude_gpt", "other"}

func PoolLabel(cg string) string {
	switch cg {
	case "gemini":
		return "Gemini"
	case "claude_gpt":
		return "Claude/GPT"
	}
	return "其他"
}

// TokensPerPct returns the server-calibrated cost-weighted tokens per 1% of the weekly pool (0 if unknown).
func (st LiveStatus) TokensPerPct(cg string) float64 {
	if st.ServerMe == nil {
		return 0
	}
	for _, q := range st.ServerMe.MyQuota {
		if q.CanonicalGroup == cg && q.TokensPerPct != nil && *q.TokensPerPct > 0 {
			return *q.TokensPerPct
		}
	}
	return 0
}

func FmtPct(v float64) string {
	if v > 0 && v < 0.1 {
		return "<0.1%"
	}
	return fmt.Sprintf("%.1f%%", v)
}

func FmtEff(v float64) string {
	switch {
	case v >= 1_000_000:
		return fmt.Sprintf("%.2fM", v/1_000_000)
	case v >= 1_000:
		return fmt.Sprintf("%.1fK", v/1_000)
	}
	return fmt.Sprintf("%.0f", v)
}

// TodayLine: what I burned today, per pool — as % of the weekly pool once calibrated, else cost-weighted tokens.
func (st LiveStatus) TodayLine() string {
	var parts []string
	for _, cg := range PoolOrder {
		pu, ok := st.LocalScan.Pools[cg]
		if !ok || pu.TodayEffective <= 0 {
			continue
		}
		if k := st.TokensPerPct(cg); k > 0 {
			parts = append(parts, fmt.Sprintf("%s ≈周额度 %s", PoolLabel(cg), FmtPct(pu.TodayEffective/k)))
		} else {
			parts = append(parts, fmt.Sprintf("%s %s 计费当量", PoolLabel(cg), FmtEff(pu.TodayEffective)))
		}
	}
	if len(parts) == 0 {
		return "今日我：暂无用量"
	}
	return "今日我：" + strings.Join(parts, " | ")
}

// WeekLine: my share of the current weekly window, from the server.
func (st LiveStatus) WeekLine() string {
	if st.ServerMe == nil || len(st.ServerMe.MyQuota) == 0 {
		if !st.Configured {
			return "本周我：绑定接入码后显示"
		}
		return "本周我：等待车队额度数据"
	}
	var parts []string
	for _, q := range st.ServerMe.MyQuota {
		label := PoolLabel(q.CanonicalGroup)
		switch {
		case q.MyPct != nil && q.WeeklyUsedPct != nil:
			parts = append(parts, fmt.Sprintf("%s ≈%s（池已用 %s）", label, FmtPct(*q.MyPct), FmtPct(*q.WeeklyUsedPct)))
		case q.MyShare != nil:
			parts = append(parts, fmt.Sprintf("%s 占全家 %.0f%%（校准中）", label, *q.MyShare*100))
		case q.MyEffective > 0:
			parts = append(parts, fmt.Sprintf("%s %s 计费当量", label, FmtEff(float64(q.MyEffective))))
		}
	}
	if len(parts) == 0 {
		return "本周我：暂无用量"
	}
	return "本周我：" + strings.Join(parts, " | ")
}
