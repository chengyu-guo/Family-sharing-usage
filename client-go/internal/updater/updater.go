package updater

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"

	"agy-helper/internal/usagecli"
	"agy-helper/internal/version"
)

const (
	defaultAPIBase       = "https://api.github.com"
	defaultMinBinarySize = 1024 * 1024 // 1 MB
	checksumAssetName    = "SHA256SUMS.txt"
)

const (
	StateIdle        = "idle"
	StateChecking    = "checking"
	StateDownloading = "downloading"
	StateVerifying   = "verifying"
	StateRestarting  = "restarting"
	StateError       = "error"
)

type CheckResult struct {
	CurrentVersion string `json:"current_version"`
	LatestVersion  string `json:"latest_version"`
	HasUpdate      bool   `json:"has_update"`
	ReleaseNotes   string `json:"release_notes"`
	PublishedAt    string `json:"published_at"`
	ReleaseURL     string `json:"release_url"`
	AssetName      string `json:"asset_name"`
	AssetSize      int64  `json:"asset_size"`

	downloadURL  string
	checksumsURL string
}

type Status struct {
	CurrentVersion string       `json:"current_version"`
	Repo           string       `json:"repo"`
	State          string       `json:"state"`
	Downloaded     int64        `json:"downloaded"`
	Total          int64        `json:"total"`
	LastCheck      *CheckResult `json:"last_check,omitempty"`
	LastError      string       `json:"last_error,omitempty"`
	CheckedAt      string       `json:"checked_at,omitempty"`
}

type Updater struct {
	mu          sync.RWMutex
	currentVer  string
	repo        string
	proxyGetter func() string

	apiBase         string
	minBinarySize   int64
	skipMagicCheck  bool
	exePathOverride string

	state      string
	downloaded int64
	total      int64
	lastCheck  *CheckResult
	lastError  string
	checkedAt  string
}

func New(currentVersion, repo string, proxyGetter func() string) *Updater {
	if strings.TrimSpace(currentVersion) == "" {
		currentVersion = version.Version
	}
	if strings.TrimSpace(repo) == "" {
		repo = version.EffectiveRepo()
	}
	return &Updater{
		currentVer:    currentVersion,
		repo:          repo,
		proxyGetter:   proxyGetter,
		apiBase:       defaultAPIBase,
		minBinarySize: defaultMinBinarySize,
		state:         StateIdle,
	}
}

func AssetNameFor(goos, goarch string) string {
	switch goos + "/" + goarch {
	case "windows/amd64":
		return "agy-helper-windows-amd64.exe"
	case "darwin/arm64":
		return "agy-helper-darwin-arm64"
	case "darwin/amd64":
		return "agy-helper-darwin-amd64"
	case "linux/amd64":
		return "agy-helper-linux-amd64"
	default:
		return ""
	}
}

func (u *Updater) httpClient(timeout time.Duration) *http.Client {
	proxyStr := ""
	if u.proxyGetter != nil {
		proxyStr = u.proxyGetter()
	}
	return &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			Proxy: func(req *http.Request) (*url.URL, error) {
				if p := usagecli.ResolveProxy(proxyStr); p != "" {
					return url.Parse(p)
				}
				return http.ProxyFromEnvironment(req)
			},
		},
	}
}

func (u *Updater) Status() Status {
	u.mu.RLock()
	defer u.mu.RUnlock()
	var lc *CheckResult
	if u.lastCheck != nil {
		cp := *u.lastCheck
		lc = &cp
	}
	return Status{
		CurrentVersion: u.currentVer,
		Repo:           u.repo,
		State:          u.state,
		Downloaded:     u.downloaded,
		Total:          u.total,
		LastCheck:      lc,
		LastError:      u.lastError,
		CheckedAt:      u.checkedAt,
	}
}

type ghRelease struct {
	TagName     string `json:"tag_name"`
	Name        string `json:"name"`
	Body        string `json:"body"`
	HTMLURL     string `json:"html_url"`
	PublishedAt string `json:"published_at"`
	Draft       bool   `json:"draft"`
	Assets      []struct {
		Name               string `json:"name"`
		Size               int64  `json:"size"`
		BrowserDownloadURL string `json:"browser_download_url"`
	} `json:"assets"`
}

