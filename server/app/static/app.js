(() => {
  const state = {
    tab: "overview",
    days: 7,
    overview: null,
    selectedCarId: null,
    allCars: [],
    carMembers: [],
    reconcileData: null,
    anomalies: [],
    modalOnConfirm: null,
  };

  const CAR_TYPE_LABELS = {
    shared: "共享车",
    duo: "二人车",
    friends: "朋友车",
    web: "Web车",
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.add("hidden"), 2600);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtNum(n) {
    const v = Number(n || 0);
    if (v >= 1_000_000_000) return (v / 1_000_000_000).toFixed(2) + "B";
    if (v >= 1_000_000) return (v / 1_000_000).toFixed(2) + "M";
    if (v >= 1_000) return (v / 1_000).toFixed(1) + "K";
    return String(Math.round(v));
  }

  function fmtAge(sec) {
    if (sec === null || sec === undefined) return "从未上报";
    if (sec < 60) return `${sec} 秒前`;
    if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
    if (sec < 86400) return `${(sec / 3600).toFixed(1)} 小时前`;
    return `${Math.floor(sec / 86400)} 天前`;
  }

  function fmtCountdown(resetIso) {
    if (!resetIso) return "";
    const diff = (new Date(resetIso).getTime() - Date.now()) / 1000;
    if (Number.isNaN(diff) || diff <= 0) return "即将重置";
    const h = Math.floor(diff / 3600);
    const m = Math.floor((diff % 3600) / 60);
    return h > 0 ? `${h}h ${m}m 后重置` : `${m}m 后重置`;
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    if (res.status === 401) {
      showLogin();
      throw new Error("未登录或会话已过期");
    }
    if (!res.ok) {
      let detail = `请求失败 (${res.status})`;
      try {
        const j = await res.json();
        if (j.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
      } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  }

  async function copyText(text, label = "已复制") {
    try {
      await navigator.clipboard.writeText(text);
      showToast(label);
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      showToast(label);
    }
  }

  function showLogin() {
    $("app-view").classList.add("hidden");
    $("login-view").classList.remove("hidden");
    $("admin-key-input").focus();
  }

  function showApp() {
    $("login-view").classList.add("hidden");
    $("app-view").classList.remove("hidden");
  }

  function openModal(title, bodyHtml, onConfirm) {
    $("modal-title").textContent = title;
    $("modal-body").innerHTML = bodyHtml;
    state.modalOnConfirm = onConfirm;
    $("modal-backdrop").classList.remove("hidden");
  }

  function closeModal() {
    $("modal-backdrop").classList.add("hidden");
    state.modalOnConfirm = null;
  }

  function getSelectedCarSummary() {
    if (!state.overview || !state.overview.cars.length) return null;
    return (
      state.overview.cars.find((c) => c.car.id === state.selectedCarId) ||
      state.overview.cars[0]
    );
  }

  async function loadAll() {
    try {
      const [overview, allCars] = await Promise.all([
        api(`/api/admin/overview?days=${state.days}`),
        api("/api/admin/cars"),
      ]);
      state.overview = overview;
      state.allCars = allCars;

      if (overview.cars.length > 0) {
        const exists = overview.cars.some((c) => c.car.id === state.selectedCarId);
        if (!exists) state.selectedCarId = overview.cars[0].car.id;
      } else {
        state.selectedCarId = null;
      }

      if (state.selectedCarId) {
        const [members, anomalies, rec] = await Promise.all([
          api(`/api/admin/members?car_id=${state.selectedCarId}`),
          api(`/api/admin/anomalies?car_id=${state.selectedCarId}&status=open`),
          api(`/api/admin/cars/${state.selectedCarId}/reconcile?hours=24`),
        ]);
        state.carMembers = members;
        state.anomalies = anomalies;
        state.reconcileData = rec;
      } else {
        state.carMembers = [];
        state.anomalies = [];
        state.reconcileData = null;
      }

      renderAll();
    } catch (err) {
      if (err.message !== "未登录或会话已过期") {
        showToast(err.message);
      }
    }
  }

  function renderAll() {
    renderFleetStrip();
    const cur = getSelectedCarSummary();
    const totalOpen = (state.overview?.cars || []).reduce((acc, c) => acc + (c.open_anomaly_count || 0), 0);
    const badge = $("anomaly-tab-badge");
    if (totalOpen > 0) {
      badge.textContent = String(totalOpen);
      badge.classList.remove("hidden");
    } else {
      badge.classList.add("hidden");
    }

    if (!cur) {
      $("no-cars-box").classList.remove("hidden");
      $("tab-overview").classList.add("hidden");
      $("tab-reconcile").classList.add("hidden");
      $("tab-settings").classList.toggle("hidden", state.tab !== "settings");
      if (state.tab === "settings") renderSettings();
      return;
    }

    $("no-cars-box").classList.add("hidden");
    $("tab-overview").classList.toggle("hidden", state.tab !== "overview");
    $("tab-reconcile").classList.toggle("hidden", state.tab !== "reconcile");
    $("tab-settings").classList.toggle("hidden", state.tab !== "settings");

    renderOverview(cur);
    renderReconcile(cur);
    renderSettings();
  }

  function renderFleetStrip() {
    const strip = $("fleet-strip");
    const cars = state.overview?.cars || [];
    if (!cars.length) {
      strip.innerHTML = "";
      return;
    }
    strip.innerHTML =
      cars
        .map((item) => {
          const c = item.car;
          const active = c.id === state.selectedCarId ? "active" : "";
          const quota5h = (item.latest_quota || [])
            .filter((q) => q.window === "5h")
            .map((q) => `${q.canonical_group === "claude_gpt" ? "Claude" : q.canonical_group === "gemini" ? "Gemini" : q.group_name} ${Math.round(q.remaining_fraction * 100)}%`)
            .join(" · ");
          const anomBadge =
            item.open_anomaly_count > 0
              ? `<span class="badge badge-red">${item.open_anomaly_count} 异常</span>`
              : `<span class="badge badge-green">正常</span>`;
          return `
            <div class="car-pill ${active}" data-car-id="${c.id}">
              <div class="car-pill-head">
                <span class="car-pill-name">${esc(c.name)}</span>
                ${anomBadge}
              </div>
              <div class="car-pill-meta">
                <span>${esc(c.tier)} · ${esc(CAR_TYPE_LABELS[c.car_type] || c.car_type)}</span>
                <span>${item.online_count}/${item.active_member_count} 在线</span>
              </div>
              <div class="muted" style="margin-top:4px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">
                ${esc(quota5h || "暂无池子快照")}
              </div>
            </div>
          `;
        })
        .join("") +
      `<div class="car-pill" id="strip-add-car" style="min-width:120px; display:flex; align-items:center; justify-content:center; border-style:dashed; color:var(--primary); font-weight:600;">+ 新建车队</div>`;

    strip.querySelectorAll(".car-pill[data-car-id]").forEach((el) => {
      el.addEventListener("click", () => {
        state.selectedCarId = Number(el.dataset.carId);
        loadAll();
      });
    });
    const addBtn = $("strip-add-car");
    if (addBtn) addBtn.addEventListener("click", openCreateCarModal);
  }

  function renderOverview(cur) {
    const c = cur.car;
    $("period-col-head").textContent = state.days === 1 ? "今日 Token" : `近 ${state.days} 天 Token`;
    $("members-table-title").textContent = `${c.name} — 成员用量明细`;
    $("car-meta-subtitle").textContent =
      `档位 ${c.tier} · ${CAR_TYPE_LABELS[c.car_type] || c.car_type} · 席位上限 ${c.max_seats} · 心跳间隔 ${c.heartbeat_interval_sec}s · 分配模式：${c.share_mode === "weighted" ? "按权重" : "均分"}${c.notes ? " · " + c.notes : ""}`;

    // Alert banner
    const banner = $("car-alert-banner");
    if (cur.open_anomalies && cur.open_anomalies.length > 0) {
      const latest = cur.open_anomalies[0];
      banner.innerHTML = `
        <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
          <div>
            <span class="badge badge-red">未处理异常 (${cur.open_anomalies.length})</span>
            <strong style="margin-left:8px;">${esc(latest.summary)}</strong>
          </div>
          <button class="btn btn-sm btn-danger" id="goto-reconcile-btn">去对账处置</button>
        </div>
      `;
      banner.classList.remove("hidden");
      $("goto-reconcile-btn").addEventListener("click", () => switchTab("reconcile"));
    } else {
      banner.classList.add("hidden");
    }

    // Pool cards
    const poolEl = $("pool-cards");
    const quotas = cur.latest_quota || [];
    if (!quotas.length) {
      $("pool-updated-at").textContent = "";
      poolEl.innerHTML = `<div class="muted" style="padding:18px 0;">暂无额度快照（任意成员或车主运行小助手且客户端开启后自动上报）</div>`;
    } else {
      $("pool-updated-at").textContent = `最新快照：${quotas[0].ts.replace("T", " ").slice(0, 19)} UTC`;
      const grouped = {};
      quotas.forEach((q) => {
        if (!grouped[q.canonical_group]) grouped[q.canonical_group] = [];
        grouped[q.canonical_group].push(q);
      });
      poolEl.innerHTML = Object.entries(grouped)
        .map(([cg, items]) => {
          const modeInfo = cur.pool_modes?.[cg];
          const modeLabel =
            modeInfo?.effective_mode === "per_member"
              ? `<span class="badge badge-blue" title="${esc(modeInfo.reason)}">各自独立池</span>`
              : `<span class="badge badge-amber" title="${esc(modeInfo?.reason || "")}">全车共享池</span>`;
          const rows = items
            .map((q) => {
              const pct = Math.round(q.remaining_fraction * 100);
              const barCls = pct <= 20 ? "bar-red" : pct <= 45 ? "bar-amber" : "bar-green";
              return `
                <div style="margin-top:8px;">
                  <div style="display:flex; justify-content:space-between; font-size:12px; margin-bottom:3px;">
                    <span>${esc(q.window)} 窗口 ${q.disabled ? "(已受限)" : ""}</span>
                    <span><strong>${pct}%</strong> <span class="muted">${esc(fmtCountdown(q.reset_time))}</span></span>
                  </div>
                  <div class="bar-track"><div class="bar-fill ${barCls}" style="width:${pct}%"></div></div>
                </div>
              `;
            })
            .join("");
          return `
            <div style="padding:10px 12px; border:1px solid var(--border); border-radius:10px; margin-bottom:10px;">
              <div style="display:flex; justify-content:space-between; align-items:center;">
                <strong>${esc(items[0].group_name)}</strong>
                ${modeLabel}
              </div>
              ${rows}
            </div>
          `;
        })
        .join("");
    }

    renderAttribution(cur);

    // Pool chart SVG
    renderPoolChart(cur.pool_history || []);
    renderTransfers(cur);

    // Members table
    const tbody = $("members-tbody");
    if (!cur.members.length) {
      tbody.innerHTML = `<tr><td colspan="9" class="empty-state">该车队还没有成员，点右上角「+ 添加成员」即可生成接入码。</td></tr>`;
      return;
    }
    tbody.innerHTML = cur.members
      .map((m) => {
        const modelsHtml = Object.entries(m.models || {})
          .sort((a, b) => b[1].total - a[1].total)
          .slice(0, 3)
          .map(([mn, v]) => `<span class="chip" title="P:${v.prompt} O:${v.output} C:${v.cached} T:${v.thought}">${esc(mn)} ${fmtNum(v.total)}</span>`)
          .join("");
        const kvRate = Math.round((m.kv_hit_rate || 0) * 100);
        const expPct = Math.round((m.expected_share || 0) * 100);
        const deltaPct = Number(m.transfer_delta_pct || 0);
        const deltaTxt = deltaPct !== 0 ? ` (${deltaPct > 0 ? "+" : ""}${deltaPct.toFixed(1).replace(/\.0$/, "")}%)` : "";
        const sharePools = Object.values(m.share_7d || {}).filter((p) => p.used_pct != null);
        const actPct = m.actual_share != null ? Math.round(m.actual_share * 1000) / 10 : null;
        const ratioWidth = actPct != null && expPct > 0 ? Math.min(100, Math.round((actPct / expPct) * 100)) : 0;
        const barCls = m.share_exceeded ? "bar-red" : ratioWidth > 90 ? "bar-amber" : "bar-blue";
        const shareTip = sharePools.length
          ? sharePools
              .map((p) => `${p.group_name}：7 天已用池子 ${p.used_pct}% / 应得 ${p.allowance_pct}%（7 天总额 ${p.capacity_pct}%${p.bonus_pct > 0 ? `，含提前重置补回 ${p.bonus_pct}%` : ""}）`)
              .join("\n")
          : m.share_status === "uncalibrated"
            ? "额度换算还在校准（需要池子在采样期间累计下降 ≥2%），校准前不判定超限"
            : "暂无额度快照，无法判定";
        const actTxt = actPct != null ? `已用 ${actPct}%` : m.share_status === "uncalibrated" ? "校准中" : "无额度数据";
        const perPoolHtml = sharePools.length > 1
          ? sharePools.map((p) => `<div class="muted" style="font-size:11px;">${esc(p.group_name)} ${p.used_pct}% / ${p.allowance_pct}%</div>`).join("")
          : "";
        const flagsHtml = (m.flags || []).length
          ? m.flags.map((f) => `<span class="badge ${f.includes("删库") ? "badge-red" : "badge-amber"}">${esc(f)}</span>`).join(" ")
          : `<span class="badge badge-green">正常</span>`;

        const poolEstParts = Object.values(m.pool_estimate || {})
          .filter((p) => p && p.est_drop != null)
          .map((p) => `${esc(p.group_name)} ${fmtPct(p.est_drop)}`);
        const poolEstHtml = poolEstParts.length ? poolEstParts.join("<br>") : "—";

        return `
          <tr>
            <td>
              <div style="font-weight:600;">
                ${esc(m.name)}
                ${m.role === "owner" ? '<span class="badge badge-blue">车主</span>' : ""}
                ${!m.active ? '<span class="badge badge-gray">已停用</span>' : ""}
              </div>
              <div class="muted">${esc(m.last_account_email || m.last_machine || "未上报设备信息")}</div>
            </td>
            <td>
              <div><span class="dot ${m.online ? "dot-on" : "dot-off"}"></span>${m.online ? "在线" : "离线"}</div>
              <div class="muted">${esc(fmtAge(m.last_seen_age_sec))}</div>
            </td>
            <td class="mono" title="有效加权: ${m.today.effective}">${fmtNum(m.today.total)}</td>
            <td class="mono" title="有效加权: ${m.period.effective}"><strong>${fmtNum(m.period.total)}</strong></td>
            <td class="mono">${fmtNum(m.all_time.total)}</td>
            <td>
              <div class="model-chips">${modelsHtml || '<span class="muted">-</span>'}</div>
              <div class="muted" style="margin-top:3px;">KV 缓存命中：${kvRate}%</div>
            </td>
            <td style="min-width:130px;" title="${esc(shareTip)}">
              <div style="display:flex; justify-content:space-between; font-size:12px;">
                <span>${esc(actTxt)}</span>
                <span class="muted" title="含本月划转/公共池调整${esc(deltaTxt)}">应得 ${expPct}%${esc(deltaTxt)}</span>
              </div>
              <div class="bar-track" style="margin-top:3px;">
                <div class="bar-fill ${barCls}" style="width:${ratioWidth}%"></div>
              </div>
              ${perPoolHtml}
            </td>
            <td>${poolEstHtml}</td>
            <td>${flagsHtml}</td>
          </tr>
        `;
      })
      .join("");
  }

  function fmtPct(x) {
    return x == null ? "—" : (x * 100).toFixed(1) + "%";
  }

  function renderTransfers(cur) {
    const qp = cur.quota_pool || {};
    const avail = Number(qp.public_available_pct || 0);
    const inTot = Number(qp.public_total_in_pct || 0);
    const clmTot = Number(qp.public_total_claimed_pct || 0);
    $("public-pool-badge").textContent = `公共池可用 ${avail.toFixed(1).replace(/\.0$/, "")}%`;
    $("transfers-subtitle").textContent = `${qp.period || "本月"} · 累计注入公共池 ${inTot.toFixed(1).replace(/\.0$/, "")}% · 已领取 ${clmTot.toFixed(1).replace(/\.0$/, "")}%`;

    const list = $("transfers-list");
    const items = qp.transfers || [];
    if (!items.length) {
      list.innerHTML = `<div class="muted">本月暂无同车额度划转或公共池流转记录。</div>`;
      return;
    }
    list.innerHTML = items
      .map((t) => {
        const amt = `${Number(t.amount_pct || 0).toFixed(1).replace(/\.0$/, "")}%`;
        let desc = "";
        if (t.kind === "transfer") {
          desc = `<strong>${esc(t.from_member_name || "?")}</strong> 向 <strong>${esc(t.to_member_name || "?")}</strong> 划转 <strong>${amt}</strong>`;
        } else if (t.kind === "to_public") {
          desc = `<strong>${esc(t.from_member_name || "?")}</strong> 放入公共池 <strong>${amt}</strong>`;
        } else {
          desc = `<strong>${esc(t.to_member_name || "?")}</strong> 从公共池领取 <strong>${amt}</strong>`;
        }
        const meta = `${esc((t.created_at || "").replace("T", " ").slice(0, 16))} · ${t.created_by === "admin" ? "车主登记" : "成员自助"}${t.note ? ` · ${esc(t.note)}` : ""}`;
        return `<div style="display:flex; justify-content:space-between; align-items:center; gap:10px; padding:8px 0; border-bottom:1px solid var(--border);">
          <div>
            <div style="font-size:13px;">${desc}</div>
            <div class="muted">${meta}</div>
          </div>
          <button class="btn btn-sm" data-del-tf="${t.id}">撤销</button>
        </div>`;
      })
      .join("");

    list.querySelectorAll("[data-del-tf]").forEach((btn) =>
      btn.addEventListener("click", async () => {
        const id = btn.dataset.delTf;
        if (!confirm("确定撤销这条额度划转记录？")) return;
        try {
          await api(`/api/admin/cars/${cur.car.id}/transfers/${id}`, { method: "DELETE" });
          showToast("已撤销划转记录");
          loadAll();
        } catch (err) {
          showToast(err.message);
        }
      })
    );
  }

  function openCreateTransferModal() {
    const cur = getCurrentCarSummary();
    if (!cur) return showToast("请先选择一个车队");
    const activeMembers = (cur.members || []).filter((m) => m.active);
    if (!activeMembers.length) return showToast("当前车队暂无启用成员");
    const opts = activeMembers
      .map((m) => `<option value="${m.id}">${esc(m.name)}（可用 ${Math.round((m.expected_share || 0) * 100)}%）</option>`)
      .join("");
    openModal(
      `登记本月额度划转（${cur.car.name}）`,
      `
        <div class="form-grid">
          <div>
            <label>操作类型</label>
            <select id="f-tf-action">
              <option value="transfer">成员之间划转</option>
              <option value="to_public">成员放入公共池</option>
              <option value="claim_public">成员从公共池领取</option>
            </select>
          </div>
          <div id="f-tf-from-wrap">
            <label>转出成员</label>
            <select id="f-tf-from">${opts}</select>
          </div>
          <div id="f-tf-to-wrap">
            <label>接收成员</label>
            <select id="f-tf-to">${opts}</select>
          </div>
          <div>
            <label>划转份额（占总车池 %）</label>
            <input id="f-tf-amt" type="number" min="0.5" max="100" step="0.5" value="5" />
          </div>
          <div>
            <label>备注（可选）</label>
            <input id="f-tf-note" placeholder="如：本月用量少转让 / 群内交易" />
          </div>
        </div>
      `,
      async () => {
        const action = $("f-tf-action").value;
        const payload = {
          action,
          from_member_id: action === "claim_public" ? null : Number($("f-tf-from").value),
          to_member_id: action === "to_public" ? null : Number($("f-tf-to").value),
          amount_pct: Number($("f-tf-amt").value),
          note: $("f-tf-note").value.trim(),
        };
        await api(`/api/admin/cars/${cur.car.id}/transfers`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        closeModal();
        showToast("额度划转已生效");
        loadAll();
      }
    );
    const syncVisibility = () => {
      const a = $("f-tf-action").value;
      $("f-tf-from-wrap").classList.toggle("hidden", a === "claim_public");
      $("f-tf-to-wrap").classList.toggle("hidden", a === "to_public");
    };
    $("f-tf-action").addEventListener("change", syncVisibility);
    syncVisibility();
  }

  function renderAttribution(cur) {
    const el = $("attribution-panel");
    if (!el) return;
    const attr = cur.attribution || {};
    const cal = cur.calibration || {};
    const keys = Object.keys(attr);
    const sampler = cur.quota_sampler || {};
    const errs = (sampler.errors || [])
      .map((e) => `<div class="attr-warn">采样警告：${esc(e.member_name || "")} ${esc(e.error || "")}</div>`)
      .join("");
    const samplerHtml = sampler.member_name
      ? `<div class="attr-line muted">额度采样机：${esc(sampler.member_name)}（最近采样 ${esc(sampler.last_quota_received_at ? String(sampler.last_quota_received_at).replace("T", " ").slice(0, 19) + " UTC" : "—")}）</div>`
      : `<div class="attr-line muted">暂无可采样的成员（需要有成员装了 agy 命令行且助手在线）</div>`;
    const groupsHtml = keys.length
      ? keys
          .map((g) => {
            const a = attr[g];
            const c = cal[g];
            let calLine = "";
            if (c && c.status === "ok") {
              const spread = c.rel_spread != null ? `误差 ±${(c.rel_spread * 100).toFixed(0)}%，` : "";
              calLine = `每 1% 额度 ≈ ${fmtNum(Math.round(c.tokens_per_pct))} 等效 tokens（${spread}${c.clean_windows} 个完整窗口，近 ${c.lookback_days} 天）`;
            } else if (c) {
              calLine = `校准数据不足：需要所有成员的助手同时在线，且池子累计下降 ≥2%（目前 ${Number(c.clean_drop_pct || 0).toFixed(1)}%）`;
            }
            const modelsHtml = c && c.status === "ok" ? renderModelFactors(c) : "";
            const rows = (a.members || [])
              .map(
                (m) => `<tr><td>${esc(m.member_name)}</td><td class="mono">${fmtPct(m.est_drop)}</td><td class="mono">${fmtNum(m.effective_tokens)}</td></tr>`
              )
              .join("");
            return `
              <div class="attr-group">
                <div><strong>${esc(a.group_name)}</strong> <span class="muted">(${a.window === "5h" ? "5 小时" : "周"}窗口，近 ${esc(a.hours)} 小时)</span></div>
                ${calLine ? `<div class="attr-line">${esc(calLine)}</div>` : ""}
                ${modelsHtml}
                <div class="attr-line">池子总下降 ${fmtPct(a.total_drop)}（以下为估算）</div>
                <div class="table-wrap"><table>
                  <thead><tr><th>成员</th><th>估算下降</th><th>等效 tokens</th></tr></thead>
                  <tbody>
                    ${rows}
                    <tr><td>未归属（网页版 / IDE / 未装助手的设备等）</td><td class="mono">${fmtPct(a.unattributed_drop)}</td><td class="mono">—</td></tr>
                  </tbody>
                </table></div>
              </div>`;
          })
          .join("")
      : `<div class="muted" style="padding:8px 0;">暂无归属数据</div>`;
    el.innerHTML = groupsHtml + samplerHtml + errs;
  }

  const KIND_LABEL = {
    unreported_drop: "额度对不上",
    pricing_drift: "计费可能变化",
    rollback: "疑似删库回退",
    session_rollback: "会话回退",
  };

  // Per-model measured cost vs list price, plus a warning when recent drops stop matching the fit.
  function renderModelFactors(c) {
    const models = Object.entries(c.models || {}).sort((x, y) => y[1].evidence_pct - x[1].evidence_pct);
    const d = c.drift || {};
    let driftHtml = "";
    if (d.status === "drift") {
      const how = d.ratio != null ? `近 48 小时额度下降是按此前校准预测的 ${Number(d.ratio).toFixed(2)} 倍` : "近 48 小时额度下降找不到对应用量";
      const who = d.main_model != null ? `，主要来自 ${d.main_model || "未分模型用量"}` : "";
      driftHtml = `<div class="attr-warn">计费可能有变化：${esc(how + who)}。校准已改为更看重最近 ${esc(c.half_life_h)} 小时的数据，几天内会自动跟上。</div>`;
    }
    if (models.length < 2 && !driftHtml) return "";
    const rows = models
      .map(([m, v]) => {
        const st = v.status === "measured"
          ? `实测${v.se != null ? `（±${(v.se * 100).toFixed(0)}%）` : ""}`
          : v.status === "drift_adjusted"
            ? "按近期计费变化修正"
            : "按价格表（用量不足或与其他模型分不开）";
        const fx = v.status === "list_price" ? "—" : `×${Number(v.factor).toFixed(2)}`;
        return `<tr><td>${esc(m || "未分模型（旧版助手）")}</td><td class="mono">${fx}</td><td class="mono">${Number(v.evidence_pct).toFixed(1)}%</td><td>${esc(st)}</td></tr>`;
      })
      .join("");
    return `${driftHtml}${models.length >= 2 ? `<div class="table-wrap"><table>
      <thead><tr><th>模型</th><th>实际/价格表</th><th>样本量</th><th>来源</th></tr></thead>
      <tbody>${rows}</tbody></table></div>
      <div class="attr-line muted">×1.00 表示和价格表比例一致；样本量 = 这个模型在完整窗口里对应的池子百分比（越近的数据权重越高）。</div>` : ""}`;
  }

  function renderPoolChart(history) {
    const box = $("pool-chart-box");
    if (!history.length) {
      box.innerHTML = `<div class="muted" style="padding:36px 0; text-align:center;">等待更多快照以绘制周额度曲线</div>`;
      return;
    }
    const groups = {};
    history.forEach((h) => {
      if (!groups[h.canonical_group]) groups[h.canonical_group] = [];
      groups[h.canonical_group].push({ t: new Date(h.ts).getTime(), y: h.remaining_fraction });
    });
    const allT = history.map((h) => new Date(h.ts).getTime());
    const minT = Math.min(...allT);
    const maxT = Math.max(...allT, minT + 60_000);
    const W = 520, H = 160, padL = 36, padR = 12, padT = 12, padB = 22;
    const colors = { gemini: "#2563eb", claude_gpt: "#d97706" };

    const grid = [0, 0.25, 0.5, 0.75, 1]
      .map((v) => {
        const y = padT + (1 - v) * (H - padT - padB);
        return `
          <line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="#e5e7eb" stroke-dasharray="3,3" />
          <text x="${padL - 6}" y="${y + 4}" text-anchor="end" font-size="10" fill="#6b7280">${Math.round(v * 100)}%</text>
        `;
      })
      .join("");

    const lines = Object.entries(groups)
      .map(([cg, pts], idx) => {
        const color = colors[cg] || (idx % 2 === 0 ? "#16a34a" : "#7c3aed");
        const coords = pts
          .map((p) => {
            const x = padL + ((p.t - minT) / (maxT - minT)) * (W - padL - padR);
            const y = padT + (1 - p.y) * (H - padT - padB);
            return `${x.toFixed(1)},${y.toFixed(1)}`;
          })
          .join(" ");
        return `<polyline fill="none" stroke="${color}" stroke-width="2.2" points="${coords}" />`;
      })
      .join("");

    const legend = Object.keys(groups)
      .map((cg, idx) => {
        const color = colors[cg] || (idx % 2 === 0 ? "#16a34a" : "#7c3aed");
        const label = cg === "claude_gpt" ? "Claude/GPT 组" : cg === "gemini" ? "Gemini 组" : cg;
        return `<span style="display:inline-flex; align-items:center; gap:5px; margin-right:12px; font-size:12px;"><span style="width:10px; height:3px; background:${color}; display:inline-block;"></span>${esc(label)}</span>`;
      })
      .join("");

    box.innerHTML = `
      <div style="margin-bottom:4px;">${legend}</div>
      <svg class="chart-svg" viewBox="0 0 ${W} ${H}">${grid}${lines}</svg>
    `;
  }

  function renderReconcile(cur) {
    // Pool mode detection panel
    const pmEl = $("pool-mode-list");
    const modes = Object.values(cur.pool_modes || {});
    if (!modes.length) {
      pmEl.innerHTML = `<div class="muted">尚无足够的跨成员额度快照，收集数据后会自动判断每个模型组是共享池还是独立池。</div>`;
    } else {
      pmEl.innerHTML = modes
        .map((m) => {
          const effBadge =
            m.effective_mode === "per_member"
              ? `<span class="badge badge-blue">生效模式：各自独立池</span>`
              : `<span class="badge badge-amber">生效模式：全车共享池</span>`;
          return `
            <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; padding:10px 12px; border:1px solid var(--border); border-radius:10px; margin-bottom:8px; flex-wrap:wrap;">
              <div>
                <strong>${esc(m.display_name)}</strong> (${esc(m.canonical_group)}) ${effBadge}
                <div class="muted" style="margin-top:3px;">${esc(m.reason)}</div>
              </div>
              <div style="display:flex; align-items:center; gap:6px;">
                <span class="muted">手动覆写：</span>
                <select class="pool-override-sel" data-group="${esc(m.canonical_group)}" style="width:auto; padding:4px 8px;">
                  <option value="auto" ${m.override_mode === "auto" ? "selected" : ""}>自动判别</option>
                  <option value="shared" ${m.override_mode === "shared" ? "selected" : ""}>强制共享池</option>
                  <option value="per_member" ${m.override_mode === "per_member" ? "selected" : ""}>强制各自独立</option>
                </select>
              </div>
            </div>
          `;
        })
        .join("");

      pmEl.querySelectorAll(".pool-override-sel").forEach((sel) => {
        sel.addEventListener("change", async () => {
          const overrides = { ...(cur.car.pool_mode_overrides || {}) };
          overrides[sel.dataset.group] = sel.value;
          try {
            await api(`/api/admin/cars/${cur.car.id}`, {
              method: "PATCH",
              body: JSON.stringify({ pool_mode_overrides: overrides }),
            });
            showToast("已更新池子判别模式");
            loadAll();
          } catch (err) {
            showToast(err.message);
          }
        });
      });
    }

    // Open anomalies
    const anEl = $("anomalies-list");
    if (!state.anomalies.length) {
      anEl.innerHTML = `<div class="muted" style="padding:12px 0;">当前车队暂无未处理异常。</div>`;
    } else {
      anEl.innerHTML = state.anomalies
        .map((a) => {
          const det = a.details || {};
          const detParts = [];
          if (det.expected_drop_fraction != null) {
            detParts.push(`预期下降 ${fmtPct(det.expected_drop_fraction)}，实际下降 ${a.drop_fraction != null ? fmtPct(a.drop_fraction) : "—"}`);
          }
          if ((det.offline_members || []).length) {
            detParts.push(`窗口内助手离线：${det.offline_members.map(esc).join("、")}`);
          }
          const detHtml = detParts.map((t) => `<div class="anomaly-detail">${t}</div>`).join("");
          const copyBtn = a.details?.alert_copy
            ? `<button class="btn btn-sm copy-alert-btn" data-copy="${esc(a.details.alert_copy)}">复制群提醒</button>`
            : "";
          return `
            <div class="anomaly-item ${a.severity === "high" ? "high" : ""}">
              <div style="display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap;">
                <div>
                  <span class="badge ${a.severity === "high" ? "badge-red" : "badge-amber"}">${esc(KIND_LABEL[a.kind] || a.kind)}</span>
                  <strong style="margin-left:6px;">${esc(a.summary)}</strong>
                </div>
                <div style="display:flex; gap:6px;">
                  ${copyBtn}
                  <button class="btn btn-sm anomaly-act-btn" data-id="${a.id}" data-status="resolved">已处理</button>
                  <button class="btn btn-sm anomaly-act-btn" data-id="${a.id}" data-status="ignored">忽略</button>
                </div>
              </div>
              <div class="muted" style="margin-top:4px;">时间：${esc(a.ts.replace("T", " ").slice(0, 19))} UTC</div>
              ${detHtml}
            </div>
          `;
        })
        .join("");

      anEl.querySelectorAll(".copy-alert-btn").forEach((b) =>
        b.addEventListener("click", () => copyText(b.dataset.copy, "已复制群内提醒话术"))
      );
      anEl.querySelectorAll(".anomaly-act-btn").forEach((b) =>
        b.addEventListener("click", async () => {
          await api(`/api/admin/anomalies/${b.dataset.id}`, {
            method: "PATCH",
            body: JSON.stringify({ status: b.dataset.status }),
          });
          showToast("已更新异常状态");
          loadAll();
        })
      );
    }

    // Reconcile windows
    const rec = state.reconcileData;
    const winEl = $("reconcile-windows-list");
    if (!rec || !rec.windows.length) {
      $("reconcile-summary-text").textContent = "";
      winEl.innerHTML = `<div class="muted" style="padding:12px 0;">近 24 小时暂无有效掉额窗口。</div>`;
    } else {
      $("reconcile-summary-text").textContent = `共 ${rec.window_count} 个掉额窗口，其中 ${rec.flagged_count} 个触发异常`;
      winEl.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>时间窗 (UTC)</th>
                <th>模型池</th>
                <th>池余量变化</th>
                <th>同窗上报量</th>
                <th>预期下降</th>
                <th>未归属</th>
                <th>判定结论</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              ${rec.windows
                .slice(0, 20)
                .map((w) => {
                  const badge =
                    w.anomaly_level === "high"
                      ? `<span class="badge badge-red">高危差额</span>`
                      : w.anomaly_level === "medium"
                        ? `<span class="badge badge-amber">偏差偏大</span>`
                        : w.anomaly_level === "low"
                          ? `<span class="badge badge-amber">无上报掉额</span>`
                          : `<span class="badge badge-green">对账正常</span>`;
                  return `
                    <tr>
                      <td class="mono">${esc(w.window_start.slice(5, 16).replace("T", " "))} ~ ${esc(w.window_end.slice(11, 16))}</td>
                      <td>${esc(w.group_name)} <span class="muted">(${w.pool_mode === "per_member" ? esc(w.scope_member_name || "个人") : "共享"})</span></td>
                      <td class="mono">${Math.round(w.start_remaining * 100)}% → ${Math.round(w.end_remaining * 100)}% (<strong>-${(w.drop_fraction * 100).toFixed(1)}%</strong>)</td>
                      <td class="mono">${fmtNum(w.reported_tokens)} <span class="muted">(等效 ${fmtNum(w.reported_effective_tokens)})</span></td>
                      <td class="mono">${fmtPct(w.expected_drop_fraction)}</td>
                      <td class="mono">${fmtPct(w.unattributed_drop)}</td>
                      <td>${badge} ${w.coverage_complete === false ? '<span class="badge badge-gray">覆盖不全</span>' : ""} <span class="muted">${esc(w.anomaly_reason || "")}</span></td>
                      <td>${w.alert_copy ? `<button class="btn btn-sm copy-win-btn" data-copy="${esc(w.alert_copy)}">复制提醒</button>` : "-"}</td>
                    </tr>
                  `;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      `;
      winEl.querySelectorAll(".copy-win-btn").forEach((b) =>
        b.addEventListener("click", () => copyText(b.dataset.copy, "已复制群内提醒话术"))
      );
    }
  }

  function renderSettings() {
    // Cars table
    const cTbody = $("settings-cars-tbody");
    if (!state.allCars.length) {
      cTbody.innerHTML = `<tr><td colspan="7" class="empty-state">暂无车队</td></tr>`;
    } else {
      cTbody.innerHTML = state.allCars
        .map((c) => {
          const ov = Object.entries(c.pool_mode_overrides || {})
            .map(([k, v]) => `${k}:${v}`)
            .join(", ");
          return `
            <tr>
              <td>
                <strong>${esc(c.name)}</strong>
                ${c.status === "archived" ? '<span class="badge badge-gray">已归档</span>' : ""}
                <div class="muted">${esc(c.notes || "")}</div>
              </td>
              <td>${esc(c.tier)} · ${esc(CAR_TYPE_LABELS[c.car_type] || c.car_type)}</td>
              <td>${c.max_seats} 人</td>
              <td class="mono">${c.heartbeat_interval_sec}s / ${Math.round(c.alert_tolerance * 100)}%</td>
              <td>${c.share_mode === "weighted" ? "按权重" : "均分"}</td>
              <td class="muted">${esc(ov || "全部自动")}</td>
              <td>
                <div style="display:flex; gap:6px;">
                  <button class="btn btn-sm edit-car-btn" data-id="${c.id}">编辑</button>
                  <button class="btn btn-sm btn-danger del-car-btn" data-id="${c.id}" data-name="${esc(c.name)}">删除</button>
                </div>
              </td>
            </tr>
          `;
        })
        .join("");

      cTbody.querySelectorAll(".edit-car-btn").forEach((b) => {
        b.addEventListener("click", () => {
          const car = state.allCars.find((x) => x.id === Number(b.dataset.id));
          if (car) openEditCarModal(car);
        });
      });
      cTbody.querySelectorAll(".del-car-btn").forEach((b) => {
        b.addEventListener("click", async () => {
          if (!confirm(`确定删除车队「${b.dataset.name}」及其全部成员与历史记录？此操作不可恢复。`)) return;
          await api(`/api/admin/cars/${b.dataset.id}`, { method: "DELETE" });
          showToast("已删除车队");
          loadAll();
        });
      });
    }

    // Selected car members table
    const cur = getSelectedCarSummary();
    $("settings-members-title").textContent = cur
      ? `「${cur.car.name}」成员与一键接入码`
      : "成员与接入码";

    const mTbody = $("settings-members-tbody");
    if (!state.carMembers.length) {
      mTbody.innerHTML = `<tr><td colspan="6" class="empty-state">该车队暂无成员</td></tr>`;
      return;
    }
    const pubUrl = state.overview?.public_url || location.origin;
    mTbody.innerHTML = state.carMembers
      .map((m) => {
        const cfgJson = JSON.stringify(
          {
            server_url: pubUrl,
            member_token: m.token,
            member_name: m.name,
            car_name: m.car_name,
            heartbeat_interval_sec: m.heartbeat_interval_sec,
          },
          null,
          2
        );
        return `
          <tr>
            <td><strong>${esc(m.name)}</strong></td>
            <td>${m.role === "owner" ? '<span class="badge badge-blue">车主</span>' : "成员"}</td>
            <td class="mono">${m.share_weight}</td>
            <td>${m.active ? '<span class="badge badge-green">启用</span>' : '<span class="badge badge-gray">已停用</span>'}</td>
            <td>
              <div style="display:flex; gap:6px; flex-wrap:wrap;">
                <button class="btn btn-sm btn-primary copy-invite-btn" data-code="${esc(m.invite_code)}">复制接入码</button>
                <button class="btn btn-sm copy-cfg-btn" data-cfg="${esc(cfgJson)}">复制 config.json</button>
              </div>
            </td>
            <td>
              <div style="display:flex; gap:6px; flex-wrap:wrap;">
                <button class="btn btn-sm edit-member-btn" data-id="${m.id}">编辑/换车</button>
                <button class="btn btn-sm rotate-token-btn" data-id="${m.id}" data-name="${esc(m.name)}">重置 Token</button>
                <button class="btn btn-sm btn-danger del-member-btn" data-id="${m.id}" data-name="${esc(m.name)}">移除</button>
              </div>
            </td>
          </tr>
        `;
      })
      .join("");

    mTbody.querySelectorAll(".copy-invite-btn").forEach((b) =>
      b.addEventListener("click", () => copyText(b.dataset.code, "已复制成员一键接入码（发给车友粘贴即可）"))
    );
    mTbody.querySelectorAll(".copy-cfg-btn").forEach((b) =>
      b.addEventListener("click", () => copyText(b.dataset.cfg, "已复制 config.json"))
    );
    mTbody.querySelectorAll(".edit-member-btn").forEach((b) => {
      b.addEventListener("click", () => {
        const mem = state.carMembers.find((x) => x.id === Number(b.dataset.id));
        if (mem) openEditMemberModal(mem);
      });
    });
    mTbody.querySelectorAll(".rotate-token-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        if (!confirm(`确定重置「${b.dataset.name}」的 Token？旧接入码将立即失效。`)) return;
        const res = await api(`/api/admin/members/${b.dataset.id}/rotate-token`, { method: "POST" });
        await copyText(res.invite_code, "Token 已重置并复制新接入码");
        loadAll();
      });
    });
    mTbody.querySelectorAll(".del-member-btn").forEach((b) => {
      b.addEventListener("click", async () => {
        if (!confirm(`确定移除成员「${b.dataset.name}」？`)) return;
        await api(`/api/admin/members/${b.dataset.id}`, { method: "DELETE" });
        showToast("已移除成员");
        loadAll();
      });
    });
  }

  function carFormHtml(car = {}) {
    return `
      <div class="form-grid">
        <div>
          <label>车队名称</label>
          <input id="f-car-name" value="${esc(car.name || "")}" placeholder="如：Ultra 20x 1号共享车" />
        </div>
        <div>
          <label>订阅档位</label>
          <select id="f-car-tier">
            <option value="5x" ${car.tier === "5x" ? "selected" : ""}>Ultra 5x (20TB)</option>
            <option value="20x" ${car.tier === "20x" ? "selected" : ""}>Ultra 20x (30TB)</option>
          </select>
        </div>
        <div>
          <label>车队类型</label>
          <select id="f-car-type">
            <option value="shared" ${(car.car_type || "shared") === "shared" ? "selected" : ""}>共享车（须常驻上报）</option>
            <option value="duo" ${car.car_type === "duo" ? "selected" : ""}>二人车</option>
            <option value="friends" ${car.car_type === "friends" ? "selected" : ""}>朋友车</option>
            <option value="web" ${car.car_type === "web" ? "selected" : ""}>Web 车（免心跳告警）</option>
          </select>
        </div>
        <div>
          <label>席位人数</label>
          <input id="f-car-seats" type="number" min="1" max="12" value="${car.max_seats ?? 6}" />
        </div>
        <div>
          <label>心跳间隔（秒）</label>
          <input id="f-car-hb" type="number" min="30" max="3600" value="${car.heartbeat_interval_sec ?? 300}" />
        </div>
        <div>
          <label>对账容差（如 0.05 = 5%）</label>
          <input id="f-car-tol" type="number" step="0.01" min="0.01" max="0.5" value="${car.alert_tolerance ?? 0.05}" />
        </div>
        <div>
          <label>份额计算方式</label>
          <select id="f-car-share">
            <option value="equal" ${(car.share_mode || "equal") === "equal" ? "selected" : ""}>全员均分</option>
            <option value="weighted" ${car.share_mode === "weighted" ? "selected" : ""}>按成员权重分配</option>
          </select>
        </div>
        ${
          car.id
            ? `<div>
                <label>车队状态</label>
                <select id="f-car-status">
                  <option value="active" ${car.status === "active" ? "selected" : ""}>运行中</option>
                  <option value="archived" ${car.status === "archived" ? "selected" : ""}>已归档</option>
                </select>
              </div>`
            : ""
        }
      </div>
      <div style="margin-top:10px;">
        <label>车规备注</label>
        <input id="f-car-notes" value="${esc(car.notes || "")}" placeholder="如：仅限本地客户端，禁止网页版，月结 80" />
      </div>
    `;
  }

  function readCarForm(includeStatus = false) {
    const payload = {
      name: $("f-car-name").value.trim(),
      tier: $("f-car-tier").value,
      car_type: $("f-car-type").value,
      max_seats: Number($("f-car-seats").value) || 6,
      heartbeat_interval_sec: Number($("f-car-hb").value) || 300,
      alert_tolerance: Number($("f-car-tol").value) || 0.05,
      share_mode: $("f-car-share").value,
      notes: $("f-car-notes").value.trim(),
    };
    if (includeStatus && $("f-car-status")) payload.status = $("f-car-status").value;
    return payload;
  }

  function openCreateCarModal() {
    openModal("新建 Ultra 车队", carFormHtml(), async () => {
      const data = readCarForm(false);
      if (!data.name) return showToast("请填写车队名称");
      const created = await api("/api/admin/cars", { method: "POST", body: JSON.stringify(data) });
      state.selectedCarId = created.id;
      closeModal();
      showToast(`已创建车队「${created.name}」`);
      loadAll();
    });
  }

  function openEditCarModal(car) {
    openModal(`编辑车队：${car.name}`, carFormHtml(car), async () => {
      const data = readCarForm(true);
      if (!data.name) return showToast("请填写车队名称");
      await api(`/api/admin/cars/${car.id}`, { method: "PATCH", body: JSON.stringify(data) });
      closeModal();
      showToast("车队设置已保存");
      loadAll();
    });
  }

  function openCreateMemberModal() {
    if (!state.selectedCarId) return showToast("请先创建一个车队");
    const carOpts = state.allCars
      .filter((c) => c.status === "active")
      .map((c) => `<option value="${c.id}" ${c.id === state.selectedCarId ? "selected" : ""}>${esc(c.name)}</option>`)
      .join("");
    openModal(
      "添加成员（自动生成接入码）",
      `
        <div class="form-grid">
          <div>
            <label>所属车队</label>
            <select id="f-mem-car">${carOpts}</select>
          </div>
          <div>
            <label>成员昵称</label>
            <input id="f-mem-name" placeholder="如：小明 / 车主本机" />
          </div>
          <div>
            <label>角色</label>
            <select id="f-mem-role">
              <option value="member">普通成员</option>
              <option value="owner">车主（建议 1 分钟心跳）</option>
            </select>
          </div>
          <div>
            <label>份额权重（均分模式可忽略）</label>
            <input id="f-mem-weight" type="number" step="0.1" min="0.1" value="1.0" />
          </div>
        </div>
      `,
      async () => {
        const name = $("f-mem-name").value.trim();
        if (!name) return showToast("请填写成员昵称");
        const created = await api("/api/admin/members", {
          method: "POST",
          body: JSON.stringify({
            car_id: Number($("f-mem-car").value),
            name,
            role: $("f-mem-role").value,
            share_weight: Number($("f-mem-weight").value) || 1.0,
          }),
        });
        closeModal();
        await copyText(created.invite_code, `已添加「${created.name}」并复制接入码！`);
        loadAll();
      }
    );
  }

  function openEditMemberModal(mem) {
    const carOpts = state.allCars
      .filter((c) => c.status === "active")
      .map((c) => `<option value="${c.id}" ${c.id === mem.car_id ? "selected" : ""}>${esc(c.name)}</option>`)
      .join("");
    openModal(
      `编辑成员：${mem.name}`,
      `
        <div class="form-grid">
          <div>
            <label>所属车队（支持换车）</label>
            <select id="f-mem-car">${carOpts}</select>
          </div>
          <div>
            <label>成员昵称</label>
            <input id="f-mem-name" value="${esc(mem.name)}" />
          </div>
          <div>
            <label>角色</label>
            <select id="f-mem-role">
              <option value="member" ${mem.role === "member" ? "selected" : ""}>普通成员</option>
              <option value="owner" ${mem.role === "owner" ? "selected" : ""}>车主</option>
            </select>
          </div>
          <div>
            <label>份额权重</label>
            <input id="f-mem-weight" type="number" step="0.1" min="0.1" value="${mem.share_weight}" />
          </div>
          <div>
            <label>状态</label>
            <select id="f-mem-active">
              <option value="true" ${mem.active ? "selected" : ""}>启用</option>
              <option value="false" ${!mem.active ? "selected" : ""}>停用（拒收上报）</option>
            </select>
          </div>
        </div>
      `,
      async () => {
        await api(`/api/admin/members/${mem.id}`, {
          method: "PATCH",
          body: JSON.stringify({
            car_id: Number($("f-mem-car").value),
            name: $("f-mem-name").value.trim(),
            role: $("f-mem-role").value,
            share_weight: Number($("f-mem-weight").value) || 1.0,
            active: $("f-mem-active").value === "true",
          }),
        });
        closeModal();
        showToast("成员设置已更新");
        loadAll();
      }
    );
  }

  function switchTab(tab) {
    state.tab = tab;
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    renderAll();
  }

  // Event bindings
  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("login-error").textContent = "";
    try {
      await api("/api/admin/login", {
        method: "POST",
        body: JSON.stringify({ admin_key: $("admin-key-input").value }),
      });
      $("admin-key-input").value = "";
      showApp();
      loadAll();
    } catch (err) {
      $("login-error").textContent = err.message;
    }
  });

  $("logout-btn").addEventListener("click", async () => {
    await fetch("/api/admin/logout", { method: "POST", credentials: "same-origin" });
    showLogin();
  });

  $("refresh-btn").addEventListener("click", loadAll);
  $("days-select").addEventListener("change", (e) => {
    state.days = Number(e.target.value);
    loadAll();
  });

  document.querySelectorAll(".tab-btn").forEach((b) =>
    b.addEventListener("click", () => switchTab(b.dataset.tab))
  );

  $("empty-create-car-btn").addEventListener("click", openCreateCarModal);
  $("new-car-btn").addEventListener("click", openCreateCarModal);
  $("quick-add-member-btn").addEventListener("click", openCreateMemberModal);
  $("settings-add-member-btn").addEventListener("click", openCreateMemberModal);
  $("add-transfer-btn").addEventListener("click", openCreateTransferModal);

  $("run-reconcile-btn").addEventListener("click", async () => {
    if (!state.selectedCarId) return;
    await api(`/api/admin/cars/${state.selectedCarId}/reconcile?hours=24&persist=true`);
    showToast("已完成 24h 对账");
    loadAll();
  });

  $("modal-cancel").addEventListener("click", closeModal);
  $("modal-confirm").addEventListener("click", async () => {
    if (!state.modalOnConfirm) return;
    try {
      await state.modalOnConfirm();
    } catch (err) {
      showToast(err.message);
    }
  });

  // Boot check
  (async () => {
    try {
      await api("/api/admin/auth/check");
      showApp();
      await loadAll();
    } catch (_) {
      showLogin();
    }
  })();
})();
