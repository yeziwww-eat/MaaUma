
'use strict';
const { createApp } = Vue;

/* 状态形状：内联 SVG，颜色全用 currentColor */
const SHAPES = {
  running: '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="28 10" stroke-linecap="round"/>',
  review:  '<path d="M8 1.5 14.5 8 8 14.5 1.5 8Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
  blocked: '<rect x="2.2" y="2.2" width="11.6" height="11.6" fill="none" stroke="currentColor" stroke-width="2"/><path d="M3.4 12.6 12.6 3.4" stroke="currentColor" stroke-width="2"/>',
  failed:  '<path d="M8 2 14.6 13.6H1.4Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="M8 6.3v3.5" stroke="currentColor" stroke-width="2"/><circle cx="8" cy="11.9" r=".95" fill="currentColor"/>',
  done:    '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="2"/><path d="M5 8.3 7.2 10.5 11 6.6" fill="none" stroke="currentColor" stroke-width="2"/>',
  armed:   '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="1.6"/><circle cx="8" cy="8" r="2" fill="currentColor"/>',
  off:     '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-dasharray="2.6 2.6"/>',
  /* 左轨导航图标 */
  grid:    '<rect x="2" y="2" width="5" height="5" fill="none" stroke="currentColor" stroke-width="1.7"/><rect x="9" y="2" width="5" height="5" fill="none" stroke="currentColor" stroke-width="1.7"/><rect x="2" y="9" width="5" height="5" fill="none" stroke="currentColor" stroke-width="1.7"/><rect x="9" y="9" width="5" height="5" fill="none" stroke="currentColor" stroke-width="1.7"/>',
  drop:    '<path d="M8 1.8 12.6 8.4A5 5 0 1 1 3.4 8.4Z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><path d="M8 5.6v4.6" stroke="currentColor" stroke-width="1.7"/>',
  leaf:    '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-width="1.7"/><path d="M4.6 4.6 11.4 11.4" stroke="currentColor" stroke-width="1.7"/>',
  eye:     '<path d="M1.6 8C3.4 4.6 5.6 3 8 3s4.6 1.6 6.4 5c-1.8 3.4-4 5-6.4 5S3.4 11.4 1.6 8Z" fill="none" stroke="currentColor" stroke-width="1.7"/><circle cx="8" cy="8" r="2" fill="none" stroke="currentColor" stroke-width="1.7"/>',
  sliders: '<path d="M2 5h12M2 11h12" stroke="currentColor" stroke-width="1.7"/><circle cx="6" cy="5" r="2" fill="none" stroke="currentColor" stroke-width="1.7"/><circle cx="10.5" cy="11" r="2" fill="none" stroke="currentColor" stroke-width="1.7"/>',
  lines:   '<path d="M2 4h12M2 8h12M2 12h7" stroke="currentColor" stroke-width="1.7"/>'
};

/* 本地持久化 */
const LOC_KEY = 'uma.loc.v1';
const POLL_MS = 2000;
const LOG_MAX = 400;

/* 设置页字段路径（保存时差分，只提交改过的键）*/
const SETTING_PATHS = [
  'refresh_hour', 'idle_power', 'pre_goto_main', 'tp_recover_minutes', 'rp_recover_minutes',
  'refill_mode', 'refill_points', 'refill_allow_gem',
  'notify.enabled', 'notify.on_failure', 'notify.on_success', 'notify.on_daily',
  'notify.daily_time', 'notify.webhook_url'
];

function readAt(obj, path) {
  return path.split('.').reduce((o, k) => (o == null ? undefined : o[k]), obj);
}
function writeAt(obj, path, value) {
  const keys = path.split('.');
  const last = keys.pop();
  let cur = obj;
  for (const k of keys) {
    if (cur[k] === undefined) cur[k] = {};
    if (typeof cur[k] !== 'object' || cur[k] === null || Array.isArray(cur[k])) {
      throw new Error(`设置路径 ${path} 的中间层 ${k} 不是对象`);
    }
    cur = cur[k];
  }
  cur[last] = value;
}

