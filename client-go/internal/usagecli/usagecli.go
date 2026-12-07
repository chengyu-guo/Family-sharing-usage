// Package usagecli samples Antigravity quota through the official
// `agy -p "/usage" --output-format json` command.
package usagecli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"
)

const (
	Source          = "agy_cli_usage"
	SampleTimeout   = 90 * time.Second
	MinIntervalSec  = 300
	maxErrLen       = 200
	epochResetValue = "1970-01-01T00:00:00Z"
)

type Bucket struct {
	Window            string  `json:"window"`
	RemainingFraction float64 `json:"remaining_fraction"`
	ResetTime         string  `json:"reset_time"`
	Disabled          bool    `json:"disabled"`
}

type Group struct {
	Name    string   `json:"name"`
	Buckets []Bucket `json:"buckets"`
}

// Snapshot is the report's quota object.
type Snapshot struct {
	Source       string  `json:"source"`
	SampledAt    string  `json:"sampled_at"`
	AccountEmail string  `json:"account_email"`
	Tier         string  `json:"tier"`
	Credits      any     `json:"credits"`
	Groups       []Group `json:"groups"`
}

// Options configures a sampler.
type Options struct {
	AgyPath  string // config agy_path
	AgyProxy string // config agy_proxy
}

type usageOut struct {
	Status   string `json:"status"`
	Response string `json:"response"`
	Command  struct {
		Data struct {
			Groups []struct {
				Name    string `json:"name"`
				Buckets []struct {
					ID                string  `json:"id"`
					Window            string  `json:"window"`
					RemainingFraction float64 `json:"remaining_fraction"`
					ResetTime         string  `json:"reset_time"`
				} `json:"buckets"`
			} `json:"groups"`
		} `json:"data"`
	} `json:"command"`
}

func truncate(s string) string {
	s = strings.TrimSpace(s)
	r := []rune(s)
	if len(r) > maxErrLen {
		return string(r[:maxErrLen])
	}
	return s
}

// TruncateErr limits an error string to 200 chars.
func TruncateErr(s string) string { return truncate(s) }

func normWindow(w string) string {
	if strings.Contains(strings.ToLower(w), "week") {
		return "weekly"
	}
	return "5h"
}

func normReset(s string) string {
	s = strings.TrimSpace(s)
	if s == epochResetValue {
		return ""
	}
	return s
}

// Parse decodes the stdout of the usage command.
func Parse(stdout []byte, now time.Time) (*Snapshot, error) {
	i := bytes.IndexByte(stdout, '{')
	if i < 0 {
		return nil, errors.New(truncate("usage 输出中没有 JSON: " + string(stdout)))
	}
	var out usageOut
	if err := json.NewDecoder(bytes.NewReader(stdout[i:])).Decode(&out); err != nil {
		return nil, errors.New(truncate("usage JSON 解析失败: " + err.Error()))
	}
	if out.Status != "SUCCESS" {
		msg := "usage 状态 " + out.Status
		if out.Response != "" {
			msg += ": " + out.Response
		}
		return nil, errors.New(truncate(msg))
	}
	if len(out.Command.Data.Groups) == 0 {
		msg := "usage 输出没有额度分组"
		if out.Response != "" {
			msg += ": " + out.Response
		}
		return nil, errors.New(truncate(msg))
	}
	snap := &Snapshot{
		Source:    Source,
		SampledAt: now.UTC().Format("2006-01-02T15:04:05Z"),
		Groups:    []Group{},
	}
	for _, g := range out.Command.Data.Groups {
		grp := Group{Name: g.Name, Buckets: []Bucket{}}
		for _, b := range g.Buckets {
			f := b.RemainingFraction
			if f < 0 {
				f = 0
			}
			if f > 1 {
				f = 1
			}
			grp.Buckets = append(grp.Buckets, Bucket{
				Window:            normWindow(b.Window),
				RemainingFraction: f,
				ResetTime:         normReset(b.ResetTime),
			})
		}
		snap.Groups = append(snap.Groups, grp)
	}
	return snap, nil
}

