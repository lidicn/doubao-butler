/* 豆包管家 WebUI — 主框架（Alpine store 基础状态 + 通用方法）
 * 页面逻辑拆分到 js/pages/*.js，各模块在 alpine:init 时往 store 注入方法。
 */
document.addEventListener("alpine:init", () => {
  Alpine.store("app", {
    // ===== 基础状态 =====
    view: "overview",
    authed: false,
    authRequired: false,
    user: "", pass: "", loginErr: "",
    status: null, config: null, recent: [], semantic: [], members: [], fp: null,
    tts: null, streamLog: [], loading: false, toast: "", toastTimer: null,
    showToast(msg) { this.toast = msg; clearTimeout(this.toastTimer); this.toastTimer = setTimeout(() => (this.toast = ""), 2600); },

    // ===== 导航 =====
    nav: [
      { k: "overview", l: "概览", i: "🏠" },
      { k: "butler_chat", l: "管家", i: "🤖" },
      { k: "push", l: "推送", i: "📣" },
      { k: "dialog", l: "对话", i: "💬" },
      { k: "persona", l: "人格", i: "🎭" },
      { k: "roles", l: "角色", i: "👥" },
      { k: "skills", l: "技能", i: "🧩" },
      { k: "koin", l: "Koin智动", i: "🤖" },
      { k: "commands", l: "指令", i: "📋" },
      { k: "triggers", l: "触发器", i: "⚡" },
      { k: "debug", l: "调试台", i: "🐞" },
      { k: "profile", l: "画像", i: "🪪" },
      { k: "memory", l: "记忆", i: "🧠" },
      { k: "evolution", l: "自进化", i: "🔄" },
      { k: "devices", l: "设备", i: "🔌" },
      { k: "channels", l: "通道", i: "📡" },
      { k: "perception", l: "感知", i: "👁️" },
      { k: "settings", l: "设置", i: "⚙️" },
    ],
    mobileNav: [
      { k: "overview", l: "概览", i: "🏠" },
      { k: "dialog", l: "对话", i: "💬" },
      { k: "skills", l: "技能", i: "🧩" },
      { k: "koin", l: "Koin智动", i: "🤖" },
      { k: "commands", l: "指令", i: "📋" },
      { k: "settings", l: "设置", i: "⚙️" },
    ],

    APP_VERSION: "v1.4.0",

    // ===== 通用方法 =====
    async init() {
      API._onUnauth = () => { this.authed = false; };
      try {
        const st = await API.loginStatus();
        this.authRequired = !!(st && st.data && st.data.auth_required);
        this.authed = !!(st && st.data && st.data.authed);
      } catch (e) { this.authRequired = false; }
      if (this.authed) this.enter();
    },
    async login() {
      try {
        const r = await API.login(this.user, this.pass);
        if (r && r.ok) { this.authed = true; this.loginErr = ""; this.enter(); }
        else { this.loginErr = (r && r.error) || "登录失败"; }
      } catch (e) {
        this.loginErr = "登录失败：用户名或密码错误";
      }
    },
    async logout() {
      try { await fetch("/api/logout", { method: "POST" }); } catch(e) {}
      localStorage.removeItem("butler_token");
      if (this.es) { try { this.es.close(); } catch(e) {} }
      this.authed = false;
      this.view = "overview";
      this.showToast("已退出登录");
    },
    enter() {
      this.loadAll();
      this.connectStream();
      // R2-54: periodic status refresh every 30s
      if (this._refreshTimer) clearInterval(this._refreshTimer);
      this._refreshTimer = setInterval(() => {
        if (this.authed) API.status().then(s => { this.status = s && s.data ? s.data : this.status; }).catch(()=>{});
      }, 30000);
    },
    async loadAll() {
      this.loading = true;
      try {
        const [s, c, rec, mem, fp, t, d] = await Promise.all([
          API.status(), API.config(), API.dialogRecent(30), API.memoryMembers(), API.memoryFp(), API.ttsEngines(), API.devices(),
        ]);
        this.status = s && s.data ? s.data : null;
        this.config = c && c.data ? c.data : null;
        this.recent = rec && rec.data ? rec.data.turns : [];
        this.members = mem && mem.data ? mem.data.members : [];
        this.fp = fp && fp.data ? fp.data : null;
        this.tts = t && t.data ? t.data : null;
        this.devices = d && d.data ? d.data.devices : [];
      } catch (e) {} finally { this.loading = false; }
    },
    connectStream() {
      try {
        this.es = API.stream();
        this.es.addEventListener("dialog", (ev) => {
          try {
            const p = JSON.parse(ev.data);
            this.streamLog.unshift(p);
            this.streamLog = this.streamLog.slice(0, 40);
            if (p.type === "speak") {
              this.recent.unshift({ id: p.id || Date.now(), ts: p.ts, member: p.member, role: "butler", text: p.text });
              this.recent = this.recent.slice(0, 30);
              if (this.status) {
                this.status.state = this.status.state || {};
                this.status.state.last_speak_member = p.member;
              }
            }
          } catch (e) {}
        });
      } catch (e) {}
    },
    switchView(v) {
      this.view = v;
      if (v === "memory") this.loadMemory();
      if (v === "config") this.loadConfig();
      if (v === "dialog") this.loadRecent();
      if (v === "push") this.loadNotifyHistory();
      if (v === "roles") { this.loadRoles(); this.loadDevices(); }
      if (v === "skills") this.loadSkills();
      if (v === "channels") this.loadChannels && this.loadChannels();
      if (v === "perception") this.loadPerception && this.loadPerception();
      if (v === "koin") this.loadKoin && this.loadKoin();
      if (v === "evolution") this.loadEvolution && this.loadEvolution();
      if (v === "devices") this.loadDevices();
      if (v === "triggers") this.loadTriggers();
      if (v === "debug") this.loadDebug && this.loadDebug();
      if (v === "commands") { this.loadCommands(); this.loadPendingCount(); }
      if (v === "profile") this.loadProfiles();
      if (v === "devices") { this.loadHaDevices(); this.loadHaDomains(); }
      if (v === "evolution") this.loadEvolution();
      if (v === "overview") this.loadScenes();
      if (v === "settings") this.loadUpdate && this.loadUpdate();
      if (v === "butler_chat") this.chatHistory = this.chatHistory || [];
    },
    // v1.5 管家对话
    chatHistory: [],
    chatInput: "",
    chatLoading: false,
    async sendChat() {
      const text = this.chatInput.trim();
      if (!text || this.chatLoading) return;
      this.chatHistory.push({ who: "我", text });
      this.chatInput = "";
      this.chatLoading = true;
      try {
        const r = await fetch("/api/agent/chat", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, member: "大佬" })
        });
        const data = await r.json();
        if (data.ok && data.data?.reply) {
          this.chatHistory.push({ who: "管家", text: data.data.reply });
        } else {
          this.chatHistory.push({ who: "系统", text: "错误：" + (data.error || "未知") });
        }
      } catch (e) {
        this.chatHistory.push({ who: "系统", text: "网络错误：" + e.message });
      }
      this.chatLoading = false;
    },
    // v1.4 快捷场景
    scenes: [], sceneRunning: "", sceneResult: null,
    async loadScenes() {
      try {
        const r = await fetch("/api/scenes", { headers: { } });
        const d = await r.json();
        this.scenes = (d && d.data && d.data.scenes) ? d.data.scenes : [];
      } catch(e) { this.scenes = []; }
    },
    async runScene(id) {
      if (this.sceneRunning) return;
      this.sceneRunning = id;
      this.sceneResult = null;
      try {
        const r = await fetch(`/api/scenes/${id}/run`, { method: "POST", headers: { } });
        const d = await r.json();
        this.sceneResult = (d && d.data) ? d.data : null;
      } catch(e) { this.showToast("场景执行失败"); }
      this.sceneRunning = "";
    },
    // 共享方法（被多个页面调用）
    async loadRecent() { const r = await API.dialogRecent(60); this.recent = r && r.data ? r.data.turns : []; },
    async loadConfig() { const r = await API.config(); this.config = r && r.data ? r.data : this.config; },

    fmtTime(ts) {
      if (!ts) return "";
      const d = new Date(ts * 1000);
      return d.toLocaleString("zh-CN", { hour12: false });
    },
    fmtTs(ts) { try { return new Date(ts * 1000).toLocaleString("zh-CN"); } catch (e) { return ts; } },

    // 批199 BEGIN —— WebUI 自更新面板：态与动作。版本号／判定／落后笔数全取自后端响应，
    // ⛔ 拿本文件顶部那枚手抄的版本字面量当确认值（它会与后端 __version__ 分叉，批199 门盯这一条）。
    upd: null,
    updStatus: null,
    updError: "",
    updTimer: null,
    async loadUpdate() {
      const r = await API.updateCheck();
      this.upd = (r && r.ok) ? r.data : null;
      this.updError = (r && !r.ok) ? (r.error || "检查接口不可用") : "";
      this.startUpdatePoll();
    },
    startUpdatePoll() {
      if (this.updTimer) { clearInterval(this.updTimer); this.updTimer = null; }
      if (!this.canApplyUpdate()) return;
      this.updTimer = setInterval(() => this.pollUpdate(), 5000);
    },
    // 2026-12-07：后端 `update_gate.decide_action` 的取值是 refuse / apply_only / apply_and_restart
    // （**没有 `apply` 这个值**）。旧码只认 `action === "apply"` ⇒ 按钮在 main 日常更新上永远是死的：
    // 点了静默 return、连 POST 都不发（用户现场：面板显示「落后 1 笔／可快进」，点「请求更新」无反应）。
    canApplyUpdate() {
      const d = this.upd && this.upd.decision;
      return !!d && d.action !== "refuse";
    },
    async applyUpdate() {
      if (!this.canApplyUpdate()) {
        this.showToast((this.upd && this.upd.decision && this.upd.decision.reason) || "现在不能更新");
        return;
      }
      const action = this.upd.decision.action;
      const r = await API.updateApply(this.upd.branch);
      if (r && r.ok) {
        this.showToast(action === "apply_and_restart"
          ? "已请求（版本 tag：落码并自动重启）"
          : "已请求（只落码；需重启容器才生效）");
        this.pollUpdate();
        this.startUpdatePoll();
      } else {
        this.showToast((r && r.error) || "请求被拒");
      }
    },
    async pollUpdate() {
      const r = await API.updateStatus();
      if (!r || !r.ok || !r.data) return;
      this.updStatus = r.data;
      if (["applied", "failed", "idle"].indexOf(this.updStatus.state) >= 0 && this.updTimer) {
        clearInterval(this.updTimer);
        this.updTimer = null;
      }
    },
    updateStateLabel(st) {
      if (!st) return "";
      // 「只落码没重启」这一档必须说成未生效——日常 main 更新就停在这里（owner 裁定：只有版本 tag 才自动重启）
      if (st.state === "applied_pending_restart") return "已落码未生效，等下次重启窗口";
      const map = {
        idle: "空闲",
        queued: "已排队，等宿主 cron 执行",
        applied: "已应用（tag 更新，容器已重启）",
        failed: "执行失败",
        unreadable: "结果件读不出来",
      };
      return map[st.state] || st.state;
    },
    // 批199 END
  });
});
