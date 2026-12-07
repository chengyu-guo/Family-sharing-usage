//go:build windows

package tray

import (
	"context"
	"fmt"
	"strings"

	"github.com/energye/systray"

	"agy-helper/internal/autostart"
	"agy-helper/internal/desktopwin"
	"agy-helper/internal/localui"
	"agy-helper/internal/reporter"
	"agy-helper/internal/updater"
)

func Run(engine *reporter.Engine, ui *localui.Server, openOnStart bool) {
	var win *desktopwin.Manager

	systray.Run(func() {
		systray.SetIcon(BuildTrayICO())
		systray.SetTitle("Antigravity 额度小助手")
		systray.SetTooltip("Antigravity 额度小助手")

		win = desktopwin.Start(ui.URL(), openOnStart, BuildWindowICO())
		ui.SetWindow(win)
		ui.SetQuit(func() {
			if win != nil {
				win.Quit()
			}
			systray.Quit()
		})

		mStatus := systray.AddMenuItem("状态：正在初始化...", "连接与同步状态")
		mStatus.Disable()
		mQuota := systray.AddMenuItem("额度：等待数据...", "共享池余量")
		mQuota.Disable()
		mLive := systray.AddMenuItem("当前会话：读取中...", "最近一次对话的上下文占用与输出速率")
		mLive.Disable()
		mToday := systray.AddMenuItem("今日我：统计中...", "今天我消耗了多少共享额度（按计费成本折算）")
		mToday.Disable()
		mWeek := systray.AddMenuItem("本周我：等待数据...", "本周窗口内我约占多少共享额度")
		mWeek.Disable()
		systray.AddSeparator()

		mToggle := systray.AddMenuItem("显示 / 隐藏面板", "左键点击托盘图标可快速切换")
		mCompact := systray.AddMenuItemCheckbox("迷你悬浮模式", "收缩为角落迷你实时浮窗", win.IsCompact())
		mTopmost := systray.AddMenuItemCheckbox("窗口置顶", "将小助手窗口保持在最前", win.IsTopmost())
		mSync := systray.AddMenuItem("立即同步 / 续传", "立即上报并刷新额度")
		mUpdate := systray.AddMenuItem("检查更新", "检查并一键升级客户端版本")
		mAuto := systray.AddMenuItemCheckbox("开机自动启动", "免提权随系统静默启动到托盘", autostart.IsEnabled())
		systray.AddSeparator()
		mQuit := systray.AddMenuItem("退出小助手", "停止后台统计")

		if !win.IsNative() {
			mCompact.Hide()
			mTopmost.Hide()
		}

		win.SetOnStateChange(func(topmost, compact bool) {
			if topmost {
				mTopmost.Check()
			} else {
				mTopmost.Uncheck()
			}
			if compact {
				mCompact.Check()
			} else {
				mCompact.Uncheck()
			}
		})

		systray.SetOnClick(func(_ systray.IMenu) {
			win.Toggle()
		})
		systray.SetOnRClick(func(menu systray.IMenu) {
			_ = menu.ShowMenu()
		})

		mToggle.Click(func() {
			win.Toggle()
		})
		mCompact.Click(func() {
			win.SetCompact(!win.IsCompact())
		})
		mTopmost.Click(func() {
			win.SetTopmost(!win.IsTopmost())
		})
		mSync.Click(func() {
			go func() { _ = engine.SyncOnce() }()
		})
		mUpdate.Click(func() {
			win.OpenTab("settings")
			if u := ui.GetUpdater(); u != nil {
				go func() {
					if res, err := u.Check(context.Background()); err == nil && res.HasUpdate {
						ui.NotifyUpdateAvailable(res)
					}
				}()
			}
		})
		ui.SetOnUpdateAvailable(func(res updater.CheckResult) {
			if res.HasUpdate && res.LatestVersion != "" {
				mUpdate.SetTitle(fmt.Sprintf("发现新版本 %s", res.LatestVersion))
			}
		})
		if u := ui.GetUpdater(); u != nil {
			if lc := u.Status().LastCheck; lc != nil && lc.HasUpdate && lc.LatestVersion != "" {
				mUpdate.SetTitle(fmt.Sprintf("发现新版本 %s", lc.LatestVersion))
			}
		}
		mAuto.Click(func() {
			next := !mAuto.Checked()
			if err := autostart.SetEnabled(next); err == nil {
				if next {
					mAuto.Check()
				} else {
					mAuto.Uncheck()
				}
			}
		})
		mQuit.Click(func() {
			if win != nil {
				win.Quit()
			}
			systray.Quit()
		})

		updateMenu := func(st reporter.LiveStatus) {
			if !st.Configured {
				mStatus.SetTitle("状态：待绑定车队接入码")
			} else if st.ServerOnline {
				mStatus.SetTitle(fmt.Sprintf("状态：在线 (%s)", st.CarName))
			} else if st.OfflineQueueLen > 0 {
				mStatus.SetTitle(fmt.Sprintf("状态：离线续传中（待补传 %d 条）", st.OfflineQueueLen))
			} else {
				mStatus.SetTitle("状态：服务端未连接（自动重试）")
			}

			quotaText := formatQuotaLine(st)
			mQuota.SetTitle(quotaText)
			mToday.SetTitle(st.TodayLine())
			mWeek.SetTitle(st.WeekLine())
			liveText := st.LiveLine()
			mLive.SetTitle(liveText)
			systray.SetTooltip(truncRunes("Antigravity 额度小助手\n"+quotaText, 120))
		}

		engine.SetOnUpdate(updateMenu)
		updateMenu(engine.GetStatus())
	}, func() {
		if win != nil {
			win.Quit()
		}
		ui.Close()
	})
}

func formatQuotaLine(st reporter.LiveStatus) string {
	var parts []string
	if st.LocalQuota != nil && len(st.LocalQuota.Groups) > 0 {
		for _, g := range st.LocalQuota.Groups {
			for _, b := range g.Buckets {
				if b.Window == "5h" {
					parts = append(parts, fmt.Sprintf("%s %d%%", shortGroup(g.Name), int(b.RemainingFraction*100)))
				}
			}
		}
	} else if st.ServerMe != nil && len(st.ServerMe.LatestQuota) > 0 {
		for _, q := range st.ServerMe.LatestQuota {
			if w, _ := q["window"].(string); w == "5h" {
				gn, _ := q["group_name"].(string)
				rem, _ := q["remaining_fraction"].(float64)
				parts = append(parts, fmt.Sprintf("%s %d%%", shortGroup(gn), int(rem*100)))
			}
		}
	}
	if len(parts) == 0 {
		return "额度：暂无数据"
	}
	return "5h 余量：" + strings.Join(parts, " | ")
}

func shortGroup(name string) string {
	ln := strings.ToLower(name)
	if strings.Contains(ln, "claude") || strings.Contains(ln, "gpt") {
		return "Claude"
	}
	if strings.Contains(ln, "gemini") {
		return "Gemini"
	}
	return name
}

func truncRunes(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}