// Check queries GitHub Releases latest endpoint for a newer version.
func (u *Updater) Check(ctx context.Context) (CheckResult, error) {
	u.mu.Lock()
	if u.state == StateDownloading || u.state == StateVerifying || u.state == StateRestarting {
		u.mu.Unlock()
		return CheckResult{}, errors.New("正在执行升级，请稍候")
	}
	u.state = StateChecking
	u.lastError = ""
	repo := u.repo
	apiBase := strings.TrimRight(u.apiBase, "/")
	curVer := u.currentVer
	u.mu.Unlock()

	fail := func(msg string, err error) (CheckResult, error) {
		u.mu.Lock()
		u.state = StateError
		u.lastError = msg
		u.mu.Unlock()
		return CheckResult{}, err
	}

	reqURL := fmt.Sprintf("%s/repos/%s/releases/latest", apiBase, repo)
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, reqURL, nil)
	if err != nil {
		return fail(err.Error(), err)
	}
	req.Header.Set("Accept", "application/vnd.github+json")
	req.Header.Set("User-Agent", "agy-helper/"+curVer)

	resp, err := u.httpClient(20 * time.Second).Do(req)
	if err != nil {
		msg := "检查更新失败，请确认网络或代理可访问 GitHub"
		return fail(msg, fmt.Errorf("%s: %w", msg, err))
	}
	defer resp.Body.Close()

	if resp.StatusCode == http.StatusNotFound {
		msg := "仓库暂未发布 Release 版本"
		return fail(msg, errors.New(msg))
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg := fmt.Sprintf("检查更新返回 HTTP %d", resp.StatusCode)
		return fail(msg, errors.New(msg))
	}

	var rel ghRelease
	if err := json.NewDecoder(io.LimitReader(resp.Body, 2<<20)).Decode(&rel); err != nil {
		msg := "解析 GitHub Release 数据失败"
		return fail(msg, fmt.Errorf("%s: %w", msg, err))
	}

	wantAsset := AssetNameFor(runtime.GOOS, runtime.GOARCH)
	res := CheckResult{
		CurrentVersion: curVer,
		LatestVersion:  strings.TrimSpace(rel.TagName),
		HasUpdate:      version.Compare(rel.TagName, curVer) > 0,
		ReleaseNotes:   rel.Body,
		PublishedAt:    rel.PublishedAt,
		ReleaseURL:     rel.HTMLURL,
	}
	for _, a := range rel.Assets {
		if wantAsset != "" && a.Name == wantAsset {
			res.AssetName = a.Name
			res.AssetSize = a.Size
			res.downloadURL = a.BrowserDownloadURL
		} else if a.Name == checksumAssetName {
			res.checksumsURL = a.BrowserDownloadURL
		}
	}

	u.mu.Lock()
	u.state = StateIdle
	u.lastError = ""
	u.checkedAt = time.Now().UTC().Format(time.RFC3339)
	cp := res
	u.lastCheck = &cp
	u.mu.Unlock()
	return res, nil
}