// ResolveAgy finds the agy binary: configured path, PATH, LOCALAPPDATA, ~/.local/bin.
func ResolveAgy(configured string) (string, bool) {
	isFile := func(p string) bool {
		st, err := os.Stat(p)
		return err == nil && !st.IsDir()
	}
	if p := strings.TrimSpace(configured); p != "" && isFile(p) {
		return p, true
	}
	if p, err := exec.LookPath("agy"); err == nil {
		return p, true
	}
	if la := os.Getenv("LOCALAPPDATA"); la != "" {
		p := filepath.Join(la, "agy", "bin", "agy.exe")
		if isFile(p) {
			return p, true
		}
	}
	if home, err := os.UserHomeDir(); err == nil {
		name := "agy"
		if runtime.GOOS == "windows" {
			name = "agy.exe"
		}
		p := filepath.Join(home, ".local", "bin", name)
		if isFile(p) {
			return p, true
		}
	}
	return "", false
}

// Capable reports whether an agy binary can be found.
func Capable(o Options) bool {
	_, ok := ResolveAgy(o.AgyPath)
	return ok
}

// ParseProxyValue normalises a proxy string (possibly the Windows
// "http=a:1;https=b:2" form) into a URL with scheme.
func ParseProxyValue(v string) string {
	v = strings.TrimSpace(v)
	if v == "" {
		return ""
	}
	if strings.Contains(v, "=") && !strings.Contains(v, "://") || strings.Contains(v, ";") {
		var httpV, httpsV string
		for _, part := range strings.Split(v, ";") {
			kv := strings.SplitN(strings.TrimSpace(part), "=", 2)
			if len(kv) != 2 {
				continue
			}
			switch strings.ToLower(strings.TrimSpace(kv[0])) {
			case "https":
				httpsV = strings.TrimSpace(kv[1])
			case "http":
				httpV = strings.TrimSpace(kv[1])
			}
		}
		switch {
		case httpsV != "":
			v = httpsV
		case httpV != "":
			v = httpV
		}
	}
	if !strings.Contains(v, "://") {
		v = "http://" + v
	}
	return v
}

// ResolveProxy returns the proxy URL to inject, or "" if none is needed
// (env already has one) or none is known.
func ResolveProxy(configured string) string {
	if os.Getenv("HTTPS_PROXY") != "" || os.Getenv("https_proxy") != "" {
		return ""
	}
	if v := ParseProxyValue(configured); v != "" {
		return v
	}
	if v := ParseProxyValue(os.Getenv("AGY_PROXY")); v != "" {
		return v
	}
	return ParseProxyValue(systemProxy())
}

// Sample runs the usage command once.
func Sample(ctx context.Context, o Options) (*Snapshot, error) {
	path, ok := ResolveAgy(o.AgyPath)
	if !ok {
		return nil, errors.New("未找到 agy 可执行文件")
	}
	ctx, cancel := context.WithTimeout(ctx, SampleTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, "-p", "/usage", "--output-format", "json")
	cmd.Env = os.Environ()
	if p := ResolveProxy(o.AgyProxy); p != "" {
		cmd.Env = append(cmd.Env, "HTTPS_PROXY="+p, "HTTP_PROXY="+p)
	}
	hideCmdWindow(cmd)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	runErr := cmd.Run()
	if snap, perr := Parse(stdout.Bytes(), time.Now()); perr == nil {
		return snap, nil
	} else if runErr == nil {
		return nil, perr
	}
	if ctx.Err() != nil {
		return nil, errors.New("agy /usage 超时")
	}
	msg := runErr.Error()
	if s := strings.TrimSpace(stderr.String()); s != "" {
		msg += ": " + s
	}
	return nil, errors.New(truncate(fmt.Sprint(msg)))
}

// Mode values for config quota_sampling.
const (
	ModeAuto   = "auto"
	ModeAlways = "always"
	ModeNever  = "never"
)

// ShouldSample is the pure sampling gate. lastAttempt zero means never.
func ShouldSample(mode string, directive bool, capable bool, now, lastAttempt time.Time, serverMinIntervalSec int) bool {
	if !capable {
		return false
	}
	switch mode {
	case ModeNever:
		return false
	case ModeAlways:
	default: // auto
		if !directive {
			return false
		}
	}
	floor := MinIntervalSec
	if serverMinIntervalSec > floor {
		floor = serverMinIntervalSec
	}
	if lastAttempt.IsZero() {
		return true
	}
	return now.Sub(lastAttempt) >= time.Duration(floor)*time.Second
}
