package config

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

type Config struct {
	ServerURL            string `json:"server_url"`
	MemberToken          string `json:"member_token"`
	MemberName           string `json:"member_name"`
	CarName              string `json:"car_name,omitempty"`
	MachineID            string `json:"machine_id"`
	HeartbeatIntervalSec  int    `json:"heartbeat_interval_sec"`
	NotifyOverQuota       bool   `json:"notify_over_quota"`
	OverQuotaThresholdPct int    `json:"over_quota_threshold_pct"`
	NotifyReset           bool   `json:"notify_reset"`
	AgyPath              string `json:"agy_path,omitempty"`
	AgyProxy             string `json:"agy_proxy,omitempty"`
	QuotaSampling        string `json:"quota_sampling,omitempty"` // auto | always | never
	// ContextLimits overrides the assumed context window per model, keyed by a case-insensitive
	// substring of the model name, e.g. {"hydrogen": 1048576, "sonnet": 200000}.
	ContextLimits map[string]int64 `json:"context_limits,omitempty"`
}

type invitePayload struct {
	V int    `json:"v"`
	U string `json:"u"`
	T string `json:"t"`
	N string `json:"n"`
	C string `json:"c"`
	I int    `json:"i"`
}

func DataDir() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	dir := filepath.Join(home, ".agy-helper")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	return dir, nil
}

func DefaultConfigPath() (string, error) {
	// Prefer config.json next to executable if it already exists
	if exe, err := os.Executable(); err == nil {
		local := filepath.Join(filepath.Dir(exe), "config.json")
		if _, err := os.Stat(local); err == nil {
			return local, nil
		}
	}
	dir, err := DataDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, "config.json"), nil
}

func GenerateMachineID() string {
	b := make([]byte, 12)
	_, _ = rand.Read(b)
	return "mch_" + hex.EncodeToString(b)
}

func DefaultConfig() *Config {
	return &Config{
		MachineID:            GenerateMachineID(),
		HeartbeatIntervalSec:  300,
		NotifyOverQuota:       true,
		OverQuotaThresholdPct: 100,
		NotifyReset:           true,
		QuotaSampling:        "auto",
	}
}

func Load(explicitPath string) (*Config, string, error) {
	cfg := DefaultConfig()
	path := explicitPath
	if path == "" {
		var err error
		path, err = DefaultConfigPath()
		if err != nil {
			return cfg, "", err
		}
	}

	if data, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(data, cfg)
	}

	// Environment variable overrides
	if v := strings.TrimSpace(os.Getenv("AGY_SERVER_URL")); v != "" {
		cfg.ServerURL = v
	}
	if v := strings.TrimSpace(os.Getenv("AGY_MEMBER_TOKEN")); v != "" {
		cfg.MemberToken = v
	}
	if v := strings.TrimSpace(os.Getenv("AGY_MEMBER_NAME")); v != "" {
		cfg.MemberName = v
	}

	cfg.ServerURL = strings.TrimRight(strings.TrimSpace(cfg.ServerURL), "/")
	cfg.MemberToken = strings.TrimSpace(cfg.MemberToken)
	cfg.MemberName = strings.TrimSpace(cfg.MemberName)
	if cfg.MachineID == "" {
		cfg.MachineID = GenerateMachineID()
	}
	if cfg.HeartbeatIntervalSec < 30 {
		cfg.HeartbeatIntervalSec = 300
	}
	cfg.AgyPath = strings.TrimSpace(cfg.AgyPath)
	cfg.AgyProxy = strings.TrimSpace(cfg.AgyProxy)
	switch strings.ToLower(strings.TrimSpace(cfg.QuotaSampling)) {
	case "always":
		cfg.QuotaSampling = "always"
	case "never":
		cfg.QuotaSampling = "never"
	default:
		cfg.QuotaSampling = "auto"
	}
	if cfg.OverQuotaThresholdPct < 50 || cfg.OverQuotaThresholdPct > 150 {
		cfg.OverQuotaThresholdPct = 100
	}
	return cfg, path, nil
}

func Save(path string, cfg *Config) error {
	if path == "" {
		var err error
		path, err = DefaultConfigPath()
		if err != nil {
			return err
		}
	}
	if cfg.MachineID == "" {
		cfg.MachineID = GenerateMachineID()
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	data, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func (c *Config) IsConfigured() bool {
	return c != nil && c.ServerURL != "" && c.MemberToken != ""
}

func ParseInviteCode(code string) (*Config, error) {
	trimmed := strings.TrimSpace(code)
	if !strings.HasPrefix(trimmed, "AGY-") {
		return nil, errors.New("接入码格式错误（应以 AGY- 开头）")
	}
	rawB64 := strings.TrimPrefix(trimmed, "AGY-")
	raw, err := base64.RawURLEncoding.DecodeString(rawB64)
	if err != nil {
		// Fallback with padding
		raw, err = base64.URLEncoding.DecodeString(rawB64)
		if err != nil {
			return nil, fmt.Errorf("接入码 Base64 解码失败: %w", err)
		}
	}
	var p invitePayload
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, fmt.Errorf("接入码 JSON 解析失败: %w", err)
	}
	if strings.TrimSpace(p.U) == "" || strings.TrimSpace(p.T) == "" {
		return nil, errors.New("接入码缺少服务器地址或成员 Token")
	}
	cfg := DefaultConfig()
	cfg.ServerURL = strings.TrimRight(strings.TrimSpace(p.U), "/")
	cfg.MemberToken = strings.TrimSpace(p.T)
	cfg.MemberName = strings.TrimSpace(p.N)
	cfg.CarName = strings.TrimSpace(p.C)
	if p.I >= 30 {
		cfg.HeartbeatIntervalSec = p.I
	}
	return cfg, nil
}
