//go:build windows

package desktopwin

import (
	"encoding/binary"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
	"unsafe"

	"github.com/jchv/go-webview2"
	"golang.org/x/sys/windows"

	"agy-helper/internal/config"
	"agy-helper/internal/localui"
)

const (
	WindowTitle = "Antigravity 额度小助手"
	wmAppShow   = 0x8001 // WM_APP + 1: focus existing window from second instance
)

const (
	swHide    = 0
	swShow    = 5
	swRestore = 9

	wmDestroy       = 0x0002
	wmClose         = 0x0010
	wmGetMinMaxInfo = 0x0024
	wmSetIcon       = 0x0080

	iconSmall = 0
	iconBig   = 1

	swpNoSize       = 0x0001
	swpNoMove       = 0x0002
	swpNoZOrder     = 0x0004
	swpNoActivate   = 0x0010
	swpFrameChanged = 0x0020
	swpShowWindow   = 0x0040

	spiGetWorkArea = 0x0030

	dwmwaUseImmersiveDarkMode = 20
	dwmwaCaptionColor         = 35
	dwmwaTextColor            = 36
)

var (
	user32   = windows.NewLazySystemDLL("user32.dll")
	dwmapi   = windows.NewLazySystemDLL("dwmapi.dll")

	procFindWindowW               = user32.NewProc("FindWindowW")
	procPostMessageW              = user32.NewProc("PostMessageW")
	procSendMessageW              = user32.NewProc("SendMessageW")
	procShowWindow                = user32.NewProc("ShowWindow")
	procIsWindowVisible           = user32.NewProc("IsWindowVisible")
	procIsIconic                  = user32.NewProc("IsIconic")
	procSetForegroundWindow       = user32.NewProc("SetForegroundWindow")
	procBringWindowToTop          = user32.NewProc("BringWindowToTop")
	procAllowSetForegroundWindow  = user32.NewProc("AllowSetForegroundWindow")
	procSetWindowPos              = user32.NewProc("SetWindowPos")
	procGetWindowRect             = user32.NewProc("GetWindowRect")
	procSystemParametersInfoW     = user32.NewProc("SystemParametersInfoW")
	procGetDpiForWindow           = user32.NewProc("GetDpiForWindow")
	procSetProcessDpiAwareCtx     = user32.NewProc("SetProcessDpiAwarenessContext")
	procSetWindowLongPtrW         = user32.NewProc("SetWindowLongPtrW")
	procCallWindowProcW           = user32.NewProc("CallWindowProcW")
	procDefWindowProcW            = user32.NewProc("DefWindowProcW")
	procDestroyWindow             = user32.NewProc("DestroyWindow")
	procCreateIconFromResourceEx  = user32.NewProc("CreateIconFromResourceEx")
	procDwmSetWindowAttribute     = dwmapi.NewProc("DwmSetWindowAttribute")
	kernel32                      = windows.NewLazySystemDLL("kernel32.dll")
	procGetCurrentThreadID        = kernel32.NewProc("GetCurrentThreadId")
)

type point struct {
	X, Y int32
}

type rect struct {
	Left, Top, Right, Bottom int32
}

type minMaxInfo struct {
	PtReserved     point
	PtMaxSize      point
	PtMaxPosition  point
	PtMinTrackSize point
	PtMaxTrackSize point
}

// FocusExisting brings an already running desktop window to the foreground.
func FocusExisting() bool {
	titlePtr, err := syscall.UTF16PtrFromString(WindowTitle)
	if err != nil {
		return false
	}
	hwnd, _, _ := procFindWindowW.Call(0, uintptr(unsafe.Pointer(titlePtr)))
	if hwnd == 0 {
		return false
	}
	// Allow the running instance to take foreground focus.
	_, _, _ = procAllowSetForegroundWindow.Call(^uintptr(0))
	_, _, _ = procPostMessageW.Call(hwnd, wmAppShow, 0, 0)
	return true
}

type Manager struct {
	url string

	mu          sync.RWMutex
	wv          webview2.WebView
	hwnd        uintptr
	uiThreadID  uintptr
	oldWndProc  uintptr
	wndProcCB   uintptr
	fallback    bool
	topmost     atomic.Bool
	compact     atomic.Bool
	closing     atomic.Bool
	theme       string
	prevTopmost bool
	hasNormRect bool
	normRect    rect

	onStateChange func(topmost, compact bool)
	ready         chan struct{}
	done          chan struct{}
	quitOnce      sync.Once
}

