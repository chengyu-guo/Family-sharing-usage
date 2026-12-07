package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"agy-helper/internal/config"
	"agy-helper/internal/desktopwin"
	"agy-helper/internal/localui"
	"agy-helper/internal/reporter"
	"agy-helper/internal/singleinst"
	"agy-helper/internal/tray"
	"agy-helper/internal/updater"
	"agy-helper/internal/version"
)

func main() {
	updater.CleanupOldBinary()

	cfgFlag := flag.String("config", "", "配置文件路径（默认 ~/.agy-helper/config.json 或同目录 config.json）")
	pairFlag := flag.String("pair", "", "通过车主接入码 (AGY-...) 直接绑定并保存配置")
	dryRunFlag := flag.Bool("dry-run", false, "仅本地扫描并打印将上报的 JSON（不联网、不改状态）")
	onceFlag := flag.Bool("once", false, "执行一次同步/续传后退出")
	loopFlag := flag.Int("loop", 0, "命令行常驻模式间隔秒数（例如 --loop 300）")
	headlessFlag := flag.Bool("headless", false, "无托盘纯后台运行（适合服务器/命令行）")
	trayFlag := flag.Bool("tray", false, "启动后静默最小化到托盘（开机自启使用）")
	portFlag := flag.Int("port", 0, "本地小助手面板端口（0 为自动分配）")
	quotaFlag := flag.String("quota", "", "额度采样：auto=有车队时听服务端安排，单机时按本机活动采样（默认）| always=每 5 分钟采样 | never=不采样")
	liveFlag := flag.Bool("live", false, "打印最近一次会话的上下文 / 速率快照后退出（不联网）")
	versionFlag := flag.Bool("version", false, "打印版本号并退出")
	waitPidFlag := flag.Int("wait-pid", 0, "升级重启时等待上一实例退出的 PID")
	flag.Parse()

	if *versionFlag {
		fmt.Printf("agy-helper %s (%s)\n", version.Version, version.EffectiveRepo())
		return
	}

	cfg, cfgPath, err := config.Load(*cfgFlag)
	if err != nil {
		fmt.Fprintf(os.Stderr, "加载配置失败: %v\n", err)
		os.Exit(1)
	}

	if *pairFlag != "" {
		parsed, err := config.ParseInviteCode(*pairFlag)
		if err != nil {
			fmt.Fprintf(os.Stderr, "接入码无效: %v\n", err)
			os.Exit(1)
		}
		parsed.MachineID = cfg.MachineID
		if err := config.Save(cfgPath, parsed); err != nil {
			fmt.Fprintf(os.Stderr, "保存配置失败: %v\n", err)
			os.Exit(1)
		}
		cfg = parsed
		fmt.Printf("绑定成功！车队：%s，成员：%s，配置已保存到 %s\n", cfg.CarName, cfg.MemberName, cfgPath)
		if !*onceFlag && *loopFlag == 0 && !*dryRunFlag && !*liveFlag {
			return
		}
	}

	switch q := strings.ToLower(strings.TrimSpace(*quotaFlag)); q {
	case "":
	case "auto", "always", "never":
		cfg.QuotaSampling = q
	default:
		fmt.Fprintf(os.Stderr, "--quota 只能是 auto / always / never，收到 %q\n", *quotaFlag)
		os.Exit(2)
	}

	store, err := reporter.OpenStateStore()
	if err != nil {
		fmt.Fprintf(os.Stderr, "初始化状态目录失败: %v\n", err)
		os.Exit(1)
	}
	engine := reporter.NewEngine(cfg, cfgPath, store)

	// --live mode
	if *liveFlag {
		engine.RefreshLocalScan()
		engine.RefreshLive()
		st := engine.GetStatus()
		raw, _ := json.MarshalIndent(st.LiveSessions, "", "  ")
		fmt.Println(string(raw))
		fmt.Fprintln(os.Stderr, st.LiveLine())
		return
	}

	// --dry-run mode
	if *dryRunFlag {
		payload, scan := engine.DryRunPayload()
		raw, _ := json.MarshalIndent(payload, "", "  ")
		fmt.Println(string(raw))
		fmt.Fprintf(os.Stderr, "\n[Dry-Run 汇总] 会话数=%d | 今日=%d | 近7天=%d | 累计=%d | 额度快照=%v\n",
			scan.TotalSessions, scan.TodayTokens, scan.WeekTokens, scan.TotalTokens, payload.Quota != nil)
		return
	}

	// --once mode
	if *onceFlag {
		if !cfg.IsConfigured() {
			fmt.Fprintln(os.Stderr, "尚未配置，请先使用 --pair AGY-... 绑定接入码")
			os.Exit(1)
		}
		if err := engine.SyncOnce(); err != nil {
			fmt.Fprintf(os.Stderr, "同步失败（如为网络中断已存入离线队列）: %v\n", err)
			os.Exit(1)
		}
		fmt.Println("同步成功")
		return
	}

	// Single-instance guard for daemon / tray mode
	var lock *singleinst.Lock
	if *waitPidFlag > 0 {
		deadline := time.Now().Add(10 * time.Second)
		for {
			lock, err = singleinst.Acquire("UltraAntigravityUsageHelper")
			if err == nil || time.Now().After(deadline) {
				break
			}
			time.Sleep(150 * time.Millisecond)
		}
	} else {
		lock, err = singleinst.Acquire("UltraAntigravityUsageHelper")
	}
	if err != nil {
		if !*headlessFlag && *loopFlag == 0 {
			desktopwin.FocusExisting()
		}
		fmt.Fprintln(os.Stderr, "Antigravity 额度小助手已在后台运行。")
		return
	}
	defer lock.Release()

	stopCh := make(chan struct{})
	startSyncLoop := func(overrideInterval int) {
		go func() {
			_ = engine.SyncOnce()
			for {
				intervalSec := overrideInterval
				if intervalSec <= 0 {
					intervalSec = engine.GetStatus().HeartbeatSec
				}
				if intervalSec < 30 {
					intervalSec = 300
				}
				// When offline queue has pending items, retry faster (every 60s) so resume is prompt!
				if engine.GetStatus().OfflineQueueLen > 0 && intervalSec > 60 {
					intervalSec = 60
				}
				select {
				case <-stopCh:
					return
				case <-time.After(time.Duration(intervalSec) * time.Second):
					_ = engine.SyncOnce()
				}
			}
		}()
	}

	if *headlessFlag || *loopFlag > 0 {
		startSyncLoop(*loopFlag)
		fmt.Printf("Antigravity 用量上报已在后台运行（心跳间隔 %ds，支持离线续传）\n", maxInt(*loopFlag, cfg.HeartbeatIntervalSec))
		sigCh := make(chan os.Signal, 1)
		signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
		<-sigCh
		close(stopCh)
		return
	}

	ui, err := localui.Start(engine, *portFlag)
	if err != nil {
		fmt.Fprintf(os.Stderr, "启动本地助手面板失败: %v\n", err)
		os.Exit(1)
	}
	upd := updater.New(version.Version, version.EffectiveRepo(), func() string {
		return engine.GetConfig().AgyProxy
	})
	ui.SetUpdater(upd)
	upd.StartBackgroundCheck(stopCh, ui.NotifyUpdateAvailable)

	startSyncLoop(0)
	// Live session view: poll the newest conversation file every few seconds (cheap when idle).
	go func() {
		engine.RefreshLive()
		t := time.NewTicker(4 * time.Second)
		defer t.Stop()
		for {
			select {
			case <-stopCh:
				return
			case <-t.C:
				engine.RefreshLive()
			}
		}
	}()
	// Open the native desktop window immediately unless launched with --tray (autostart)
	tray.Run(engine, ui, !*trayFlag)
	close(stopCh)
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