class ContractError extends Error {
  constructor(field, actual, expected) {
    super(`字段 ${field} 实际是 ${actual}，期望 ${expected}`);
    this.name = 'ContractError';
  }
}
function typeName(v) {
  if (v === null) return 'null';
  if (Array.isArray(v)) return 'array';
  return typeof v;
}
function need(cond, field, actual, expected) {
  if (!cond) throw new ContractError(field, actual, expected);
}

function checkState(d) {
  need(d !== null && typeof d === 'object' && !Array.isArray(d), '响应根', typeName(d), '对象');
  need(typeof d.status === 'string', 'status', typeName(d.status), '字符串');
  need(d.sched !== null && typeof d.sched === 'object' && !Array.isArray(d.sched),
       'sched', typeName(d.sched), '对象');
  const s = d.sched;
  for (const k of ['pending', 'waiting', 'tasks', 'features']) {
    need(Array.isArray(s[k]), 'sched.' + k, typeName(s[k]), '数组');
  }
  need(typeof s.running === 'boolean', 'sched.running', JSON.stringify(s.running), '布尔');
  need(s.settings !== null && typeof s.settings === 'object' && !Array.isArray(s.settings),
       'sched.settings', typeName(s.settings), '对象');
  need(d.current === null || d.current === undefined || typeof d.current === 'string'
       || typeof d.current === 'object',
       'current', typeName(d.current), 'null、入口名或对象');
  need(s.current === null || s.current === undefined
       || (typeof s.current === 'object' && typeof s.current.id === 'string'),
       'sched.current', typeName(s.current), 'null 或带 id 的对象');
  need(d.metrics !== null && typeof d.metrics === 'object' && !Array.isArray(d.metrics),
       'metrics', typeName(d.metrics), '对象');
  s.tasks.forEach((t, i) => {
    need(typeof t.id === 'string' && t.id !== '', `sched.tasks[${i}].id`, JSON.stringify(t.id), '非空字符串');
    need(typeof t.label === 'string', `sched.tasks[${i}].label`, typeName(t.label), '字符串');
    need(typeof t.enabled === 'boolean', `sched.tasks[${i}].enabled`, typeName(t.enabled), '布尔');
    need(typeof t.runnable === 'boolean', `sched.tasks[${i}].runnable`, typeName(t.runnable), '布尔');
    need(t.next_run === null || typeof t.next_run === 'string',
         `sched.tasks[${i}].next_run`, typeName(t.next_run), '字符串或 null');
    need(t.blocked_reason === null || t.blocked_reason === undefined || typeof t.blocked_reason === 'string',
         `sched.tasks[${i}].blocked_reason`, typeName(t.blocked_reason), '字符串、null 或省略');
  });
  return d;
}
function checkSettings(d) {
  need(d !== null && typeof d === 'object' && !Array.isArray(d), '响应根', typeName(d), '对象');
  need(d.ok === true, 'ok', JSON.stringify(d.ok), 'true');
  need(d.settings !== null && typeof d.settings === 'object' && !Array.isArray(d.settings),
       'settings', typeName(d.settings), '对象');
  need(d.settings.notify !== null && typeof d.settings.notify === 'object',
       'settings.notify', typeName(d.settings.notify), '对象');
  return d.settings;
}

const API_TIMEOUT_MS = 8000;
const apiInFlight = new Set();