// Start launches the native WebView2 window on a dedicated locked UI thread.
func Start(url string, openOnStart bool, iconICO []byte) *Manager {
	_ = enablePerMonitorDPIAwareness()

	m := &Manager{
		url:   url,
		theme: "dark",
		ready: make(chan struct{}),
		done:  make(chan struct{}),
	}

	dataPath := filepath.Join(os.TempDir(), "agy-helper-webview2")
	if dir, err := config.DataDir(); err == nil && dir != "" {
		dataPath = filepath.Join(dir, "webview2")
	}
	_ = os.MkdirAll(dataPath, 0o700)

	go m.runUIThread(openOnStart, dataPath, iconICO)

	select {
	case <-m.ready:
	case <-time.After(5 * time.Second):
	}
	return m
}

func enablePerMonitorDPIAwareness() error {
	if err := procSetProcessDpiAwareCtx.Find(); err != nil {
		return err
	}
	// DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
	_, _, err := procSetProcessDpiAwareCtx.Call(^uintptr(3))
	return err
}

func (m *Manager) runUIThread(openOnStart bool, dataPath string, iconICO []byte) {
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	defer close(m.done)

	w := webview2.NewWithOptions(webview2.WebViewOptions{
		Debug:     os.Getenv("AGY_DEBUG") == "1",
		DataPath:  dataPath,
		AutoFocus: true,
		WindowOptions: webview2.WindowOptions{
			Title:  WindowTitle,
			Width:  460,
			Height: 740,
			Center: false,
		},
	})
	if w == nil {
		m.mu.Lock()
		m.fallback = true
		m.mu.Unlock()
		close(m.ready)
		if openOnStart {
			localui.OpenBrowser(m.url)
		}
		return
	}

	hwnd := uintptr(w.Window())
	tid, _, _ := procGetCurrentThreadID.Call()
	m.mu.Lock()
	m.wv = w
	m.hwnd = hwnd
	m.uiThreadID = tid
	m.wndProcCB = syscall.NewCallback(m.wndProc)
	m.mu.Unlock()

	if !openOnStart {
		_, _, _ = procShowWindow.Call(hwnd, swHide)
	}
	m.applyWindowIcon(hwnd, iconICO)
	m.applyTitlebarTheme(hwnd, "dark")
	m.subclass(hwnd)
	m.placeInitialWindow(hwnd, openOnStart)

	w.Navigate(m.url)
	if !openOnStart {
		_, _, _ = procShowWindow.Call(hwnd, swHide)
	}

	close(m.ready)
	w.Run()
	w.Destroy()
}

func (m *Manager) subclass(hwnd uintptr) {
	// GWLP_WNDPROC = -4 -> ^uintptr(3)
	oldProc, _, _ := procSetWindowLongPtrW.Call(hwnd, ^uintptr(3), m.wndProcCB)
	m.mu.Lock()
	m.oldWndProc = oldProc
	m.mu.Unlock()
}

func (m *Manager) wndProc(hwnd, msg, wParam, lParam uintptr) uintptr {
	switch msg {
	case wmClose:
		if !m.closing.Load() {
			_, _, _ = procShowWindow.Call(hwnd, swHide)
			return 0
		}
	case wmAppShow:
		m.showOnThread(hwnd)
		return 0
	case wmGetMinMaxInfo:
		ret := m.callOldWndProc(hwnd, msg, wParam, lParam)
		lpmmi := (*minMaxInfo)(unsafe.Pointer(lParam))
		if m.compact.Load() {
			lpmmi.PtMinTrackSize = point{X: m.scale(hwnd, 300), Y: m.scale(hwnd, 152)}
		} else {
			lpmmi.PtMinTrackSize = point{X: m.scale(hwnd, 380), Y: m.scale(hwnd, 520)}
		}
		return ret
	case wmDestroy:
		// Let original wndproc handle WM_DESTROY -> w.Terminate().
	}
	return m.callOldWndProc(hwnd, msg, wParam, lParam)
}

func (m *Manager) callOldWndProc(hwnd, msg, wParam, lParam uintptr) uintptr {
	m.mu.RLock()
	old := m.oldWndProc
	m.mu.RUnlock()
	if old == 0 {
		ret, _, _ := procDefWindowProcW.Call(hwnd, msg, wParam, lParam)
		return ret
	}
	ret, _, _ := procCallWindowProcW.Call(old, hwnd, msg, wParam, lParam)
	return ret
}

