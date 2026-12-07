//go:build !windows

package tray

import (
	"fmt"
	"os"
	"os/signal"
	"syscall"

	"agy-helper/internal/localui"
	"agy-helper/internal/reporter"
)

func Run(engine *reporter.Engine, ui *localui.Server, openOnStart bool) {
	fmt.Printf("Antigravity 额度小助手已启动，面板地址：%s\n", ui.URL())
	if openOnStart {
		localui.OpenBrowser(ui.URL())
	}
	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	<-sigCh
	ui.Close()
}