async function api(path, body) {
  const key = path + ' ' + (body === undefined ? 'GET' : JSON.stringify(body));
  if (apiInFlight.has(key)) throw new Error(`同一个请求还在路上，已忽略重复提交：${key}`);
  apiInFlight.add(key);
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), API_TIMEOUT_MS);
  try {
    const opt = body === undefined
      ? { method: 'GET', headers: { Accept: 'application/json' }, signal: ctl.signal }
      : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: ctl.signal };
    let res;
    try {
      res = await fetch(path, opt);
    } catch (e) {
      if (e.name === 'AbortError') throw new Error(`${path} 超时：${API_TIMEOUT_MS} ms 无响应，已中断`);
      throw e;
    }
    const text = await res.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch (e) {
      throw new ContractError(res.status + ' 的正文', JSON.stringify(text.slice(0, 120)), 'JSON 对象');
    }
    if (!res.ok) {
      const why = data && (data.error || data.detail) ? String(data.error || data.detail) : `HTTP ${res.status}`;
      throw new Error(why);
    }
    return data;
  } finally {
    clearTimeout(timer);
    apiInFlight.delete(key);
  }
}

const fmtDur = (sec) => {
  const s = Math.max(0, Math.round(sec));
  if (s >= 86400) return Math.floor(s / 86400) + ' 天';
  if (s >= 3600) return Math.floor(s / 3600) + ' 时 ' + Math.floor((s % 3600) / 60) + ' 分';
  if (s >= 60) return Math.floor(s / 60) + ' 分 ' + (s % 60) + ' 秒';
  return s + ' 秒';
};