func (m *Manager) applyWindowIcon(hwnd uintptr, iconICO []byte) {
	if len(iconICO) <= 22 {
		return
	}
	imgSize := binary.LittleEndian.Uint32(iconICO[14:18])
	imgOff := binary.LittleEndian.Uint32(iconICO[18:22])
	if int(imgOff)+int(imgSize) > len(iconICO) || imgSize == 0 {
		imgOff = 22
		imgSize = uint32(len(iconICO) - 22)
	}
	dib := iconICO[imgOff : imgOff+imgSize]

	const version = 0x00030000
	smSize := uintptr(m.scale(hwnd, 16))
	lgSize := uintptr(m.scale(hwnd, 32))
	if hSm, _, _ := procCreateIconFromResourceEx.Call(uintptr(unsafe.Pointer(&dib[0])), uintptr(len(dib)), 1, version, smSize, smSize, 0); hSm != 0 {
		_, _, _ = procSendMessageW.Call(hwnd, wmSetIcon, iconSmall, hSm)
	}
	if hLg, _, _ := procCreateIconFromResourceEx.Call(uintptr(unsafe.Pointer(&dib[0])), uintptr(len(dib)), 1, version, lgSize, lgSize, 0); hLg != 0 {
		_, _, _ = procSendMessageW.Call(hwnd, wmSetIcon, iconBig, hLg)
	}
}

func (m *Manager) applyTitlebarTheme(hwnd uintptr, theme string) {
	if hwnd == 0 || procDwmSetWindowAttribute.Find() != nil {
		return
	}
	var dark int32 = 1
	var captionColor uint32 = 0x00140e0b // #0b0e14 (0x00BBGGRR)
	var textColor uint32 = 0x00f3ede6    // #e6edf3
	if theme == "light" {
		dark = 0
		captionColor = 0x00fcfaf8 // #f8fafc
		textColor = 0x002a170f    // #0f172a
	}
	_, _, _ = procDwmSetWindowAttribute.Call(hwnd, dwmwaUseImmersiveDarkMode, uintptr(unsafe.Pointer(&dark)), unsafe.Sizeof(dark))
	_, _, _ = procDwmSetWindowAttribute.Call(hwnd, dwmwaCaptionColor, uintptr(unsafe.Pointer(&captionColor)), unsafe.Sizeof(captionColor))
	_, _, _ = procDwmSetWindowAttribute.Call(hwnd, dwmwaTextColor, uintptr(unsafe.Pointer(&textColor)), unsafe.Sizeof(textColor))
}

func (m *Manager) placeInitialWindow(hwnd uintptr, show bool) {
	wa := workArea()
	w := m.scale(hwnd, 460)
	h := m.scale(hwnd, 760)
	margin := m.scale(hwnd, 16)
	maxH := (wa.Bottom - wa.Top) - margin*2
	if maxH > 400 && h > maxH {
		h = maxH
	}
	maxW := (wa.Right - wa.Left) - margin*2
	if maxW > 320 && w > maxW {
		w = maxW
	}
	x := wa.Right - w - margin
	y := wa.Bottom - h - margin
	if x < wa.Left {
		x = wa.Left + margin
	}
	if y < wa.Top {
		y = wa.Top + margin
	}
	flags := uintptr(swpNoZOrder | swpNoActivate)
	if !show {
		flags |= swpNoActivate
	}
	_, _, _ = procSetWindowPos.Call(hwnd, 0, uintptr(x), uintptr(y), uintptr(w), uintptr(h), flags)
}

func (m *Manager) scale(hwnd uintptr, px int32) int32 {
	dpi := int32(96)
	if hwnd != 0 && procGetDpiForWindow.Find() == nil {
		if d, _, _ := procGetDpiForWindow.Call(hwnd); d > 0 {
			dpi = int32(d)
		}
	}
	return (px*dpi + 48) / 96
}

func workArea() rect {
	var wa rect
	r, _, _ := procSystemParametersInfoW.Call(spiGetWorkArea, 0, uintptr(unsafe.Pointer(&wa)), 0)
	if r == 0 || wa.Right <= wa.Left || wa.Bottom <= wa.Top {
		return rect{Left: 0, Top: 0, Right: 1280, Bottom: 720}
	}
	return wa
}

