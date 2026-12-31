// 學生端活動頁：找活動（#list）、搜尋（#search）、行事曆（#cal）、活動詳細頁（#event/{event_id}）
// 欄位和 registration_state 的顯示方式照 frontend/README.md「活動 API」。
(function () {
  "use strict";

  /* ---------- 資料：全部從這裡拿，換成 API 只要改這一段 ---------- */
  // 部署後 CI 會產生 /config.js（window.FOMOLESS_CONFIG）；本機打開沒有，就讀 sample-events.js 的假資料
  const CONFIG = window.FOMOLESS_CONFIG || {};
  const API_BASE = (CONFIG.apiBase || "").replace(/\/$/, "");
  const SAMPLE = window.FOMO_SAMPLE || { now: null, events: [] };
  const USE_API = Boolean(API_BASE);

  // 模擬日期：網址加 ?now=2026-09-30，就當作今天是那天（期末也能看學期中的畫面）。
  // 只在 dev 生效：prod 的 API 會忽略 now，頁面也要一起忽略，否則行事曆和活動的日期會對不上。
  // 從 LIFF 網址（liff.line.me/{liffId}?now=…）打開時，參數會包在 liff.state 裡
  function simulatedDate() {
    if (CONFIG.stage === "prod") return null;
    const q = new URLSearchParams(location.search);
    const state = q.get("liff.state") || "";
    const v = q.get("now") || new URLSearchParams(state.slice(state.indexOf("?") + 1)).get("now");
    if (!v || !/^\d{4}-\d{2}-\d{2}$/.test(v)) return null;
    // 不存在的日期（2026-13-45、會被進位成 10/1 的 2026-09-31）一律忽略，不然整頁會載入失敗
    const d = new Date(v + "T00:00:00Z");
    return !isNaN(d) && d.toISOString().slice(0, 10) === v ? v : null;
  }
  const SIM_DATE = simulatedDate();

  // 假資料的日期都已經過了，用假資料自己的「現在時間」，報名狀態和行事曆才看得出差別
  const NOW = SIM_DATE ? new Date(SIM_DATE + "T00:00:00+08:00")
    : USE_API || !SAMPLE.now ? new Date() : new Date(SAMPLE.now);

  async function getJSON(path) {
    if (SIM_DATE) path += (path.includes("?") ? "&" : "?") + "now=" + SIM_DATE;
    const res = await fetch(API_BASE + path);
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw Object.assign(new Error(body.error?.message || "載入失敗"), { status: res.status });
    return body;
  }

  // 列表：接下來 30 天（API 列表不含 description）
  async function loadEvents() {
    if (!USE_API) return SAMPLE.events;
    return (await getJSON("/events?period=upcoming")).events;
  }

  // 詳情：含 description；找不到回 null
  async function loadEvent(id) {
    if (!USE_API) return SAMPLE.events.find(e => e.event_id === id) || null;
    try {
      return (await getJSON("/events/" + encodeURIComponent(id))).event;
    } catch (err) {
      if (err.status === 404) return null;
      throw err;
    }
  }

  /* ---------- 標籤：跟 ../subscription/ 共用 tags.js 和瀏覽器裡存的訂閱 ---------- */
  const SECTIONS = window.FOMO_TAG_SECTIONS || [];
  const SUB_KEY = "fomoless-subscription";
  let saved = [];
  try { saved = JSON.parse(localStorage.getItem(SUB_KEY) || "[]"); } catch (e) {}
  if (!Array.isArray(saved)) saved = [];

  // 每個標籤在哪些區塊（活動形式「講座」同時在職涯成長、娛樂與其他）
  const TAG_SECTIONS = {};
  SECTIONS.forEach(sec => sec.groups.forEach(g => g.tags.forEach(t => {
    (TAG_SECTIONS[t] = TAG_SECTIONS[t] || []).push(sec);
  })));

  // 活動身上的標籤是名稱（例如「講座」），訂閱存的值可能連區塊（「職涯成長:講座」）。
  // 回傳使用者訂閱到的那個區塊；沒訂閱回 null。
  function subscribedSection(tag) {
    for (const sec of TAG_SECTIONS[tag] || []) {
      if (saved.includes(tag) || saved.includes(sec.name + ":" + tag)) return sec;
    }
    return null;
  }

  // 有顏色＝使用者有訂閱；沒訂閱是白色
  function chips(e) {
    return (e.tags || []).filter(t => TAG_SECTIONS[t]).map(t => {
      const sec = subscribedSection(t);
      const style = sec ? ` style="--c:var(--${sec.key});--c-bg:var(--${sec.key}-bg)"` : "";
      return `<span class="chip ${sec ? "on" : ""}"${style}><i class="dot"></i>${esc(t)}</span>`;
    }).join("");
  }

  // 卡片右下的小圓點：有訂閱到的區塊顏色
  function dots(e) {
    const keys = new Set((e.tags || []).map(subscribedSection).filter(Boolean).map(s => s.key));
    return SECTIONS.filter(s => keys.has(s.key)).map(s => `<i style="background:var(--${s.key})"></i>`).join("");
  }
  const matchesMine = e => (e.tags || []).some(t => subscribedSection(t));

  // 「找活動」上方的五大區：活動形式在兩區都有時不算進任何一區
  const inSection = (e, key) => (e.tags || []).some(t => {
    const secs = TAG_SECTIONS[t] || [];
    return secs.length === 1 && secs[0].key === key;
  });

  /* ---------- 小工具 ---------- */
  const $ = s => document.querySelector(s);
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  // 海報由同一個 CloudFront 的 /posters/ 提供；Portal 的 image_urls 要登入 iNCU 才看得到，所以不用
  const posterUrl = e => (/^posters\/(?:[\w-]+\/)*[\w-]+\.\w+$/.test(e.poster_key || "") ? "/" + e.poster_key : null);
  const safeUrl = u => (typeof u === "string" && /^https?:\/\//i.test(u) ? u : null);
  const WD = "日一二三四五六";

  // 一律用台灣時間顯示（不管手機設定在哪個時區）
  function tw(iso) {
    const t = new Date(new Date(iso).getTime() + 8 * 3600e3);
    return { y: t.getUTCFullYear(), m: t.getUTCMonth(), d: t.getUTCDate(), wd: t.getUTCDay(), hh: t.getUTCHours(), mi: t.getUTCMinutes() };
  }
  const pad = n => String(n).padStart(2, "0");
  const hm = t => `${pad(t.hh)}:${pad(t.mi)}`;
  const day = t => `${t.m + 1}/${t.d}（${WD[t.wd]}）`;
  const dayKey = t => `${t.y}-${t.m}-${t.d}`;
  const TODAY = tw(NOW.toISOString());
  // 今天以前就開始、還沒結束的活動（例如展覽）；開始日期已經過了，改顯示到哪一天
  const ongoing = e => Boolean(e.end_at) && new Date(e.end_at) > NOW && new Date(e.start_at) < NOW && dayKey(tw(e.start_at)) !== dayKey(TODAY);
  const num = v => (typeof v === "number" ? v : null);
  // 沒有海報時顯示主辦單位的第一個字（跳過括號、空白）
  const initial = s => (String(s || "").match(/[\p{L}\p{N}]/u) || ["活"])[0];
  const hours = list => (list || []).reduce((a, x) => a + (x.hours || 0), 0);

  // registration_state → 顯示文字（frontend/README.md 的對照表）
  function stateLabel(e) {
    const s = e.registration_state;
    if (s === "open") return e.registration_method === "none" ? "免報名" : "報名中";
    return { waitlist: "可候補", full: "已額滿", not_started: "尚未開放", closed: "已截止" }[s] || "";
  }
  function stateTag(e) {
    const label = stateLabel(e);
    return label ? `<span class="status ${esc(e.registration_state)}"><i></i>${label}</span>` : "";
  }
  const canRegister = e => ["open", "waitlist"].includes(e.registration_state);

  const MODE = { onsite: "", online: "線上", hybrid: "實體＋線上" };
  const CONDITION = { sign_in: "簽到", sign_out: "簽退", both: "簽到、簽退", other: "其他（見活動內容）" };

  /* ---------- 場次合併：資料一筆是一個場次，同一天、同一活動的場次合併成一筆顯示 ---------- */
  // activity_id 只在同一來源內唯一；沒有 activity_id 的自成一組（同 activity_flex.py 的 group_sessions）
  const groupKey = e => [e.source, e.activity_id || "id:" + e.event_id, dayKey(tw(e.start_at))].join("|");
  function groupSessions(list) {
    const groups = new Map();
    list.forEach(e => { const k = groupKey(e); if (!groups.has(k)) groups.set(k, []); groups.get(k).push(e); });
    return [...groups.values()].map(g => g.sort((a, b) => a.start_at.localeCompare(b.start_at)));
  }

  // 場次標題是「活動名稱｜場次名稱」。合併後取共同的開頭，例如「一對一業師諮詢｜王小明 12/3(四)」
  function groupTitle(g) {
    const titles = g.map(e => e.title || "");
    if (titles.every(t => t === titles[0])) return titles[0];
    let n = 0;
    while (n < titles[0].length && titles.every(t => t[n] === titles[0][n])) n++;
    // 退回到最後一個分隔處，不要停在字詞或時間的中間
    const common = titles[0].slice(0, n).replace(/[^\s｜]*$/, "").replace(/[\s｜]+$/, "");
    const name = g[0].activity_title || "";
    return common.length > name.length ? common : name || titles[0];
  }

  // 合併後的報名狀態和連結用「最能報名」的那一場；一樣的話用最早的
  const STATE_ORDER = ["open", "waitlist", "not_started", "full", "closed"];
  const stateRank = e => { const i = STATE_ORDER.indexOf(e.registration_state); return i < 0 ? STATE_ORDER.length : i; };
  const bestSession = g => g.reduce((a, b) => (stateRank(b) < stateRank(a) ? b : a));

  // 場次的時間，例如 10:00–11:00；跨日的只顯示開始時間
  function timeRange(first, last = first) {
    const s = tw(first.start_at), en = last.end_at ? tw(last.end_at) : null;
    return hm(s) + (en && dayKey(en) === dayKey(s) ? "–" + hm(en) : "");
  }
  // 合併後一筆要顯示的內容；只有一場時跟原本一樣
  function summary(g) {
    const best = bestSession(g), many = g.length > 1;
    const last = g.reduce((a, b) => ((b.end_at || b.start_at) > (a.end_at || a.start_at) ? b : a));
    return {
      best, start: tw(g[0].start_at), until: ongoing(last) ? tw(last.end_at) : null,
      href: "#event/" + encodeURIComponent(best.event_id),
      title: groupTitle(g),
      time: many ? timeRange(g[0], last) : hm(tw(g[0].start_at)),
      slots: many ? `共 ${g.length} 個時段` : "",
      location: g.every(e => e.location === g[0].location) ? g[0].location : "多個地點",
      tags: { tags: [...new Set(g.flatMap(e => e.tags || []))] },
    };
  }

  // Google 日曆「新增活動」網址，規則同 LINE 卡片（backend/webhook/activity_flex.py 的 google_calendar_url）
  function googleCalendarUrl(e) {
    const start = new Date(e.start_at);
    if (isNaN(start)) return null;
    let end = e.end_at ? new Date(e.end_at) : null;
    if (!end || isNaN(end) || end <= start) end = new Date(start.getTime() + 60 * 60e3);
    const utc = t => t.toISOString().replace(/[-:]/g, "").replace(/\.\d+/, "");
    const p = new URLSearchParams({ action: "TEMPLATE", text: e.title || "校園活動", dates: `${utc(start)}/${utc(end)}` });
    if (e.location) p.set("location", e.location);
    const page = safeUrl(e.info_url);
    if (page) p.set("details", "活動頁面：" + page);
    return "https://calendar.google.com/calendar/render?" + p.toString().replace(/\+/g, "%20");
  }

  /* ---------- 狀態 ---------- */
  let events = null;          // 列表資料；null＝還沒載入
  let loadError = false;
  const ui = { query: "", sec: "all", sort: "date", onlyOpen: false, onlyMine: false, onlyFav: false, layout: "cards", calY: TODAY.y, calM: TODAY.m, calDay: dayKey(TODAY) };
  try { ui.layout = localStorage.getItem("fomoless-layout") || "cards"; } catch (e) {}

  /* ---------- 收藏：要用 LINE 登入，存在伺服器；沒設定 LIFF 時不顯示 ---------- */
  const fav = { status: "off", ids: new Set(), reminders: false };
  function setFavorites(data) { fav.ids = new Set(data.event_ids); fav.reminders = data.reminders; }

  async function loadFavorites() {
    let { status } = await FOMO_LINE.start({ autoLogin: false });
    if (status === "in") {
      try { setFavorites(await FOMO_LINE.request("GET", "/me/favorites")); }
      catch (err) { status = err.status === 401 ? "guest" : "error"; }
    }
    fav.status = status;
    paintFavorite();
    if (events && $("#results")) render();   // 補上「只看收藏」
  }

  // 詳細頁先畫好按鈕，知道有沒有登入後才顯示
  function paintFavorite() {
    const b = $("#fav");
    if (!b) return;
    const on = fav.ids.has(b.dataset.id);
    b.hidden = !["guest", "in"].includes(fav.status);
    b.setAttribute("aria-pressed", String(on));
    b.innerHTML = `<svg viewBox="0 0 24 24" fill="${on ? "currentColor" : "none"}" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"><path d="M7 4h10a1 1 0 0 1 1 1v15l-6-4-6 4V5a1 1 0 0 1 1-1z"/></svg>${on ? "已收藏" : "收藏"}`;
  }

  async function toggleFavorite(b) {
    if (fav.status === "guest") return FOMO_LINE.login();
    const favorite = !fav.ids.has(b.dataset.id), say = text => { if (b.isConnected) $("#favHint").textContent = text; };
    b.disabled = true;
    try {
      setFavorites(await FOMO_LINE.request("PUT", "/me/favorites/" + encodeURIComponent(b.dataset.id), { favorite }));
      say(!favorite ? "已取消收藏" : fav.reminders ? "已收藏，活動前一天晚上會用 LINE 提醒你" : "已收藏");
    } catch (err) {
      if (err.status === 401) fav.status = "guest";
      say(err.status === 401 ? "登入已過期，請再按一次重新登入" : err.status ? err.message : "網路連線失敗，請再試一次");
    }
    b.disabled = false;
    paintFavorite();
  }

  /* ---------- 找活動、搜尋 ---------- */
  function filtered() {
    const words = ui.query.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const list = events.filter(e => {
      if (ui.sec !== "all" && !inSection(e, ui.sec)) return false;
      if (ui.onlyOpen && !canRegister(e)) return false;
      if (ui.onlyFav && !fav.ids.has(e.event_id)) return false;
      if (!words.length) return true;
      const hay = [e.title, e.activity_title, e.host, e.speaker, e.location, ...(e.tags || []),
        ...(e.learning_passport_hours || []).map(x => x.category)].join(" ").toLowerCase();
      return words.every(w => hay.includes(w));
    });
    const seats = e => (num(e.capacity) !== null && num(e.registered_count) !== null ? e.capacity - e.registered_count : -1);
    if (ui.sort === "date") list.sort((a, b) => ongoing(a) - ongoing(b) || a.start_at.localeCompare(b.start_at));   // 進行中的排最後，同 API
    if (ui.sort === "hours") list.sort((a, b) => hours(b.learning_passport_hours) - hours(a.learning_passport_hours));
    if (ui.sort === "seats") list.sort((a, b) => seats(b) - seats(a));
    return list;
  }

  function card(g) {
    const { best: e, start: s, until, href, title, time, slots, tags } = summary(g);
    const img = posterUrl(e);
    const top = img ? `<div class="ph"><img src="${esc(img)}" alt="" loading="lazy" onerror="this.remove()"></div>`
      : `<div class="ph noimg"><span>${esc(initial(e.host))}</span></div>`;
    return `<a class="card" href="${href}">${top}<div class="body">
      <div class="m num">${until ? `進行中，到 ${day(until)}` : `${s.y !== TODAY.y ? s.y + "/" : ""}${day(s)} ${time}`}</div><div class="t">${esc(title)}</div>
      ${slots ? `<div class="m">${slots}</div>` : ""}
      <div class="m one">${esc(e.host)}</div>
      <div class="m" style="display:flex;justify-content:space-between;align-items:center">${stateTag(e) || "<span></span>"}<span class="mini">${dots(tags)}</span></div>
    </div></a>`;
  }

  function rows(groups, empty) {
    if (!groups.length) return `<p class="empty">${empty}</p>`;
    return `<div class="rows">${groups.map(g => {
      const { best: e, start: s, until, href, title, time, slots, location, tags } = summary(g);
      return `<a class="row" href="${href}" style="color:inherit;text-decoration:none">
        <div class="date"><b>${s.d}</b><small>${s.m + 1}月 ${WD[s.wd]}</small></div>
        <div><div class="t">${esc(title)}</div>
        <div class="m"><span class="num">${until ? `進行中，到 ${day(until)}` : time}</span>${slots ? `<span>${slots}</span>` : ""}<span>${esc(location)}</span>${stateTag(e)}<span class="mini">${dots(tags)}</span></div></div>
      </a>`;
    }).join("")}</div>`;
  }

  function resultsHTML() {
    const list = groupSessions(filtered());
    const body = list.length
      ? (ui.layout === "list" ? rows(list, "") : `<div class="cards">${list.map(card).join("")}</div>`)
      : `<p class="empty">${ui.query.trim() ? `找不到符合「${esc(ui.query)}」的活動。試試活動名稱、單位、講者或標籤，例如「國際視野」「AI」。` : "目前沒有符合條件的活動。"}</p>`;
    return `<div class="filterline"><span><span class="num">${list.length}</span> 個活動</span>
      <span class="lay" role="group" aria-label="排版">
        <button class="ib sm" data-layout="cards" aria-pressed="${ui.layout !== "list"}" aria-label="區塊"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg></button>
        <button class="ib sm" data-layout="list" aria-pressed="${ui.layout === "list"}" aria-label="條列"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M8 6h12M8 12h12M8 18h12"/><circle cx="4.5" cy="6" r="1"/><circle cx="4.5" cy="12" r="1"/><circle cx="4.5" cy="18" r="1"/></svg></button>
      </span></div>${body}`;
  }

  function viewList() {
    const cnt = k => groupSessions(k === "all" ? events : events.filter(e => inSection(e, k))).length;
    const pills = [["all", "全部"], ...SECTIONS.map(s => [s.key, s.name])];
    return `<div class="view">
      <div class="pagehead"><h1 class="ph1">找活動</h1><p class="sub">進行中和接下來 30 天的中大活動，看時數、名額和報名狀態。</p></div>
      ${USE_API ? "" : `<p class="banner">目前是假資料（本機預覽）。部署到網站上會改讀真實活動。</p>`}
      <div class="panel">
        <div class="pills">${pills.map(([k, n]) => `<button class="pill" data-sec="${k}" aria-pressed="${ui.sec === k}">${esc(n)} <span class="num">${cnt(k)}</span></button>`).join("")}</div>
        <div class="searchrow">
          <label class="search"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="6.5"/><path d="m16 16 4 4"/></svg>
            <input id="q" type="search" placeholder="活動、單位、講者、標籤" value="${esc(ui.query)}" autocomplete="off" enterkeyhint="search" aria-label="搜尋活動"></label>
          <select id="sort" aria-label="排序">
            ${[["date", "即將舉行的在前"], ["hours", "學習護照時數多"], ["seats", "剩餘名額多"]].map(([k, l]) => `<option value="${k}" ${ui.sort === k ? "selected" : ""}>${l}</option>`).join("")}
          </select>
        </div>
        <label class="toggle small"><input type="checkbox" id="open" ${ui.onlyOpen ? "checked" : ""}><span></span>只看還能報名的（含候補）</label>
        ${fav.status === "in" ? `<label class="toggle small"><input type="checkbox" id="onlyFav" ${ui.onlyFav ? "checked" : ""}><span></span>只看我收藏的</label>` : ""}
      </div>
      <div id="results">${resultsHTML()}</div>
    </div>`;
  }

  /* ---------- 行事曆 ---------- */
  function viewCal() {
    const list = ui.onlyMine ? events.filter(matchesMine) : events;
    const by = {};
    const groups = groupSessions(list);
    // 進行中的活動從今天列到結束那天（最多到下個月底），其他的列在開始那天
    const daysOf = g => {
      const until = summary(g).until;
      if (!until) return [tw(g[0].start_at)];
      const days = [], last = Math.min(Date.UTC(until.y, until.m, until.d), Date.UTC(TODAY.y, TODAY.m + 2, 0));
      for (let t = Date.UTC(TODAY.y, TODAY.m, TODAY.d); t <= last; t += 864e5) {
        const d = new Date(t);
        days.push({ y: d.getUTCFullYear(), m: d.getUTCMonth(), d: d.getUTCDate() });
      }
      return days;
    };
    const shown = new Map(groups.map(g => [g, daysOf(g)]));
    shown.forEach((days, g) => days.forEach(d => { const k = dayKey(d); (by[k] = by[k] || []).push(g); }));
    // API 只給接下來 30 天：可以翻到有資料的月份，而且至少翻得到下個月（沒活動時箭頭才不會看起來壞掉）
    const months = [...shown.values()].flat().map(t => t.y * 12 + t.m);
    const lo = Math.min(TODAY.y * 12 + TODAY.m, ...months), hi = Math.max(TODAY.y * 12 + TODAY.m + 1, ...months);
    const cur = ui.calY * 12 + ui.calM;
    const first = new Date(Date.UTC(ui.calY, ui.calM, 1));
    const cells = [];
    for (let i = 0; i < 42; i++) cells.push(new Date(Date.UTC(ui.calY, ui.calM, 1 - first.getUTCDay() + i)));
    const keyOf = c => `${c.getUTCFullYear()}-${c.getUTCMonth()}-${c.getUTCDate()}`;
    const inMonth = groups.filter(g => shown.get(g).some(t => t.y === ui.calY && t.m === ui.calM)).length;
    const [, sm, sd] = ui.calDay.split("-").map(Number);
    const arrow = (id, label, ok, d) => `<button class="ib" id="${id}" aria-label="${label}" ${ok ? "" : "disabled style='opacity:.3'"}><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="${d}"/></svg></button>`;
    return `<div class="view">
      <div class="pagehead"><h1 class="ph1">行事曆</h1><p class="sub">點日期看當天的活動，只列出進行中和接下來 30 天的活動。</p></div>
      <div class="filterline"><span>${inMonth ? `<span class="num">${inMonth}</span> 場活動在這個月` : "這個月目前沒有活動"}</span>
        <label class="toggle"><input type="checkbox" id="mine" ${ui.onlyMine ? "checked" : ""}><span></span>只看符合我的標籤</label></div>
      <div class="calgrid"><div class="calbox">
        <div class="calhead">${arrow("prevM", "上個月", cur > lo, "M15 6l-6 6 6 6")}<b>${ui.calY} 年 ${ui.calM + 1} 月</b>${arrow("nextM", "下個月", cur < hi, "M9 6l6 6-6 6")}</div>
        <div class="cal">${[...WD].map(w => `<div class="wd">${w}</div>`).join("")}
        ${cells.map(c => {
          const k = keyOf(c), n = (by[k] || []).length;
          return `<button data-day="${k}" class="${c.getUTCMonth() !== ui.calM ? "out" : ""} ${k === dayKey(TODAY) ? "today" : ""}" aria-pressed="${k === ui.calDay}" aria-label="${c.getUTCMonth() + 1} 月 ${c.getUTCDate()} 日，${n} 場活動"><span>${c.getUTCDate()}</span><span class="dots">${"<i></i>".repeat(Math.min(n, 3))}</span></button>`;
        }).join("")}</div>
      </div>
      <div class="daylist"><h2>${sm + 1}/${sd} 的活動</h2>${rows(by[ui.calDay] || [], "這天沒有活動。")}</div></div>
    </div>`;
  }

  /* ---------- 活動詳細頁 ---------- */
  // 同一天的其他時段：點了直接切換（data-slot，見下方 click 事件）
  function slotsHTML(e) {
    const g = groupSessions((events || []).filter(x => groupKey(x) === groupKey(e)))[0] || [];
    if (g.length < 2 || !g.some(x => x.event_id === e.event_id)) return "";
    const title = groupTitle(g);
    return `<div><h2>當天時段（${g.length}）</h2><div class="slots">${g.map(x => {
      // 場次名稱除了時間還有別的字才顯示，例如「下午場」；標題沒有共同開頭時顯示完整標題
      const full = x.title || "";
      const name = full.startsWith(title) ? full.slice(title.length).replace(/^[\s｜]+/, "") : full;
      // 地點、講者在各時段不同時才顯示，同時間的場次才分得出來
      const extra = ["location", "speaker"].filter(k => x[k] && !full.includes(x[k]) && g.some(y => y[k] !== x[k])).map(k => x[k]);
      const label = [/\p{L}/u.test(name) ? name : "", ...extra].filter(Boolean).join("・");
      return `<a class="slot" data-slot href="#event/${encodeURIComponent(x.event_id)}" ${x.event_id === e.event_id ? 'aria-current="true"' : ""}>
        <span><b class="num">${timeRange(x)}</b>${label ? ` ${esc(label)}` : ""}</span>${stateTag(x)}</a>`;
    }).join("")}</div></div>`;
  }

  function viewEvent(e) {
    const s = tw(e.start_at), en = e.end_at ? tw(e.end_at) : null;
    const time = `${day(s)} ${hm(s)}${en ? "–" + (dayKey(en) === dayKey(s) ? "" : day(en) + " ") + hm(en) : ""}`;
    const img = posterUrl(e);
    const lp = e.learning_passport_hours || [], ss = e.soft_skill_hours || [];
    const seat = (a, b) => (num(a) !== null && num(b) !== null ? `<span class="num">${a}/${b}</span> 人` : null);
    const main = seat(e.registered_count, e.capacity), wait = seat(e.waitlist_count, e.waitlist_capacity);
    const rs = e.registration_start ? tw(e.registration_start) : null, re = e.registration_end ? tw(e.registration_end) : null;
    const regUrl = safeUrl(e.registration_url) || safeUrl(e.info_url);
    // 投稿活動的 info_url 就是這一頁（給 LINE 卡片用），不用再連回自己
    const pageUrl = e.source === "host_submission" ? null : safeUrl(e.info_url);
    const cal = googleCalendarUrl(e);
    const btn = canRegister(e) && e.registration_method !== "none" && regUrl
      ? `<a class="btn" href="${esc(regUrl)}" target="_blank" rel="noopener">${e.registration_state === "waitlist" ? "去候補" : "去報名"}</a>` : "";
    const hint = btn ? (e.registration_method === "external" ? "報名使用外部表單" : e.registration_method === "portal" ? "報名需登入 Portal" : "") : "";
    return `<div class="view detail">
      <a class="textbtn back" href="#list" id="back" style="align-self:flex-start;color:var(--muted)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M15 6l-6 6 6 6"/></svg>所有活動</a>
      <div class="poster">${img ? `<img src="${esc(img)}" alt="活動海報" onerror="this.remove()">` : "這場沒有海報"}</div>
      <div class="info">
      <div>
        <div class="eyebrow">${stateTag(e)}${stateTag(e) && e.host ? "<span>·</span>" : ""}<span>${esc(e.host)}</span></div>
        <h1>${esc(e.title)}</h1>
      </div>
      <div class="chips">${chips(e)}</div>
      ${slotsHTML(e)}
      <hr class="sep">
      <dl class="kv">
        <dt>時間</dt><dd><span class="num">${time}</span></dd>
        ${e.location || e.mode ? `<dt>地點</dt><dd>${esc(e.location)}${MODE[e.mode] ? `（${MODE[e.mode]}）` : ""}</dd>` : ""}
        ${e.speaker ? `<dt>講者</dt><dd>${esc(e.speaker)}</dd>` : ""}
        ${main ? `<dt>名額</dt><dd>正取 ${main}${wait ? `・候補 ${wait}` : ""}<div class="bar"><span style="width:${Math.min(100, e.capacity ? (e.registered_count / e.capacity) * 100 : 0)}%"></span></div></dd>` : ""}
        ${rs || re ? `<dt>報名</dt><dd><span class="num">${rs ? day(rs) : ""} – ${re ? day(re) + " " + hm(re) : ""}</span></dd>` : ""}
        ${e.audience ? `<dt>對象</dt><dd>${esc(e.audience)}</dd>` : ""}
        ${e.perks ? `<dt>福利</dt><dd>${esc(e.perks)}</dd>` : ""}
      </dl>
      ${lp.length || ss.length ? `<div><h2>可得時數</h2><div class="hours">
        ${lp.length ? `<div class="hrow"><div><div class="lbl">學習護照</div>${lp.map(x => esc(x.category)).join("、")}</div><b class="num">${+hours(lp).toFixed(2)} h</b></div>` : ""}
        ${ss.length ? `<div class="hrow"><div><div class="lbl">軟實力</div>${ss.map(x => esc(x.category)).join("、")}</div><b class="num">${+hours(ss).toFixed(2)} h</b></div>` : ""}
        ${CONDITION[e.learning_passport_condition] ? `<div class="note">認證條件：${CONDITION[e.learning_passport_condition]}</div>` : ""}
      </div></div>` : ""}
      ${e.description ? `<div><h2>活動內容</h2><div class="desc clip" id="desc">${esc(e.description)}</div><button class="link" id="more" style="margin-top:6px">展開全文</button></div>` : ""}
      ${(e.sdgs_tags || []).length ? `<div class="note">SDGs：${e.sdgs_tags.map(esc).join("、")}</div>` : ""}
      ${pageUrl ? `<a class="link" href="${esc(pageUrl)}" target="_blank" rel="noopener">開啟原始活動頁面${e.source === "crawler_portal" ? "（需登入 Portal）" : ""}</a>` : ""}
      <div class="cta">
      <button class="textbtn" id="fav" type="button" data-id="${esc(e.event_id)}" hidden></button>
      ${cal ? `<a class="textbtn" href="${esc(cal)}" target="_blank" rel="noopener"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><rect x="4" y="5" width="16" height="15" rx="2"/><path d="M4 10h16M9 3v4M15 3v4"/></svg>加入 Google 日曆</a>` : ""}
      ${btn}
      </div>
      ${hint ? `<div class="hint">${hint}</div>` : ""}
      <div class="hint" id="favHint" role="status"></div>
      </div>
    </div>`;
  }

  /* ---------- 畫面切換 ---------- */
  const stateBox = (msg, retry) => `<div class="view"><div class="state"><p style="margin:0">${msg}</p>${retry ? `<button class="btn" id="retry">重新載入</button>` : ""}<a class="link" href="#list">回到所有活動</a></div></div>`;
  let renderId = 0;
  let cameFromList = false;

  // 詳細頁和列表共用同一個進行中的請求，載入到一半切換畫面不會重新等一次
  let listRequest = null;
  function loadList() {
    if (!listRequest) listRequest = loadEvents().then(list => { events = list; }).finally(() => { listRequest = null; });
    return listRequest;
  }

  async function render() {
    const id = ++renderId;
    const hash = decodeURIComponent((location.hash || "#list").slice(1));
    const route = hash.startsWith("event/") ? "event" : ["cal", "search"].includes(hash) ? hash : "list";
    // 找活動和搜尋是同一頁，上方只留「搜尋」一個圖示
    const nav = route === "list" ? "search" : route;
    document.querySelectorAll("[data-nav]").forEach(a => a.setAttribute("aria-current", a.dataset.nav === nav ? "page" : "false"));
    const sc = $("#scroll");

    if (route === "event") {
      const eventId = hash.slice("event/".length);
      // 列表已經有的資料先顯示，詳情（含活動內容）載入後再補上
      const known = events && events.find(e => e.event_id === eventId);
      sc.innerHTML = known ? viewEvent(known) : stateBox("載入中…");
      document.title = (known ? known.title + "｜" : "") + "FomoLess";
      try {
        // 從 LINE 直接開詳細頁時還沒有列表，一起載入才知道同一天有哪些時段；列表很慢或失敗都不影響詳情
        const listLoaded = events ? null : loadList().catch(() => {});
        const e = await loadEvent(eventId);
        if (id !== renderId) return;
        sc.innerHTML = e ? viewEvent(e) : stateBox("找不到這個活動，可能已經下架了。");
        document.title = (e ? e.title + "｜" : "") + "FomoLess";
        // 詳情先顯示，列表比較晚到時只補上「當天時段」，不重畫整頁
        if (e && !events) listLoaded.then(() => {
          if (id === renderId) sc.querySelector(".chips").insertAdjacentHTML("afterend", slotsHTML(e));
        });
      } catch (err) {
        if (id !== renderId) return;
        if (!known) sc.innerHTML = stateBox("活動載入失敗，請稍後再試。", true);
      }
      bindEvent();
      return;
    }

    document.title = (route === "cal" ? "行事曆" : "找活動") + "｜FomoLess";
    if (!events) {
      sc.innerHTML = loadError ? stateBox("活動載入失敗，請稍後再試。", true) : stateBox("載入中…");
      if (loadError) return bindRetry();
      try { await loadList(); } catch (err) { loadError = true; }
      if (id !== renderId) return;
      return render();
    }
    sc.innerHTML = route === "cal" ? viewCal() : viewList();
    if (route === "search") $("#q").focus();
  }

  function bindRetry() {
    const r = $("#retry");
    if (r) r.onclick = () => { loadError = false; render(); };
  }
  function bindEvent() {
    bindRetry();
    paintFavorite();
    const more = $("#more"), desc = $("#desc");
    if (more && desc.scrollHeight <= desc.clientHeight + 1) more.remove();   // 內文不長就不用「展開全文」
    else if (more) more.onclick = () => { const d = $("#desc"); d.classList.toggle("clip"); more.textContent = d.classList.contains("clip") ? "展開全文" : "收合"; };
    const back = $("#back");
    if (back && cameFromList) back.onclick = ev => { ev.preventDefault(); history.back(); };
  }
  const refresh = () => { $("#results").innerHTML = resultsHTML(); };

  document.addEventListener("click", ev => {
    const link = ev.target.closest('a[href^="#event/"]');
    if (link && link.matches("[data-slot]")) {
      // 切換時段不留瀏覽紀錄，「返回」才會回到列表，不是上一個時段
      ev.preventDefault();
      if (!link.matches("[aria-current]")) location.replace(link.href);
      return;
    }
    if (link) { cameFromList = true; return; }
    const f = ev.target.closest("#fav");
    if (f) return toggleFavorite(f);
    const lay = ev.target.closest("[data-layout]");
    if (lay) { ui.layout = lay.dataset.layout; try { localStorage.setItem("fomoless-layout", ui.layout); } catch (e) {} return refresh(); }
    const sec = ev.target.closest("[data-sec]");
    if (sec) { ui.sec = sec.dataset.sec; document.querySelectorAll("[data-sec]").forEach(b => b.setAttribute("aria-pressed", String(b === sec))); return refresh(); }
    const d = ev.target.closest("[data-day]");
    if (d) { ui.calDay = d.dataset.day; return render(); }
    const pm = ev.target.closest("#prevM"), nm = ev.target.closest("#nextM");
    if (pm || nm) {
      const t = new Date(Date.UTC(ui.calY, ui.calM + (nm ? 1 : -1), 1));
      ui.calY = t.getUTCFullYear(); ui.calM = t.getUTCMonth(); ui.calDay = `${ui.calY}-${ui.calM}-1`;
      return render();
    }
  });
  document.addEventListener("input", ev => {
    if (ev.target.id === "q") { ui.query = ev.target.value; refresh(); }
  });
  document.addEventListener("change", ev => {
    if (ev.target.id === "sort") { ui.sort = ev.target.value; refresh(); }
    if (ev.target.id === "open") { ui.onlyOpen = ev.target.checked; refresh(); }
    if (ev.target.id === "onlyFav") { ui.onlyFav = ev.target.checked; refresh(); }
    if (ev.target.id === "mine") { ui.onlyMine = ev.target.checked; render(); }
  });
  window.addEventListener("hashchange", () => { render(); $("#scroll").scrollTop = 0; window.scrollTo(0, 0); });

  /* ---------- 測試用：手機的 LIFF 不能改網址，用按鈕改 ?now=（只有 dev 顯示） ---------- */
  if (CONFIG.stage === "dev") {
    const box = document.createElement("details");
    box.className = "devtool";
    box.innerHTML = `<summary>測試${SIM_DATE ? `：${SIM_DATE}` : ""}</summary>
      <form><label>把今天當成<input type="date" name="now" value="${SIM_DATE || ""}" required></label>
        <div><button type="submit">套用</button><button type="button">用真實日期</button></div></form>`;
    // 換掉整串參數再重新載入：從 LIFF 打開時舊的 now 可能包在 liff.state 裡，留著會還原不了
    const apply = date => { location.search = date ? "?now=" + date : ""; };
    box.querySelector("form").addEventListener("submit", ev => { ev.preventDefault(); apply(ev.target.elements.now.value); });
    box.querySelector('[type="button"]').addEventListener("click", () => apply(""));
    document.body.append(box);
  }

  /* ---------- 日夜模式：跟 ../subscription/ 共用設定；沒選過就跟手機系統 ---------- */
  const THEME_KEY = "fomoless-theme";
  const SUN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';
  const MOON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>';
  function applyTheme(t) {
    document.documentElement.dataset.theme = t;
    // 按鈕顯示「按下去會切到哪個模式」
    $("#theme").innerHTML = t === "dark" ? SUN : MOON;
    const label = t === "dark" ? "切換成淺色模式" : "切換成深色模式";
    $("#theme").setAttribute("aria-label", label); $("#theme").title = label;
  }
  let theme = null;
  try { theme = localStorage.getItem(THEME_KEY); } catch (e) {}
  if (!theme) theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  applyTheme(theme);
  $("#theme").addEventListener("click", () => {
    theme = theme === "dark" ? "light" : "dark";
    try { localStorage.setItem(THEME_KEY, theme); } catch (e) {}
    applyTheme(theme);
  });

  render();
  loadFavorites();
})();
