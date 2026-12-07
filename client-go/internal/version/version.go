package version

import (
	"os"
	"strconv"
	"strings"
)

// Version and Repo are injected at build time via -ldflags "-X ...".
var (
	Version = "v1.0.0"
	Repo    = "chengyu-guo/Family-sharing-usage"
)

// EffectiveRepo returns AGY_UPDATE_REPO if set, otherwise the compiled-in Repo.
func EffectiveRepo() string {
	if v := strings.TrimSpace(os.Getenv("AGY_UPDATE_REPO")); v != "" {
		return v
	}
	return Repo
}

type semver struct {
	major int
	minor int
	patch int
	pre   string
	valid bool
}

func parseSemver(s string) semver {
	s = strings.TrimSpace(s)
	s = strings.TrimPrefix(strings.TrimPrefix(s, "v"), "V")
	if idx := strings.IndexByte(s, '+'); idx >= 0 {
		s = s[:idx]
	}
	if s == "" {
		return semver{}
	}
	pre := ""
	if idx := strings.IndexByte(s, '-'); idx >= 0 {
		pre = s[idx+1:]
		s = s[:idx]
	}
	parts := strings.Split(s, ".")
	if len(parts) < 2 || len(parts) > 3 {
		return semver{}
	}
	maj, err1 := strconv.Atoi(parts[0])
	min, err2 := strconv.Atoi(parts[1])
	pat := 0
	var err3 error
	if len(parts) == 3 {
		pat, err3 = strconv.Atoi(parts[2])
	}
	if err1 != nil || err2 != nil || err3 != nil || maj < 0 || min < 0 || pat < 0 {
		return semver{}
	}
	return semver{major: maj, minor: min, patch: pat, pre: pre, valid: true}
}

// Compare returns 1 if a > b, -1 if a < b, and 0 if equal.
// Unparseable versions (e.g. "dev") are considered older than any valid semver release.
func Compare(a, b string) int {
	sa := parseSemver(a)
	sb := parseSemver(b)
	switch {
	case !sa.valid && !sb.valid:
		return 0
	case sa.valid && !sb.valid:
		return 1
	case !sa.valid && sb.valid:
		return -1
	}
	if sa.major != sb.major {
		return cmpInt(sa.major, sb.major)
	}
	if sa.minor != sb.minor {
		return cmpInt(sa.minor, sb.minor)
	}
	if sa.patch != sb.patch {
		return cmpInt(sa.patch, sb.patch)
	}
	// No prerelease > with prerelease
	if sa.pre == sb.pre {
		return 0
	}
	if sa.pre == "" {
		return 1
	}
	if sb.pre == "" {
		return -1
	}
	return strings.Compare(sa.pre, sb.pre)
}

func cmpInt(a, b int) int {
	if a > b {
		return 1
	}
	return -1
}