func (m *Manager) showOnThread(hwnd uintptr) {
	if isIconic, _, _ := procIsIconic.Call(hwnd); isIconic != 0 {
		_, _, _ = procShowWindow.Call(hwnd, swRestore)
	} else {
		_, _, _ = procShowWindow.Call(hwnd, swShow)
	}
	_, _, _ = procSetForegroundWindow.Call(hwnd)
	_, _, _ = procBringWindowToTop.Call(hwnd)
}

func (m *Manager) dispatch(fn func(w webview2.WebView, hwnd uintptr)) {
	m.mu.RLock()
	w := m.wv
	hwnd := m.hwnd
	fb := m.fallback
	m.mu.RUnlock()
	if fb || w == nil || hwnd == 0 {
		return
	}
	w.Dispatch(func() {
		fn(w, hwnd)
	})
}

func (m *Manager) dispatchSync(fn func(w webview2.WebView, hwnd uintptr)) {
	m.mu.RLock()
	w := m.wv
	hwnd := m.hwnd
	tid := m.uiThreadID
	fb := m.fallback
	m.mu.RUnlock()
	if fb || w == nil || hwnd == 0 {
		return
	}
	curTID, _, _ := procGetCurrentThreadID.Call()
	if tid != 0 && curTID == tid {
		fn(w, hwnd)
		return
	}
	ch := make(chan struct{})
	w.Dispatch(func() {
		defer close(ch)
		fn(w, hwnd)
	})
	select {
	case <-ch:
	case <-m.done:
	case <-time.After(800 * time.Millisecond):
	}
}

func (m *Manager) IsNative() bool {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return !m.fallback && m.wv != nil && m.hwnd != 0
}

func (m *Manager) Show() {
	if !m.IsNative() {
		localui.OpenBrowser(m.url)
		return
	}
	m.dispatch(func(_ webview2.WebView, hwnd uintptr) {
		m.showOnThread(hwnd)
	})
}

func (m *Manager) Hide() {
	m.dispatch(func(_ webview2.WebView, hwnd uintptr) {
		_, _, _ = procShowWindow.Call(hwnd, swHide)
	})
}

func (m *Manager) Toggle() {
	if !m.IsNative() {
		localui.OpenBrowser(m.url)
		return
	}
	m.dispatch(func(_ webview2.WebView, hwnd uintptr) {
		vis, _, _ := procIsWindowVisible.Call(hwnd)
		iconic, _, _ := procIsIconic.Call(hwnd)
		if vis != 0 && iconic == 0 {
			_, _, _ = procShowWindow.Call(hwnd, swHide)
		} else {
			m.showOnThread(hwnd)
		}
	})
}

func (m *Manager) IsTopmost() bool {
	return m.topmost.Load()
}

func (m *Manager) SetTopmost(on bool) {
	m.topmost.Store(on)
	m.dispatchSync(func(w webview2.WebView, hwnd uintptr) {
		z := ^uintptr(1) // HWND_NOTOPMOST (-2)
		if on {
			z = ^uintptr(0) // HWND_TOPMOST (-1)
		}
		_, _, _ = procSetWindowPos.Call(hwnd, z, 0, 0, 0, 0, swpNoMove|swpNoSize|swpNoActivate)
		m.pushStateOnThread(w)
	})
	m.emitStateChange()
}

func (m *Manager) IsCompact() bool {
	return m.compact.Load()
}