// Apply downloads, verifies, atomically swaps the executable, launches the new binary, and invokes onQuit.
func (u *Updater) Apply(ctx context.Context, onQuit func()) error {
	u.mu.RLock()
	st := u.state
	var check *CheckResult
	if u.lastCheck != nil {
		cp := *u.lastCheck
		check = &cp
	}
	u.mu.RUnlock()

	if st == StateDownloading || st == StateVerifying || st == StateRestarting {
		return errors.New("正在执行升级")
	}
	if check == nil || check.downloadURL == "" {
		c, err := u.Check(ctx)
		if err != nil {
			return err
		}
		check = &c
	}
	if !check.HasUpdate {
		return errors.New("当前已是最新版本")
	}
	if check.downloadURL == "" {
		msg := fmt.Sprintf("Release %s 未包含当前平台安装包 (%s)", check.LatestVersion, AssetNameFor(runtime.GOOS, runtime.GOARCH))
		u.setError(msg)
		return errors.New(msg)
	}

	exePath, err := u.resolveExePath()
	if err != nil {
		u.setError("无法定位当前程序路径")
		return err
	}

	u.mu.Lock()
	u.state = StateDownloading
	u.downloaded = 0
	u.total = check.AssetSize
	u.lastError = ""
	u.mu.Unlock()

	newPath := exePath + ".new"
	oldPath := exePath + ".old"
	_ = os.Remove(newPath)

	if err := u.downloadFile(ctx, check.downloadURL, newPath, check.AssetSize); err != nil {
		_ = os.Remove(newPath)
		u.setError("下载更新包失败: " + err.Error())
		return err
	}

	u.mu.Lock()
	u.state = StateVerifying
	u.mu.Unlock()

	if err := u.validateDownloadedBinary(ctx, newPath, check); err != nil {
		_ = os.Remove(newPath)
		u.setError("更新包校验失败: " + err.Error())
		return err
	}

	// Atomic executable swap (Windows allows renaming a running .exe while blocking overwrite)
	_ = os.Remove(oldPath)
	if err := os.Rename(exePath, oldPath); err != nil {
		_ = os.Remove(newPath)
		u.setError("无法替换程序文件（请确认目录有写入权限）")
		return err
	}
	if err := os.Rename(newPath, exePath); err != nil {
		_ = os.Rename(oldPath, exePath)
		_ = os.Remove(newPath)
		u.setError("替换新版本失败，已自动回退")
		return err
	}
	if runtime.GOOS != "windows" {
		_ = os.Chmod(exePath, 0o755)
	}

	u.mu.Lock()
	u.state = StateRestarting
	u.mu.Unlock()

	// Allow HTTP polling response to flush cleanly before launching successor & quitting.
	time.Sleep(350 * time.Millisecond)

	if u.exePathOverride == "" {
		cmd := exec.Command(exePath, "--wait-pid", strconv.Itoa(os.Getpid()))
		configureDetachedCmd(cmd)
		if err := cmd.Start(); err != nil {
			u.setError("新版本已就位，但自动重启失败，请手动重新打开: " + err.Error())
			return err
		}
	}
	if onQuit != nil {
		onQuit()
	}
	return nil
}

func (u *Updater) setError(msg string) {
	u.mu.Lock()
	u.state = StateError
	u.lastError = msg
	u.mu.Unlock()
}

func (u *Updater) resolveExePath() (string, error) {
	if u.exePathOverride != "" {
		return u.exePathOverride, nil
	}
	p, err := os.Executable()
	if err != nil {
		return "", err
	}
	if realP, err := filepath.EvalSymlinks(p); err == nil && realP != "" {
		return realP, nil
	}
	return p, nil
}

func (u *Updater) downloadFile(ctx context.Context, rawURL, dstPath string, expectedSize int64) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", "agy-helper/"+u.currentVer)

	resp, err := u.httpClient(5 * time.Minute).Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	total := resp.ContentLength
	if total <= 0 {
		total = expectedSize
	}
	u.mu.Lock()
	u.total = total
	u.mu.Unlock()

	f, err := os.OpenFile(dstPath, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, 0o755)
	if err != nil {
		return err
	}
	defer f.Close()

	buf := make([]byte, 32*1024)
	var written int64
	for {
		n, rerr := resp.Body.Read(buf)
		if n > 0 {
			wn, werr := f.Write(buf[:n])
			if werr != nil {
				return werr
			}
			if wn != n {
				return io.ErrShortWrite
			}
			written += int64(wn)
			u.mu.Lock()
			u.downloaded = written
			u.mu.Unlock()
		}
		if rerr == io.EOF {
			break
		}
		if rerr != nil {
			return rerr
		}
	}
	return f.Sync()
}

