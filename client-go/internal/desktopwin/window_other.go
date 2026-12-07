//go:build !windows

package desktopwin

import (
	"sync"
	"sync/atomic"

	"agy-helper/internal/localui"
)

const WindowTitle = "Antigravity 额度小助手"

func FocusExisting() bool {
	return false
}

type Manager struct {
	url     string
	topmost atomic.Bool
	compact atomic.Bool

	mu            sync.RWMutex
	onStateChange func(topmost, compact bool)
}

func Start(url string, openOnStart bool, _ []byte) *Manager {
	m := &Manager{url: url}
	if openOnStart {
		localui.OpenBrowser(url)
	}
	return m
}

func (m *Manager) IsNative() bool                  { return false }
func (m *Manager) Show()                           { localui.OpenBrowser(m.url) }
func (m *Manager) Hide()                           {}
func (m *Manager) Toggle()                         { localui.OpenBrowser(m.url) }
func (m *Manager) IsTopmost() bool                 { return m.topmost.Load() }
func (m *Manager) SetTopmost(on bool)              { m.topmost.Store(on) }
func (m *Manager) IsCompact() bool                 { return m.compact.Load() }
func (m *Manager) SetCompact(on bool)              { m.compact.Store(on) }
func (m *Manager) SetTheme(string)                 {}
func (m *Manager) OpenTab(string)                  { localui.OpenBrowser(m.url) }
func (m *Manager) SetOnStateChange(fn func(bool, bool)) {
	m.mu.Lock()
	m.onStateChange = fn
	m.mu.Unlock()
}
func (m *Manager) Quit() {}