createApp({
  data() {
    return {
      navs: [
        { id: 'overview',  label: '总览',     shape: 'grid',    count: null },
        { id: 'cost',      label: '消耗资源', shape: 'drop',    count: null },
        { id: 'free',      label: '不消耗',   shape: 'leaf',    count: null },
        { id: 'readonly',  label: '只看不跑', shape: 'eye',     count: null },
        { id: 'settings',  label: '设置',     shape: 'sliders', count: null },
        { id: 'log',       label: '日志',     shape: 'lines',   count: null }
      ],
      nav: 'overview',
      state: null,
      selected: null,
      failStreak: 0,
      lastOk: '',
      banners: [],
      busy: new Set(),
      dismissed: new Set(),
      tickAt: Date.now(),
      metrics: {},
      settingsError: '',
      settingsLoaded: false,
      draft: null,
      baseline: null,
      saving: false,
      saveError: '',
      savedAt: '',
      logs: [],
      logConn: 'down',
      logFollow: true,
      es: null,
      timer: null,
      clock: null,
      scrollMemo: {},
      pendingScroll: null,
      polling: false
    };
  },

  computed: {
    sched() {
      if (!this.state) {
        return { running: false, current: null, pending: [], waiting: [], tasks: [], features: [], idle: true, maintenance_until: null };
      }
      return this.state.sched;
    },
    allRows() { return this.sched.tasks; },
    costIds() { return new Set(['train', 'arena', 'monthly_shop']); },
    cards() {
      if (this.nav === 'cost')     return this.allRows.filter((r) => this.costIds.has(r.id));
      if (this.nav === 'free')     return this.allRows.filter((r) => !this.costIds.has(r.id) && !r.blocked_reason);
      if (this.nav === 'readonly') return this.allRows.filter((r) => Boolean(r.blocked_reason));
      return this.allRows;
    },
    selectedRow() { return this.allRows.find((r) => r.id === this.selected) || null; },
    navLabel() { const n = this.navs.find((x) => x.id === this.nav); return n ? n.label : ''; },
    navDesc() {
      if (this.nav === 'cost')     return '前端白名单里点明的资源开销任务（育成吃 TP、竞技场吃 RP、商店用币）。';
      if (this.nav === 'free')     return '没有声明资源开销的任务：能跑也不花资源。';
      if (this.nav === 'readonly') return '后端给了阻塞原因、现在跑不了的任务：留着看，跑会被拒。';
      return '';
    },
    modes() { return this.sched.train_modes || []; },
    schedGate() {
      if (!this.state) return { kind: 'off', text: '—' };
      return this.sched.running ? { kind: 'running', text: '总闸开' } : { kind: 'off', text: '总闸关' };
    },
    live() {
      if (!this.state) return { tone: 'bad', kind: 'failed', text: '未连接' };
      if (this.failStreak > 0) return { tone: 'bad', kind: 'failed', text: `轮询失败 ${this.failStreak} 次` };
      return { tone: 'ok', kind: 'armed', text: `正常 · ${this.lastOk}` };
    },
    reviews() {
      const out = [];
      const seen = new Set();
      const add = (key, label, reason, taskId) => {
        if (seen.has(key)) return;
        seen.add(key);
        out.push({ key, label, reason, taskId });
      };
      for (const r of this.allRows) {
        const lr = r.last_result;
        const reviewDone = lr && lr.status === 'needs_review';
        if (reviewDone) {
          add('task:' + r.id, r.label, lr.reason || '落点待确认', r.id);
          continue;
        }
        if (this.inflightOf(r) && !reviewDone) {
          add('inflight:' + r.id, r.label, '在途中（结算未完成）', r.id);
        }
      }
      return out;
    }
  },

  watch: {
    reviews(list) {
      for (const r of list) {
        if (this.dismissed.has(r.key)) continue;
        if (this.banners.some((b) => b.key === r.key)) continue;
        this.banners.push({ key: r.key, kind: 'review', title: `${r.label}：需人工核`, detail: r.reason });
      }
    },
    nav() { this.persist(); }
  },

  methods: {
    num(v) { return typeof v === 'number' ? v : null; },
    tri(v) { return v === true ? '是' : v === false ? '否' : '—'; },
    pretty(o) { return JSON.stringify(o, null, 2); },
    setting(k, sub) {
      if (!this.state) return '';
      const bag = this.state.sched.settings;
      if (!bag) return '';
      const v = sub ? (bag[k] || {})[sub] : bag[k];
      return v === undefined || v === null ? '' : v;
    },
    lastOf(row) {
      const lr = row.last_result;
      if (!lr) return '';
      const st = lr.status || (lr.ok === true ? 'completed' : '失败');
      const lrMap = {
        needs_review: '需人工核', completed: '完成', no_pending: '无待结算',
        prepared_awaiting_explicit_submit: '备好待提交', placeholder_failed: '占位失败',
        engine_rejected: '引擎拒绝', selected: '已选', not_found: '没找到'
      };
      return (lrMap[st] || st) + ' · ' + (lr.at || '无时间');
    },
    statusOf(row) {
      if (this.runningNow(row)) return 'running';
      if (this.inflightOf(row)) return 'running';
      const lr = row.last_result;
      if (lr && lr.status === 'needs_review') return 'review';
      if (row.blocked_reason) return 'blocked';
      if (row.enabled) return 'armed';
      return 'off';
    },
    statusText(row) {
      return {
        running: '运行中', review: '需人工核', blocked: '阻塞',
        failed: '失败', done: '完成', armed: '待命', off: '关闭'
      }[this.statusOf(row)];
    },
    whyNot(row) {
      if (row.blocked_reason) return row.blocked_reason;
      if (!row.enabled) return '开关关着：打开后才会进队列';
      if (!row.next_run) return '开关开着，但还没有排期';
      return null;
    },
    runningNow(row) {
      const sc = this.sched.current;
      if (sc && sc.id === row.id) return true;
      const cur = this.state ? this.state.current : null;
      if (typeof cur !== 'string' || cur === '') return false;
      return (row.entries || []).includes(cur);
    },
    inflightOf(row) {
      const lr = row.last_result;
      return Boolean(row.settle_due) || row.phase === 'settle'
          || this.runningNow(row) || Boolean(lr && lr.status === 'needs_review');
    },
    whenText(row) {
      const at = Date.parse(String(row.next_run).replace(' ', 'T'));
      if (Number.isNaN(at)) return String(row.next_run);
      const diff = (at - this.tickAt) / 1000;
      return diff >= 0 ? '还有 ' + fmtDur(diff) : '已到点 ' + fmtDur(-diff);
    },

    go(id) { this.nav = id; if (id === 'settings') this.loadSettings(false); },
    viewOf(row) {
      if (this.costIds.has(row.id)) return 'cost';
      return row.blocked_reason ? 'readonly' : 'free';
    },
    select(id) {
      if (typeof id !== 'string' || id === '') return;
      const row = this.allRows.find((r) => r.id === id);
      if (!row) return;
      if (this.nav !== 'overview' && !this.cards.some((r) => r.id === id)) this.nav = this.viewOf(row);
      this.selected = id;
      this.scrollMemo.selected = id;
      this.persist();
    },

    dismiss(key) {
      this.banners = this.banners.filter((b) => b.key !== key);
      this.dismissed.add(key);
    },
    dismissAll() {
      for (const b of this.banners) this.dismissed.add(b.key);
      this.banners = [];
    },
    banner(key, kind, title, detail) {
      if (this.banners.some((b) => b.key === key)) {
        const b = this.banners.find((x) => x.key === key);
        b.detail = detail; b.title = title;
        return;
      }
      this.dismissed.delete(key);
      this.banners.push({ key, kind, title, detail });
    },

    refresh(manual) {
      if (manual) this.failStreak = 0;
      return this.doPoll();
    },
    async doPoll() {
      if (this.polling) return;
      this.polling = true;
      try {
        const data = checkState(await api('/api/state'));
        this.state = data;
        this.metrics = data.metrics || {};
        this.failStreak = 0;
        this.lastOk = new Date().toLocaleTimeString('zh-CN', { hour12: false });
        this.banners = this.banners.filter((b) => b.key !== 'poll');
        this.counts();
        if (this.pendingScroll) this.$nextTick(this.applyPendingScroll);
      } catch (e) {
        this.failStreak += 1;
        this.banner('poll', 'error', `/api/state 轮询失败（连续 ${this.failStreak} 次）`, String(e.message || e));
      } finally {
        this.polling = false;
      }
    },
    counts() {
      const rows = this.state ? this.allRows : null;
      for (const n of this.navs) {
        if (n.id === 'overview') n.count = rows ? rows.length : null;
        else if (n.id === 'cost') n.count = rows ? rows.filter((r) => this.costIds.has(r.id)).length : null;
        else if (n.id === 'free') n.count = rows ? rows.filter((r) => !this.costIds.has(r.id) && !r.blocked_reason).length : null;
        else if (n.id === 'readonly') n.count = rows ? rows.filter((r) => Boolean(r.blocked_reason)).length : null;
        else n.count = null;
      }
    },

    async onToggle(row, v) {
      this.busy.add(row.id);
      try {
        const d = await api('/api/sched/toggle', { task_id: row.id, enabled: v });
        if (d.ok !== true) {
          this.banner('op:' + row.id, 'error', `「${row.label}」开关没生效`,
            `POST /api/sched/toggle 回了 ok=${JSON.stringify(d.ok)}；原因见日志。`);
        } else {
          this.banners = this.banners.filter((b) => b.key !== 'op:' + row.id);
        }
        await this.doPoll();
      } catch (e) {
        this.banner('op:' + row.id, 'error', `「${row.label}」开关请求失败`, String(e.message || e));
      } finally {
        this.busy.delete(row.id);
      }
    },
    async onRun(row) {
      this.busy.add(row.id);
      try {
        const d = await api('/api/sched/run_now', { task_id: row.id });
        if (d.ok !== true) {
          this.banner('op:' + row.id, 'review', `「${row.label}」未被接受立即运行`,
            `POST /api/sched/run_now 回了 ok=${JSON.stringify(d.ok)}；拒绝原因后端只写日志，去日志页看。`);
        } else {
          this.banners = this.banners.filter((b) => b.key !== 'op:' + row.id);
        }
        await this.doPoll();
      } catch (e) {
        this.banner('op:' + row.id, 'error', `「${row.label}」运行请求失败`, String(e.message || e));
      } finally {
        this.busy.delete(row.id);
      }
    },
    async onCancel(row) {
      this.busy.add(row.id);
      try {
        const d = await api('/api/sched/cancel', { task_id: row.id });
        if (d.ok !== true) {
          this.banner('op:' + row.id, 'error', `「${row.label}」取消失败`,
            `POST /api/sched/cancel 回了 ok=${JSON.stringify(d.ok)}`);
        }
        await this.doPoll();
      } catch (e) {
        this.banner('op:' + row.id, 'error', `「${row.label}」取消请求失败`, String(e.message || e));
      } finally {
        this.busy.delete(row.id);
      }
    },
    async schedStart() {
      this.busy.add('__sched');
      try {
        const d = await api('/api/sched/start', {});
        if (d.ok !== true) {
          this.banner('sched', 'error', '调度总闸没被后端打开',
            `POST /api/sched/start 回了 ok=${JSON.stringify(d.ok)}；原因后端只写日志，去日志页看。`);
        } else {
          this.banners = this.banners.filter((b) => b.key !== 'sched');
        }
        await this.doPoll();
      } catch (e) {
        this.banner('sched', 'error', '启动调度失败', String(e.message || e));
      } finally { this.busy.delete('__sched'); }
    },
    async schedStop() {
      this.busy.add('__sched');
      try {
        const d = await api('/api/sched/stop', {});
        if (d.ok !== true) {
          this.banner('sched', 'error', '调度总闸没被后端关上',
            `POST /api/sched/stop 回了 ok=${JSON.stringify(d.ok)}；原因后端只写日志，去日志页看。`);
        } else {
          this.banners = this.banners.filter((b) => b.key !== 'sched');
        }
        await this.doPoll();
      } catch (e) {
        this.banner('sched', 'error', '停止调度失败', String(e.message || e));
      } finally { this.busy.delete('__sched'); }
    },

    async saveParam(key, value, sub) {
      const patch = sub ? { [key]: { [sub]: value } } : { [key]: value };
      try {
        const d = await api('/api/settings', patch);
        if (d.ok !== true) {
          this.banner('param', 'error', '参数没保存',
            `POST /api/settings 回了 ok=${JSON.stringify(d.ok)}；${d.error || ''}`);
        } else {
          this.banners = this.banners.filter((b) => b.key !== 'param');
          this.savedAt = new Date().toLocaleTimeString('zh-CN', { hour12: false });
        }
        await this.doPoll();
      } catch (e) {
        this.banner('param', 'error', `参数 ${sub ? key + '.' + sub : key} 保存失败`, String(e.message || e));
      }
    },

    async loadSettings(force) {
      if (this.settingsLoaded && !force) return;
      this.settingsError = '';
      this.saveError = '';
      try {
        this.draft = clone(checkSettings(await api('/api/settings')));
        this.baseline = clone(this.draft);
        this.settingsLoaded = true;
      } catch (e) {
        this.draft = null;
        this.settingsError = String(e.message || e);
      }
    },
    async saveSettings() {
      if (!this.draft) return;
      if (this.saving) return;
      this.saving = true;
      this.saveError = '';
      try {
        const patch = {};
        let changed = 0;
        for (const path of SETTING_PATHS) {
          const now = readAt(this.draft, path);
          const old = readAt(this.baseline || {}, path);
          if (JSON.stringify(now) !== JSON.stringify(old)) {
            writeAt(patch, path, now);
            changed++;
          }
        }
        if (changed === 0) { this.savedAt = '无改动'; return; }
        const d = await api('/api/settings', patch);
        if (d.ok !== true) {
          this.saveError = `服务端拒绝：ok=${JSON.stringify(d.ok)}`;
          this.banner('save', 'error', '设置保存失败', this.saveError);
        } else {
          this.saveError = '';
          this.savedAt = new Date().toLocaleTimeString('zh-CN', { hour12: false });
          this.banners = this.banners.filter((b) => b.key !== 'save');
          this.baseline = clone(this.draft);
        }
        await this.doPoll();
      } catch (e) {
        this.saveError = String(e.message || e);
        this.banner('save', 'error', '设置保存失败', this.saveError);
      } finally {
        this.saving = false;
      }
    },

    openEvents() {
      if (this.es) this.es.close();
      const es = new EventSource('/api/events');
      this.es = es;
      es.addEventListener('log', (ev) => {
        try {
          const obj = JSON.parse(ev.data);
          this.logs.push({ ts: obj.ts || '', level: obj.level || 'info', text: obj.text || ev.data });
          if (this.logs.length > LOG_MAX) this.logs.splice(0, this.logs.length - LOG_MAX);
          if (this.logFollow) {
            this.$nextTick(() => {
              const el = this.$refs.logsEl;
              if (el) el.scrollTop = el.scrollHeight;
            });
          }
        } catch (_) {
          this.logs.push({ ts: '', level: 'info', text: ev.data });
        }
        this.logConn = 'ok';
      });
      es.addEventListener('state', () => { this.doPoll(); });
      es.onopen  = () => { this.logConn = 'ok'; };
      es.onerror = () => { this.logConn = 'down'; };
    },

    onScroll(e) {
      const el = e.target;
      if (el === this.$refs.midEl)   this.scrollMemo.mid   = el.scrollTop;
      if (el === this.$refs.rightEl) this.scrollMemo.right = el.scrollTop;
      this.persist();
    },
    persist() {
      const loc = {
        nav: this.nav,
        selected: this.scrollMemo.selected || this.selected,
        mid: this.scrollMemo.mid || 0,
        right: this.scrollMemo.right || 0
      };
      try { localStorage.setItem(LOC_KEY, JSON.stringify(loc)); } catch (e) {
        if (!this.storageWarned) {
          this.storageWarned = true;
          this.banner('ls', 'review', '本地记忆不可用', String(e.message || e));
        }
      }
    },
    restore() {
      let raw = null;
      try { raw = localStorage.getItem(LOC_KEY); } catch (e) { raw = null; }
      if (!raw) return;
      let loc;
      try { loc = JSON.parse(raw); } catch (e) {
        this.banner('ls', 'review', '本地记忆读不出来', '已忽略上次位置：' + String(e.message || e));
        return;
      }
      if (loc && typeof loc.nav === 'string' && this.navs.some((n) => n.id === loc.nav)) this.nav = loc.nav;
      this.scrollMemo = loc;
      this.pendingScroll = {
        mid:   typeof loc.mid   === 'number' ? loc.mid   : 0,
        right: typeof loc.right === 'number' ? loc.right : 0
      };
    },
    applyPendingScroll() {
      const want = this.pendingScroll;
      if (!want) return;
      this.pendingScroll = null;
      if (this.$refs.midEl)   this.$refs.midEl.scrollTop   = want.mid;
      if (this.$refs.rightEl) this.$refs.rightEl.scrollTop = want.right;
    }
  },

  mounted() {
    this.saveT = null;
    this.storageWarned = false;
    this.restore();
    if (this.nav === 'settings') this.loadSettings(false);
    this.doPoll();
    this.openEvents();
    this.timer = setInterval(() => this.doPoll(), POLL_MS);
    this.clock = setInterval(() => { this.tickAt = Date.now(); }, 1000);
  },

  beforeUnmount() {
    clearInterval(this.timer);
    clearInterval(this.clock);
    if (this.es) this.es.close();
    this.persist();
  }
}).use(ElementPlus).component('shape', {
  props: { kind: { type: String, required: true }, size: { type: Number, default: 14 } },
  computed: { body() { return SHAPES[this.kind] || SHAPES.off; } },
  template: `<svg class="shape" :data-kind="kind" :width="size" :height="size"
                  viewBox="0 0 16 16" role="img" :aria-label="kind" v-html="body"></svg>`
}).mount('#app');

function clone(o) { return o === undefined ? undefined : JSON.parse(JSON.stringify(o)); }
