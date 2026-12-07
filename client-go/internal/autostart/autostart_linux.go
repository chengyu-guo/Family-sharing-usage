//go:build linux

package autostart

import (
	"fmt"
	"os"
	"path/filepath"
)

func desktopPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".config", "autostart", "agy-helper.desktop"), nil
}

func IsEnabled() bool {
	p, err := desktopPath()
	if err != nil {
		return false
	}
	_, err = os.Stat(p)
	return err == nil
}

func SetEnabled(enable bool) error {
	p, err := desktopPath()
	if err != nil {
		return err
	}
	if !enable {
		_ = os.Remove(p)
		return nil
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
		return err
	}
	content := fmt.Sprintf("[Desktop Entry]\nType=Application\nName=Antigravity 额度小助手\nExec=%s\nX-GNOME-Autostart-enabled=true\n", exe)
	return os.WriteFile(p, []byte(content), 0o644)
}
