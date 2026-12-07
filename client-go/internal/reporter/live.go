package reporter

import (
	"fmt"
	"sort"
	"strings"
	"time"

	"agy-helper/internal/scanner"
)

// LiveActiveWindow is how recent the last request must be for a session to count as in progress.
const LiveActiveWindow = 10 * time.Minute

// LiveView is the current-session snapshot plus the context window it is measured against.
type LiveView struct {
	scanner.LiveSession
	ContextLimit int64   `json:"context_limit"`
	ContextPct   float64 `json:"context_pct"`
	LimitSource  string  `json:"limit_source"`  // config | observed | default
	LimitSamples int     `json:"limit_samples"` // compactions behind an observed limit
	Active       bool    `json:"active"`
	AgeSec       int64   `json:"age_sec"`
}

func buildLiveView(ls scanner.LiveSession, limits map[string]int64, observed map[string]scanner.CompactObservation, now time.Time) LiveView {
	v := LiveView{LiveSession: ls}
	v.ContextLimit, v.LimitSource, v.LimitSamples = scanner.ContextLimitFor(ls.Model, limits, observed)
	if v.ContextLimit > 0 {
		v.ContextPct = float64(ls.ContextTokens) / float64(v.ContextLimit) * 100
	}
	v.setAge(now)
	return v
}

func (v *LiveView) setAge(now time.Time) {
	t, err := time.Parse(time.RFC3339, v.LastActive)
	if err != nil {
		return
	}
	v.AgeSec = int64(now.Sub(t).Seconds())
	if v.AgeSec < 0 {
		v.AgeSec = 0
	}
	v.Active = v.Running || now.Sub(t) <= LiveActiveWindow
}

const (
	liveListSize   = 6 // sessions listed in the panel
	liveCandidates = 3 // fallback when agy's conversation index is missing
)

type liveCacheEntry struct {
	mtime time.Time
	ls    scanner.LiveSession
}

// RefreshLive rebuilds the recent-session list when agy's conversation index changes
// (agy rewrites it on every step). Conversation files are only re-parsed when they change.
func (e *Engine) RefreshLive() {
	now := time.Now()
	sig := scanner.IndexSignature(nil)
	var fallback []scanner.ConversationFile
	if sig == "" {
		fallback = scanner.RecentConversations(nil, liveCandidates)
		for _, f := range fallback {
			sig += f.Path + "@" + f.Mtime.UTC().Format(time.RFC3339Nano) + ";"
		}
	}

	e.mu.Lock()
	limits := e.cfg.ContextLimits
	observed := e.status.LocalScan.CompactAt
	if sig != "" && sig == e.liveKey {
		// Copy before mutating: GetStatus callers may still hold the previous slice.
		vs := append([]LiveView(nil), e.status.LiveSessions...)
		changed := false
		for i := range vs {
			was := vs[i].Active
			vs[i].setAge(now)
			changed = changed || vs[i].Active != was
		}
		e.status.LiveSessions = vs
		if len(vs) > 0 {
			cp := vs[0]
			e.status.Live = &cp
		}
		e.mu.Unlock()
		if changed {
			e.emitUpdate()
		}
		return
	}
	e.liveKey = sig
	cache := e.liveCache
	e.mu.Unlock()

	var metas []scanner.SessionMeta
	if fallback == nil {
		metas = scanner.RecentSessionMetas(nil, liveListSize)
	}
	if len(metas) == 0 {
		if fallback == nil {
			fallback = scanner.RecentConversations(nil, liveCandidates)
		}
		for _, f := range fallback {
			metas = append(metas, scanner.SessionMeta{ID: f.SessionID, Source: f.Source, Path: f.Path, Title: "未命名会话"})
		}
	}

	fresh := map[string]liveCacheEntry{}
	var views []LiveView
	for _, m := range metas {
		mt := scanner.WriteTime(m.Path)
		ent, ok := cache[m.Path]
		if !ok || !ent.mtime.Equal(mt) {
			ls, err := scanner.ParseLiveSession(m.Path, m.Source, m.ID)
			if err != nil {
				continue
			}
			ent = liveCacheEntry{mtime: mt, ls: ls}
		}
		fresh[m.Path] = ent
		if ent.ls.SessionSteps == 0 {
			continue
		}
		ls := ent.ls
		ls.Title, ls.Workspace, ls.Running = m.Title, m.Workspace, m.Running
		views = append(views, buildLiveView(ls, limits, observed, now))
	}
	sort.SliceStable(views, func(i, j int) bool { return views[i].LastActive > views[j].LastActive })

	e.mu.Lock()
	e.liveCache = fresh
	e.status.LiveSessions = views
	if len(views) > 0 {
		cp := views[0]
		e.status.Live = &cp
	}
	e.mu.Unlock()
	e.emitUpdate()
}

// FmtTok renders a token count compactly: 950, 99.7K, 1.05M.
func FmtTok(n int64) string {
	switch {
	case n >= 1_000_000:
		return fmt.Sprintf("%.2fM", float64(n)/1e6)
	case n >= 1_000:
		return fmt.Sprintf("%.1fK", float64(n)/1e3)
	}
	return fmt.Sprintf("%d", n)
}

func fmtAge(sec int64) string {
	switch {
	case sec < 60:
		return "刚刚"
	case sec < 3600:
		return fmt.Sprintf("%d 分钟前", sec/60)
	case sec < 86400:
		return fmt.Sprintf("%d 小时前", sec/3600)
	}
	return fmt.Sprintf("%d 天前", sec/86400)
}

// LiveLine is the one-line current-session summary for the tray menu.
func (st LiveStatus) LiveLine() string {
	v := st.Live
	if v == nil {
		return "当前会话：暂无"
	}
	parts := []string{fmt.Sprintf("上下文 %s（%s）", FmtPct(v.ContextPct), FmtTok(v.ContextTokens))}
	if v.Title != "" {
		parts = append([]string{truncate(v.Title, 16)}, parts...)
	} else {
		parts = append([]string{scanner.ModelFamily(v.Model)}, parts...)
	}
	if !v.Active {
		return "最近会话：" + strings.Join(append(parts, fmtAge(v.AgeSec)), " · ")
	}
	if v.OutputRate > 0 {
		parts = append(parts, fmt.Sprintf("%.0f tok/s", v.OutputRate))
	}
	return "当前：" + strings.Join(parts, " · ")
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}