func (m *Manager) SetCompact(on bool) {
	if m.compact.Load() == on {
		return
	}
	m.compact.Store(on)
	m.dispatchSync(func(w webview2.WebView, hwnd uintptr) {
		if on {
			var rc rect
			if ok, _, _ := procGetWindowRect.Call(hwnd, uintptr(unsafe.Pointer(&rc))); ok != 0 && rc.Right > rc.Left {
				m.mu.Lock()
				m.normRect = rc
				m.hasNormRect = true
				m.mu.Unlock()
			}
			m.mu.Lock()
			m.prevTopmost = m.topmost.Load()
			m.mu.Unlock()

			m.compact.Store(true)
			m.topmost.Store(true)

			wa := workArea()
			cw := m.scale(hwnd, 344)
			ch := m.scale(hwnd, 196)
			margin := m.scale(hwnd, 16)
			x := wa.Right - cw - margin
			y := wa.Bottom - ch - margin
			if x < wa.Left {
				x = wa.Left + margin
			}
			if y < wa.Top {
				y = wa.Top + margin
			}
			_, _, _ = procSetWindowPos.Call(hwnd, ^uintptr(0), uintptr(x), uintptr(y), uintptr(cw), uintptr(ch), swpFrameChanged)
			m.showOnThread(hwnd)
		} else {
			m.compact.Store(false)
			m.mu.RLock()
			prevTop := m.prevTopmost
			hasNorm := m.hasNormRect
			nrc := m.normRect
			m.mu.RUnlock()

			m.topmost.Store(prevTop)
			z := ^uintptr(1) // HWND_NOTOPMOST
			if prevTop {
				z = ^uintptr(0) // HWND_TOPMOST
			}

			wa := workArea()
			var x, y, nw, nh int32
			if hasNorm && nrc.Right-nrc.Left >= m.scale(hwnd, 360) && nrc.Bottom-nrc.Top >= m.scale(hwnd, 480) {
				x, y = nrc.Left, nrc.Top
				nw, nh = nrc.Right-nrc.Left, nrc.Bottom-nrc.Top
			} else {
				nw = m.scale(hwnd, 460)
				nh = m.scale(hwnd, 760)
				margin := m.scale(hwnd, 16)
				maxH := (wa.Bottom - wa.Top) - margin*2
				if maxH > 400 && nh > maxH {
					nh = maxH
				}
				x = wa.Right - nw - margin
				y = wa.Bottom - nh - margin
			}
			if x+nw > wa.Right {
				x = wa.Right - nw - m.scale(hwnd, 12)
			}
			if y+nh > wa.Bottom {
				y = wa.Bottom - nh - m.scale(hwnd, 12)
			}
			if x < wa.Left {
				x = wa.Left + m.scale(hwnd, 12)
			}
			if y < wa.Top {
				y = wa.Top + m.scale(hwnd, 12)
			}
			_, _, _ = procSetWindowPos.Call(hwnd, z, uintptr(x), uintptr(y), uintptr(nw), uintptr(nh), swpFrameChanged)
			m.showOnThread(hwnd)
		}
		m.pushStateOnThread(w)
		m.emitStateChange()
	})
}

func (m *Manager) SetTheme(theme string) {
	if theme != "light" {
		theme = "dark"
	}
	m.mu.Lock()
	m.theme = theme
	m.mu.Unlock()
	m.dispatch(func(_ webview2.WebView, hwnd uintptr) {
		m.applyTitlebarTheme(hwnd, theme)
	})
}

func (m *Manager) OpenTab(tab string) {
	if !m.IsNative() {
		localui.OpenBrowser(m.url)
		return
	}
	m.dispatch(func(w webview2.WebView, hwnd uintptr) {
		if m.compact.Load() {
			m.SetCompact(false)
		}
		m.showOnThread(hwnd)
		if tab != "" {
			w.Eval(fmt.Sprintf("window.__openTab && window.__openTab(%q);", tab))
		}
	})
}

func (m *Manager) SetOnStateChange(fn func(topmost, compact bool)) {
	m.mu.Lock()
	m.onStateChange = fn
	m.mu.Unlock()
}

func (m *Manager) emitStateChange() {
	m.mu.RLock()
	fn := m.onStateChange
	m.mu.RUnlock()
	if fn != nil {
		fn(m.topmost.Load(), m.compact.Load())
	}
}

func (m *Manager) pushStateOnThread(w webview2.WebView) {
	if w == nil {
		return
	}
	js := fmt.Sprintf("window.__onWinState && window.__onWinState({native:true,topmost:%v,compact:%v});",
		m.topmost.Load(), m.compact.Load())
	w.Eval(js)
}

func (m *Manager) Quit() {
	m.quitOnce.Do(func() {
		m.closing.Store(true)
		m.mu.RLock()
		w := m.wv
		hwnd := m.hwnd
		fb := m.fallback
		m.mu.RUnlock()
		if fb || w == nil || hwnd == 0 {
			return
		}
		w.Dispatch(func() {
			_, _, _ = procDestroyWindow.Call(hwnd)
		})
		select {
		case <-m.done:
		case <-time.After(1500 * time.Millisecond):
		}
	})
}
