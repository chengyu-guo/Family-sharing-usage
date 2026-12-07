package scanner

import (
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// SessionMeta is agy's own index entry for a conversation (conversation_summaries.db).
// It is shown in the local panel only and is never uploaded.
type SessionMeta struct {
	ID           string
	Source       string
	Path         string // conversation .db path
	Title        string
	Workspace    string // last path element of the first workspace folder
	Running      bool
	ParentID     string
	LastModified time.Time
}

// summariesPath is agy's per-app conversation index, a sibling of the conversations folder.
func summariesPath(src ScanSource) string {
	return filepath.Join(filepath.Dir(src.Dir), "conversation_summaries.db")
}

// IndexSignature changes whenever any conversation index is written.
func IndexSignature(sources []ScanSource) string {
	if len(sources) == 0 {
		sources = DefaultScanSources()
	}
	var b strings.Builder
	for _, src := range sources {
		p := summariesPath(src)
		for _, f := range []string{p, p + "-wal"} {
			if st, err := os.Stat(f); err == nil && (st.Size() > 0 || f == p) {
				b.WriteString(f + "@" + st.ModTime().UTC().Format(time.RFC3339Nano) + ";")
			}
		}
	}
	return b.String()
}

// RecentSessionMetas reads the conversation indexes and returns up to n top-level
// conversations that have a local .db, most recently modified first.
func RecentSessionMetas(sources []ScanSource, n int) []SessionMeta {
	if len(sources) == 0 {
		sources = DefaultScanSources()
	}
	var out []SessionMeta
	seen := map[string]bool{}
	for _, src := range sources {
		p := summariesPath(src)
		if _, err := os.Stat(p); err != nil {
			continue
		}
		db, cleanup, err := OpenReadOnlySQLite(p)
		if err != nil {
			continue
		}
		rows, err := db.Query(`SELECT conversation_id, title, preview, last_modified_time, workspace_uris,
			status, parent_conversation_id, not_fully_idle
			FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 60`)
		if err != nil {
			cleanup()
			continue
		}
		for rows.Next() {
			var id, title, preview, lm, ws, status, parent string
			var notIdle any
			if rows.Scan(&id, &title, &preview, &lm, &ws, &status, &parent, &notIdle) != nil || id == "" || seen[id] {
				continue
			}
			dbPath := filepath.Join(src.Dir, id+".db")
			if _, err := os.Stat(dbPath); err != nil {
				continue
			}
			seen[id] = true
			out = append(out, SessionMeta{
				ID:           id,
				Source:       src.Name,
				Path:         dbPath,
				Title:        sessionTitle(title, preview),
				Workspace:    workspaceName(ws),
				Running:      strings.Contains(status, "RUNNING") || truthy(notIdle),
				ParentID:     parent,
				LastModified: parseAgyTime(lm),
			})
		}
		rows.Close()
		cleanup()
	}
	sort.Slice(out, func(i, j int) bool { return out[i].LastModified.After(out[j].LastModified) })
	var top []SessionMeta
	for _, m := range out {
		if m.ParentID != "" {
			continue // subagent conversations roll up under their parent in agy's own UI
		}
		top = append(top, m)
		if n > 0 && len(top) >= n {
			break
		}
	}
	return top
}

func sessionTitle(title, preview string) string {
	t := strings.TrimSpace(title)
	if t == "" {
		t = strings.TrimSpace(strings.SplitN(preview, "\n", 2)[0])
	}
	if r := []rune(t); len(r) > 40 {
		t = string(r[:39]) + "…"
	}
	if t == "" {
		t = "未命名会话"
	}
	return t
}

// workspaceName turns `["file:///d%3A/Aproject/%E4%B8%93%E5%88%A9"]` into "专利".
func workspaceName(uris string) string {
	s := strings.Trim(strings.TrimSpace(uris), "[]")
	if s == "" {
		return ""
	}
	first := strings.Trim(strings.SplitN(s, ",", 2)[0], `" `)
	if u, err := url.PathUnescape(first); err == nil {
		first = u
	}
	first = strings.TrimRight(strings.TrimPrefix(first, "file://"), "/")
	if i := strings.LastIndexAny(first, `/\`); i >= 0 {
		first = first[i+1:]
	}
	return first
}

func parseAgyTime(s string) time.Time {
	s = strings.TrimSpace(s)
	for _, layout := range []string{"2006-01-02 15:04:05.999999999-07:00", time.RFC3339Nano, "2006-01-02 15:04:05"} {
		if t, err := time.Parse(layout, s); err == nil {
			return t
		}
	}
	return time.Time{}
}

func truthy(v any) bool {
	switch x := v.(type) {
	case int64:
		return x != 0
	case bool:
		return x
	case string:
		return x == "1" || strings.EqualFold(x, "true")
	case []byte:
		return string(x) == "1" || strings.EqualFold(string(x), "true")
	}
	return false
}