func (u *Updater) validateDownloadedBinary(ctx context.Context, filePath string, check *CheckResult) error {
	info, err := os.Stat(filePath)
	if err != nil {
		return err
	}
	if info.Size() < u.minBinarySize {
		return fmt.Errorf("安装包体积异常 (%d 字节)", info.Size())
	}

	if !u.skipMagicCheck {
		f, err := os.Open(filePath)
		if err != nil {
			return err
		}
		var hdr [4]byte
		_, rerr := io.ReadFull(f, hdr[:])
		_ = f.Close()
		if rerr != nil {
			return rerr
		}
		if !validMagicFor(runtime.GOOS, hdr[:]) {
			return errors.New("安装包文件头校验不匹配")
		}
	}

	if check.checksumsURL != "" {
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, check.checksumsURL, nil)
		if err != nil {
			return err
		}
		req.Header.Set("User-Agent", "agy-helper/"+u.currentVer)
		resp, err := u.httpClient(20 * time.Second).Do(req)
		if err != nil {
			return fmt.Errorf("拉取校验文件失败: %w", err)
		}
		body, rerr := io.ReadAll(io.LimitReader(resp.Body, 256*1024))
		_ = resp.Body.Close()
		if rerr != nil {
			return rerr
		}
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return fmt.Errorf("校验文件返回 HTTP %d", resp.StatusCode)
		}
		wantHex, ok := ParseSHA256Sums(string(body), check.AssetName)
		if ok {
			gotHex, err := fileSHA256(filePath)
			if err != nil {
				return err
			}
			if !strings.EqualFold(gotHex, wantHex) {
				return fmt.Errorf("SHA256 不一致 (期望 %s，实际 %s)", wantHex[:12], gotHex[:12])
			}
		}
	}
	return nil
}

func validMagicFor(goos string, hdr []byte) bool {
	if len(hdr) < 4 {
		return false
	}
	switch goos {
	case "windows":
		return hdr[0] == 'M' && hdr[1] == 'Z'
	case "linux":
		return hdr[0] == 0x7f && hdr[1] == 'E' && hdr[2] == 'L' && hdr[3] == 'F'
	case "darwin":
		b0, b1, b2, b3 := hdr[0], hdr[1], hdr[2], hdr[3]
		isMacho := (b0 == 0xfe && b1 == 0xed && b2 == 0xfa && (b3 == 0xce || b3 == 0xcf)) ||
			(b3 == 0xfe && b2 == 0xed && b1 == 0xfa && (b0 == 0xce || b0 == 0xcf)) ||
			(b0 == 0xca && b1 == 0xfe && b2 == 0xba && b3 == 0xbe)
		return isMacho
	default:
		return true
	}
}

func fileSHA256(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

// ParseSHA256Sums parses standard sha256sum output (`<hex>  <filename>` or `<hex> *dist/<filename>`).
func ParseSHA256Sums(content, filename string) (string, bool) {
	sc := bufio.NewScanner(strings.NewReader(content))
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		fields := strings.Fields(line)
		if len(fields) < 2 {
			continue
		}
		sum := strings.TrimSpace(fields[0])
		name := strings.TrimPrefix(fields[len(fields)-1], "*")
		if filepath.Base(name) == filename && len(sum) == 64 {
			return strings.ToLower(sum), true
		}
	}
	return "", false
}

// CleanupOldBinary removes leftover .old and .new files next to the running executable.
func CleanupOldBinary() {
	exe, err := os.Executable()
	if err != nil {
		return
	}
	if realExe, err := filepath.EvalSymlinks(exe); err == nil && realExe != "" {
		exe = realExe
	}
	_ = os.Remove(exe + ".old")
	_ = os.Remove(exe + ".new")
}

// StartBackgroundCheck performs an initial update check after 20s and repeats every 6h.
func (u *Updater) StartBackgroundCheck(stopCh <-chan struct{}, onUpdateFound func(CheckResult)) {
	go func() {
		checkOnce := func() {
			ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
			res, err := u.Check(ctx)
			cancel()
			if err == nil && res.HasUpdate && onUpdateFound != nil {
				onUpdateFound(res)
			}
		}
		select {
		case <-stopCh:
			return
		case <-time.After(20 * time.Second):
			checkOnce()
		}
		t := time.NewTicker(6 * time.Hour)
		defer t.Stop()
		for {
			select {
			case <-stopCh:
				return
			case <-t.C:
				checkOnce()
			}
		}
	}()
}
