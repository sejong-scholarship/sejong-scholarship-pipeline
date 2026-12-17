"use strict";
// 정답셋 라벨링 도구 프런트. 서버(127.0.0.1)의 /api만 부른다. 외부 네트워크·LLM 없음.

const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const STATUS = { not_started: "미시작", incomplete: "진행 중", complete: "완료", excluded: "제외" };
const NONE_KEYS = [["grade", "학년"], ["department", "학과"], ["grades", "성적"], ["income", "소득"], ["schedule", "신청기간"]];
const NONE_LABEL = Object.fromEntries(NONE_KEYS);
const FIELDS = { humanities: "인문", social: "사회", natural: "자연", engineering: "공학", arts_sports: "예체능", medical: "의학", education: "교육" };
const TERMS = { prev: "직전학기", prev2: "직직전학기", cumulative: "누적(전체학기)", each_regular: "매 정규학기", specific: "특정 학기" };

const S = { notices: [], cur: null, text: "", model: null, dirty: false, selection: "", activeId: null,
  errors: [], msg: null, deps: [], depMap: {}, cfg: {}, nextId: 1, hash: null, readonly: null, conflict: false };

function uid() { return "n" + S.nextId++; }

// ---------- 조건 종류 ----------
const TYPES = {
  grade_level: { label: "학년 (grade_level)", sec: "grade", def: () => ({ values: [], basis: "current", ovFive: [], ovFinal: [] }) },
  completed_semesters: { label: "이수 학기 (completed_semesters)", sec: "grade", def: () => ({ min: "", max: "", fiveMin: "", fiveMax: "", finalMin: "", finalMax: "" }) },
  department: { label: "학과·계열 (department)", sec: "dept", def: () => ({ include: [], fields: [] }) },
  gpa: { label: "평점 (gpa, 4.5 만점)", sec: "grades", def: () => termDef({}) },
  percentile_score: { label: "백분위 점수 (percentile_score)", sec: "grades", def: () => termDef({}) },
  credits: { label: "이수 학점 (credits)", sec: "grades", def: () => termDef({ scope: "all" }) },
  income: { label: "소득 (income)", sec: "income", def: () => ({ basis: "kosaf_bracket", max: "" }) },
  raw: { label: "기타 조건 (JSON 직접)", sec: "raw", def: () => ({ json: "" }) },
};
function termDef(extra) { return { min: "", term: "prev", year: "", semester: "1", fy: "", fiveY: "", ...extra }; }
const KNOWN_KEYS = {
  grade_level: ["type", "values", "basis", "overrides", "evidence"], completed_semesters: ["type", "min", "max", "overrides", "evidence"],
  department: ["type", "include", "fields", "evidence"], income: ["type", "basis", "max", "evidence"],
  gpa: ["type", "min", "scale", "term", "year", "semester", "overrides", "evidence"],
  percentile_score: ["type", "min", "term", "year", "semester", "overrides", "evidence"],
  credits: ["type", "min", "scope", "term", "year", "semester", "overrides", "evidence"],
};

const num = (s) => { if (s === "" || s == null) return undefined; const n = Number(s); return Number.isNaN(n) ? s : n; };
const evOf = (ev) => { const e = { quote: ev.quote || "" }; if (ev.source_field) e.source_field = ev.source_field; return e; };

function newCond(type) { return { id: uid(), kind: "cond", type, f: TYPES[type].def(), rest: {}, ev: { quote: "", source_field: "" } }; }

function condFromJson(o) {
  const type = TYPES[o.type] && o.type !== "raw" ? o.type : "raw";
  const c = { id: uid(), kind: "cond", type, rest: {}, ev: { quote: o.evidence?.quote || "", source_field: o.evidence?.source_field || "" } };
  if (type === "raw") {
    const { evidence, ...r } = o; c.f = { json: JSON.stringify(r, null, 1) }; return c;
  }
  const s = (v) => (v == null ? "" : String(v));
  const ov = o.overrides || {}, five = ov.five_year || {}, fin = ov.final_year || {};
  // 스키마가 허용하는 예외: grade_level은 values 목록, completed_semesters는 min/max. 그 밖의 키는 rest로 보존.
  const leftover = {};
  for (const [k, v] of Object.entries(ov)) if (k !== "five_year" && k !== "final_year") leftover[k] = v;
  if (type === "grade_level" || type === "completed_semesters") {
    const keep = type === "grade_level" ? ["values"] : ["min", "max"];
    for (const [k, sub] of [["five_year", five], ["final_year", fin]]) {
      const extra = Object.fromEntries(Object.entries(sub).filter(([a]) => !keep.includes(a)));
      if (Object.keys(extra).length) (leftover[k] = leftover[k] || {}), Object.assign(leftover[k], extra);
    }
    if (Object.keys(leftover).length) c.restOv = leftover;
  }
  if (type === "grade_level") c.f = { values: (o.values || []).map(Number), basis: o.basis || "current",
    ovFive: (five.values || []).map(Number), ovFinal: (fin.values || []).map(Number) };
  else if (type === "completed_semesters") c.f = { min: s(o.min), max: s(o.max),
    fiveMin: s(five.min), fiveMax: s(five.max), finalMin: s(fin.min), finalMax: s(fin.max) };
  else if (type === "department") c.f = { include: [...(o.include || [])], fields: [...(o.fields || [])] };
  else if (type === "income") c.f = { basis: o.basis || "kosaf_bracket", max: s(o.max) };
  else c.f = { min: s(o.min), term: o.term || "prev", year: s(o.year), semester: s(o.semester || 1),
    fy: s(o.overrides?.final_year?.min), fiveY: s(o.overrides?.five_year?.min), scope: o.scope || "all" };
  for (const k of Object.keys(o)) if (!KNOWN_KEYS[type].includes(k)) c.rest[k] = o[k];
  if (o.overrides && type === "income") c.rest.overrides = o.overrides;
  return c;
}

function condToJson(c) {
  const f = c.f, ev = evOf(c.ev);
  if (c.type === "raw") {
    let o; try { o = JSON.parse(f.json); } catch (e) { throw new Error("기타 조건 JSON 형식 오류: " + e.message); }
    if (c.ev.quote || !o.evidence) o.evidence = ev;
    return o;
  }
  let o = { type: c.type };
  const mm = (a, b) => { const r = {}, x = num(a), y = num(b); if (x !== undefined) r.min = x; if (y !== undefined) r.max = y; return r; };
  const putOv = (five, fin) => {
    const ov = {};
    if (five && Object.keys(five).length) ov.five_year = five;
    if (fin && Object.keys(fin).length) ov.final_year = fin;
    for (const [k, v] of Object.entries(c.restOv || {})) ov[k] = { ...(ov[k] || {}), ...v };
    if (Object.keys(ov).length) o.overrides = ov;
  };
  const vals = (a) => (a.length ? { values: [...a].sort((p, q) => p - q) } : null);
  if (c.type === "grade_level") { o.values = [...f.values].sort((p, q) => p - q); o.basis = f.basis; putOv(vals(f.ovFive), vals(f.ovFinal)); }
  else if (c.type === "completed_semesters") { Object.assign(o, mm(f.min, f.max)); putOv(mm(f.fiveMin, f.fiveMax), mm(f.finalMin, f.finalMax)); }
  else if (c.type === "department") { if (f.include.length) o.include = f.include; if (f.fields.length) o.fields = f.fields; }
  else if (c.type === "income") { o.basis = f.basis; o.max = num(f.max) ?? ""; }
  else {
    o.min = num(f.min) ?? "";
    if (c.type === "gpa") o.scale = 4.5;
    if (c.type === "credits") o.scope = f.scope;
    o.term = f.term;
    if (f.term === "specific") { o.year = num(f.year) ?? ""; o.semester = num(f.semester); }
    const ov = {}; const fy = num(f.fy), fv = num(f.fiveY);
    if (fy !== undefined) ov.final_year = { min: fy };
    if (fv !== undefined) ov.five_year = { min: fv };
    if (Object.keys(ov).length) o.overrides = ov;
  }
  Object.assign(o, c.rest);
  o.evidence = ev;
  return o;
}

function itemFromJson(o) {
  if (!o.type && Array.isArray(o.any_of)) {
    return { id: uid(), kind: "anyof", alts: o.any_of.map((g) => g.map(condFromJson)),
      ev: { quote: o.evidence?.quote || "", source_field: o.evidence?.source_field || "" } };
  }
  return condFromJson(o);
}
function itemToJson(it) {
  if (it.kind === "anyof") return { any_of: it.alts.map((g) => g.map(condToJson)), evidence: evOf(it.ev) };
  return condToJson(it);
}

function stepFromJson(s) {
  const end = s.end || "";
  return { id: uid(), step: s.step || "", start: s.start || "", endDate: end.slice(0, 10), endTime: end.length > 10 ? end.slice(11, 16) : "",
    dl: !!s.is_deadline, ev: { quote: s.evidence?.quote || "", source_field: s.evidence?.source_field || "" } };
}
function stepToJson(s) {
  const o = { step: s.step };
  if (s.start) o.start = s.start;
  if (s.endDate) o.end = s.endTime ? `${s.endDate}T${s.endTime}:00+09:00` : s.endDate;
  o.is_deadline = !!s.dl;
  o.evidence = evOf(s.ev);
  return o;
}

function emptyModel() { return { notice_type: "application", note: "", none: new Set(), items: [], steps: [] }; }
function modelFromLabel(L) {
  const m = emptyModel();
  m.notice_type = L.notice_type || "application"; m.note = L.note || "";
  m.none = new Set(L.none || []);
  m.items = (L.conditions || []).map(itemFromJson);
  m.steps = (L.schedule || []).map(stepFromJson);
  return m;
}
function buildLabel() {
  const m = S.model;
  const L = { label_version: "1", source: { type: S.cur.source, source_id: S.cur.source_id },
    labeler: $("#labeler").value.trim(), notice_type: m.notice_type };
  if (m.notice_type === "application") {
    L.conditions = m.items.map(itemToJson);
    L.schedule = m.steps.map(stepToJson);
    L.none = NONE_KEYS.map((k) => k[0]).filter((k) => m.none.has(k));
  }
  if (m.note.trim()) L.note = m.note;
  return L;
}

// ---------- 항목 찾기 ----------
function* allConds() {
  for (const it of S.model.items) {
    if (it.kind === "anyof") { yield it; for (const g of it.alts) for (const c of g) yield c; } else yield it;
  }
  for (const s of S.model.steps) yield s;
}
const findById = (id) => { for (const x of allConds()) if (x.id === id) return x; return null; };
function removeById(id) {
  const m = S.model;
  m.items = m.items.filter((x) => x.id !== id);
  m.steps = m.steps.filter((x) => x.id !== id);
  for (const it of m.items) if (it.kind === "anyof") it.alts = it.alts.map((g) => g.filter((c) => c.id !== id));
}

// ---------- 원문 하이라이트 ----------
function quoteRegex(q) {
  const toks = q.trim().split(/\s+/).filter(Boolean);
  if (!toks.length) return null;
  return new RegExp(toks.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+"));
}
function renderText() {
  const box = $("#text");
  if (!S.cur) { box.textContent = "왼쪽에서 공고를 고르세요."; return; }
  const ranges = [];
  if (S.model) for (const x of allConds()) {
    const re = x.ev.quote ? quoteRegex(x.ev.quote) : null;
    const m = re && re.exec(S.text);
    if (m) ranges.push([m.index, m.index + m[0].length, x.id === S.activeId]);
  }
  ranges.sort((a, b) => a[0] - b[0]);
  let html = "", pos = 0;
  for (const [a, b, act] of ranges) {
    if (a < pos) continue;
    html += esc(S.text.slice(pos, a)) + `<mark${act ? ' class="active"' : ""}>${esc(S.text.slice(a, b))}</mark>`;
    pos = b;
  }
  box.innerHTML = html + esc(S.text.slice(pos));
}

// ---------- 목록 ----------
function renderProgress() {
  const c = { complete: 0, incomplete: 0, excluded: 0 };
  for (const n of S.notices) if (c[n.status] !== undefined) c[n.status]++;
  $("#progress").textContent = `완료 ${c.complete}/${S.notices.length} · 진행 중 ${c.incomplete} · 제외 ${c.excluded}`;
}
function renderList() {
  const q = $("#q").value.trim().toLowerCase(), sf = $("#sf").value;
  let html = "", last = "";
  for (const n of S.notices) {
    if (sf && n.status !== sf) continue;
    if (q && !(n.title + " " + n.source_id).toLowerCase().includes(q)) continue;
    if (n.source !== last) { html += `<div class="grp">${esc(n.source)}</div>`; last = n.source; }
    const sel = S.cur && S.cur.source === n.source && S.cur.source_id === n.source_id ? " sel" : "";
    html += `<div class="item${sel}" data-s="${esc(n.source)}" data-i="${esc(n.source_id)}"><div class="t">${esc(n.title)}<br><small>${esc(n.source_id)} ${esc(n.posted)}</small></div>` +
      `<span class="badge ${n.status}">${STATUS[n.status]}</span></div>`;
  }
  $("#list").innerHTML = html || '<div class="grp">없음</div>';
  renderProgress();
}

// ---------- 폼 ----------
const inp = (id, k, v, extra = "") => `<input data-id="${id}" data-k="${k}" value="${esc(v)}" ${extra}>`;
const sel = (id, k, v, opts) => `<select data-id="${id}" data-k="${k}">` +
  Object.entries(opts).map(([a, b]) => `<option value="${esc(a)}"${a === String(v) ? " selected" : ""}>${esc(b)}</option>`).join("") + "</select>";

function termRows(c) {
  const f = c.f;
  let h = `<div class="row"><span class="l">기준 학기</span>${sel(c.id, "term", f.term, TERMS)}`;
  if (f.term === "specific") h += `${inp(c.id, "year", f.year, 'type="number" placeholder="연도" min="2000"')}${sel(c.id, "semester", f.semester, { 1: "1학기", 2: "2학기" })}`;
  return h + "</div>";
}
function ovGrades(id, label, arr, cur) {
  return `<div class="row"><span class="l">예외</span>${label} ` + [1, 2, 3, 4, 5].map((n) =>
    `<label><input type="checkbox" data-id="${id}" data-arr="${arr}" data-v="${n}"${cur.includes(n) ? " checked" : ""}>${n}</label>`).join(" ") + "</div>";
}
function cardBody(c) {
  const f = c.f, id = c.id;
  switch (c.type) {
    case "grade_level":
      return `<div class="row"><span class="l">학년</span>` + [1, 2, 3, 4, 5].map((n) =>
        `<label><input type="checkbox" data-id="${id}" data-arr="values" data-v="${n}"${f.values.includes(n) ? " checked" : ""}>${n}</label>`).join(" ") +
        `</div><div class="row"><span class="l">기준</span>${sel(id, "basis", f.basis, { current: "현재 학년", next_term: "다음 학기 학년" })}</div>` +
        ovGrades(id, "5년제 학년", "ovFive", f.ovFive) + ovGrades(id, "최종학년", "ovFinal", f.ovFinal) +
        `<div class="mute">예: "3학년 1학기 진학예정 (5년제는 4학년)" → 학년 3 · 다음 학기 · 5년제 학년 4</div>`;
    case "completed_semesters":
      return `<div class="row"><span class="l">이수학기</span>최소 ${inp(id, "min", f.min, 'type="number" min="0"')} 최대 ${inp(id, "max", f.max, 'type="number" min="0"')}</div>` +
        `<div class="row"><span class="l">5년제</span>최소 ${inp(id, "fiveMin", f.fiveMin, 'type="number" min="0"')} 최대 ${inp(id, "fiveMax", f.fiveMax, 'type="number" min="0"')}</div>` +
        `<div class="row"><span class="l">최종학년</span>최소 ${inp(id, "finalMin", f.finalMin, 'type="number" min="0"')} 최대 ${inp(id, "finalMax", f.finalMax, 'type="number" min="0"')}<span class="mute">예외 기준값 (비우면 없음)</span></div>`;
    case "department": {
      const chips = f.include.map((code) => `<span class="chip">${esc(S.depMap[code]?.name || code)}<button data-act="dept-del" data-id="${id}" data-code="${esc(code)}">×</button></span>`).join("");
      return `<div class="row"><span class="l">학과</span><div>${chips || '<span class="mute">(없음)</span>'}</div></div>` +
        `<div class="row"><input data-id="${id}" data-k="dq" placeholder="학과명·별칭·코드 검색" style="flex:1"></div><div class="dres" data-res="${id}"></div>` +
        `<div class="row"><span class="l">계열</span>` + Object.entries(FIELDS).map(([k, v]) =>
          `<label><input type="checkbox" data-id="${id}" data-arr="fields" data-v="${k}"${f.fields.includes(k) ? " checked" : ""}>${v}</label>`).join(" ") + "</div>";
    }
    case "gpa": case "percentile_score": case "credits": {
      let h = `<div class="row"><span class="l">최소</span>${inp(id, "min", f.min, 'type="number" step="0.01" min="0"')}`;
      if (c.type === "credits") h += ` 범위 ${sel(id, "scope", f.scope, { all: "전체 학점", graded_only: "성적 평가(Grade)만" })}`;
      h += "</div>" + termRows(c);
      return h + `<div class="row"><span class="l">예외</span>최종학년 ${inp(id, "fy", f.fy, 'type="number" step="0.01" min="0" title="final_year 기준값"')} 5년제 ${inp(id, "fiveY", f.fiveY, 'type="number" step="0.01" min="0" title="five_year 기준값"')}<span class="mute">기준값 (비우면 없음)</span></div>`;
    }
    case "income":
      return `<div class="row"><span class="l">기준</span>${sel(id, "basis", f.basis, { kosaf_bracket: "학자금 지원구간(구간)", median_income_pct: "기준중위소득(%)" })} 이하 ${inp(id, "max", f.max, 'type="number" min="0" step="any"')}</div>`;
    default:
      return `<textarea data-id="${id}" data-k="json" rows="6" placeholder='{"type":"special_status","any_of":["disabled"],"evidence":{"quote":"..."}}'>${esc(f.json)}</textarea>`;
  }
}
function evBlock(x) {
  const csv = S.cur && S.cur.source === "kosaf_csv";
  return `<div class="ev"><textarea data-id="${x.id}" data-k="evq" rows="2" placeholder="근거: 원문에서 드래그 → '근거로 넣기' (Ctrl+Enter)">${esc(x.ev.quote)}</textarea>` +
    (csv ? `<div class="row"><span class="l">컬럼</span>${inp(x.id, "evs", x.ev.source_field, 'placeholder="source_field(컬럼명)" style="flex:1"')}</div>` : "") + "</div>";
}
function errsFor(id) {
  const e = S.errors.filter((x) => x.owner === id);
  return e.length ? `<div class="err">${e.map((x) => esc(x.path.replace(/^\$\./, "") + ": " + x.message)).join("<br>")}</div>` : "";
}
function condCard(c, inner = false) {
  const a = S.activeId === c.id ? " active" : "";
  return `<div class="card${a}" data-card="${c.id}"><div class="card-h"><b>${esc(TYPES[c.type].label)}</b>` +
    `<button data-act="ins" data-id="${c.id}" title="선택한 원문을 근거로">근거로 넣기</button><button class="danger" data-act="del" data-id="${c.id}">삭제</button></div>` +
    cardBody(c) + evBlock(c) + errsFor(c.id) + "</div>";
}
function addButtons(types, into = "") {
  return types.map((t) => `<button data-act="add" data-type="${t}" data-into="${into}">+ ${esc(TYPES[t].label.split(" (")[0])}</button>`).join(" ");
}
function section(title, key, types, itemsHtml, noneKey) {
  const none = noneKey ? `<label><input type="checkbox" data-none="${noneKey}"${S.model.none.has(noneKey) ? " checked" : ""}> 원문에 없음</label>` : "";
  return `<div class="sec"><h3><span class="grow">${title}</span>${none}</h3><div class="body">${itemsHtml}<div class="row">${addButtons(types)}</div></div></div>`;
}
function anyOfCard(it) {
  const a = S.activeId === it.id ? " active" : "";
  const choices = ["grade_level", "completed_semesters", "department", "gpa", "percentile_score", "credits", "income", "raw"];
  const alts = it.alts.map((g, gi) => `<div class="alt"><div class="row"><b>대안 ${gi + 1}</b> (이 안의 조건은 모두 AND)` +
    `<button class="danger" data-act="del-alt" data-id="${it.id}" data-gi="${gi}">대안 삭제</button></div>` + g.map((c) => condCard(c, true)).join("") +
    `<div class="row"><select data-addsel="${it.id}:${gi}">` + choices.map((t) => `<option value="${t}">${esc(TYPES[t].label)}</option>`).join("") +
    `</select><button data-act="add-in" data-id="${it.id}" data-gi="${gi}">조건 추가</button></div></div>`).join("");
  return `<div class="card${a}" data-card="${it.id}"><div class="card-h"><b>또는 (any_of)</b><button data-act="ins" data-id="${it.id}">근거로 넣기</button>` +
    `<button class="danger" data-act="del" data-id="${it.id}">묶음 삭제</button></div>${alts}` +
    `<div class="row"><button data-act="add-alt" data-id="${it.id}">+ 대안 추가</button></div>` +
    `<div class="mute">묶음 근거: "또는/이거나" 표현이 있는 구절</div>${evBlock(it)}${errsFor(it.id)}</div>`;
}
function stepCard(s) {
  const a = S.activeId === s.id ? " active" : "";
  return `<div class="card${a}" data-card="${s.id}"><div class="card-h"><b>단계</b><button data-act="ins" data-id="${s.id}">근거로 넣기</button>` +
    `<button class="danger" data-act="del" data-id="${s.id}">삭제</button></div>` +
    `<div class="row"><span class="l">이름</span>${inp(s.id, "step", s.step, 'style="flex:1" placeholder="신청·접수 등"')}</div>` +
    `<div class="row"><span class="l">시작일</span>${inp(s.id, "start", s.start, 'type="date"')}</div>` +
    `<div class="row"><span class="l">마감</span>${inp(s.id, "endDate", s.endDate, 'type="date"')}${inp(s.id, "endTime", s.endTime, 'type="time" title="시각을 고르면 +09:00으로 저장"')}</div>` +
    `<div class="row"><label><input type="checkbox" data-id="${s.id}" data-k="dl"${s.dl ? " checked" : ""}> 마감 단계 (is_deadline)</label></div>` +
    evBlock(s) + errsFor(s.id) + "</div>";
}
function renderForm() {
  const box = $("#form");
  if (!S.cur) { box.innerHTML = ""; return; }
  const m = S.model;
  const top = m.items.filter((i) => i.kind === "cond");
  const bySec = (sec) => top.filter((c) => TYPES[c.type].sec === sec);
  const general = S.errors.filter((e) => !e.owner);
  let h = `<div class="sticky"><button class="primary" data-act="save"${S.readonly ? " disabled" : ""}>저장 (Ctrl+S)</button>` +
    `<button data-act="ins" data-id="">선택 구절을 근거로 (Ctrl+Enter)</button><span id="status"></span></div>`;
  h += `<div class="row" style="margin-top:8px"><b>공고 ${esc(S.cur.source)}/${esc(S.cur.source_id)}</b>${S.dirty ? '<span class="badge incomplete">저장 안 됨</span>' : ""}</div>`;
  if (S.msg) h += `<div class="${S.msg.cls}">${esc(S.msg.text)}${S.conflict ? ' <button data-act="reload">다시 불러오기</button>' : ""}</div>`;
  if (general.length) h += `<div class="errbox">${general.map((e) => esc(e.path + ": " + e.message)).join("<br>")}</div>`;
  h += `<div class="row"><span class="l">공고 유형</span><select data-model="notice_type">` +
    [["application", "신청 공고 (application)"], ["result", "선발 결과 (result)"], ["payment", "지급 안내 (payment)"], ["other", "기타 (other)"]]
      .map(([v, t]) => `<option value="${v}"${m.notice_type === v ? " selected" : ""}>${t}</option>`).join("") + "</select></div>";
  h += HELP;
  if (m.notice_type !== "application") {
    h += `<div class="warnbox">신청 공고가 아니라서 <b>표본 교체 대상</b>으로 저장됩니다. 조건·일정은 달지 않습니다.</div>`;
  } else {
    h += section("학년", "grade", ["grade_level", "completed_semesters"], bySec("grade").map((c) => condCard(c)).join(""), "grade");
    h += section("학과", "dept", ["department"], bySec("dept").map((c) => condCard(c)).join(""), "department");
    h += section("성적", "grades", ["gpa", "percentile_score", "credits"], bySec("grades").map((c) => condCard(c)).join(""), "grades");
    h += section("소득", "income", ["income"], bySec("income").map((c) => condCard(c)).join(""), "income");
    h += `<div class="sec"><h3><span class="grow">신청기간 (첫 단계 시작일 · 마감 단계 종료일)</span><label><input type="checkbox" data-none="schedule"${m.none.has("schedule") ? " checked" : ""}> 원문에 없음</label></h3><div class="body">` +
      m.steps.map(stepCard).join("") + `<div class="row"><button data-act="add-step">+ 단계</button></div></div></div>`;
    h += `<div class="sec"><h3><span class="grow">또는 (any_of) 묶음</span></h3><div class="body">` +
      m.items.filter((i) => i.kind === "anyof").map(anyOfCard).join("") + `<div class="row"><button data-act="add-anyof">+ 또는 묶음</button>` +
      `<span class="mute">"또는/이거나/중 하나"일 때만. 채점 대상 조건이 하나라도 들어가면 묶음 전체를 단다.</span></div></div></div>`;
    const raws = bySec("raw");
    h += `<div class="sec"><h3><span class="grow">기타 조건 (JSON, 채점 대상 아님)</span></h3><div class="body">${raws.map((c) => condCard(c)).join("")}<div class="row">${addButtons(["raw"])}</div></div></div>`;
  }
  h += `<div class="sec"><h3>메모</h3><div class="body"><textarea data-model="note" rows="3" placeholder="헷갈린 점 (labeling-guide §7에 옮길 것)">${esc(m.note)}</textarea></div></div>`;
  box.innerHTML = h;
  if (S.readonly) box.querySelectorAll("input, select, textarea, button:not([data-act=reload])").forEach((n) => { n.disabled = true; });
}

const HELP = `<details><summary>라벨 규칙 요약 (labeling-guide §4)</summary><ul>
<li>채점 필드 5개만: 학년 · 학과 · 성적 · 소득 · 신청기간. 필드마다 <b>조건을 달거나 "원문에 없음"</b>을 체크해야 완료.</li>
<li>근거는 원문에서 <b>그대로</b> 복사(요약·말줄임 금지), 그 조건을 말하는 최소 구절. 드래그 후 "근거로 넣기".</li>
<li>첨부파일에만 있는 조건·상식 추측은 달지 않는다. 본문이 "첨부파일 참고"뿐이면 모두 "원문에 없음".</li>
<li>기준학기: "직전학기"=prev, "직직전"=prev2, "2026학년도 1학기"처럼 못 박으면 specific, 전체학기=cumulative, 매 학기=each_regular.</li>
<li>예외: "15학점(최종학년 10학점)"처럼 <b>기준값만</b> 바뀌면 같은 조건의 overrides(최종학년/5년제). 학년 카드는 학년 목록, 이수학기 카드는 최소·최대. 다른 예외는 달지 않는다.</li>
<li>"또는 / 이거나 / 중 하나"일 때만 any_of. 쉼표·"및" 나열은 모두 AND(조건을 따로).</li>
<li>선발 순위·방식(성적순, 면접)은 조건이 아니다. 달지 않는다.</li>
<li>학과는 목록의 코드로. 계열만 말하면 계열 체크. 교외·CSV는 계열만. "…제한없음"은 학과 조건 없음.</li>
<li>소득: "N구간 이하"=학자금 지원구간, "기준중위소득 N%"=중위소득.</li>
<li>일정: 마감 단계에 is_deadline. 첫 단계 시작일 + 마감 종료일. 시각이 있으면 시각 입력(+09:00).</li>
<li>신청 공고가 아니면(결과·지급 안내) 유형만 바꿔 저장 — 표본 교체 대상.</li></ul></details>`;

// ---------- 동작 ----------
function setMsg(cls, text) { S.msg = text ? { cls, text } : null; }
function markDirty() { if (!S.dirty) { S.dirty = true; renderForm(); } }
function ownerMap() {
  const map = new Map();
  S.model.items.forEach((it, i) => map.set(`$.conditions[${i}]`, it.id));
  S.model.steps.forEach((s, i) => map.set(`$.schedule[${i}]`, s.id));
  return map;
}
function assignErrors(errs) {
  const map = ownerMap();
  S.errors = errs.map((e) => {
    const m = /^(\$\.(?:conditions|schedule)\[\d+\])/.exec(e.path);
    return { ...e, owner: m ? map.get(m[1]) : null };
  });
}

// 모든 요청은 상대 경로다 (프록시 하위 경로 /labeling-tool/ 아래에서도, 직접 127.0.0.1:8765/ 에서도 동작).
// pilot 모드는 요청마다 ?labeler=이름 으로 저장 폴더를 정한다.
function labelerName() { return $("#labeler").value.trim(); }
function withLabeler(path) {
  const n = labelerName();
  return n ? path + (path.includes("?") ? "&" : "?") + "labeler=" + encodeURIComponent(n) : path;
}
async function api(path, opts) {
  const r = await fetch(withLabeler(path), opts);
  return { status: r.status, body: await r.json() };
}
const NAME_RE = /^[0-9A-Za-z가-힣_-]{1,20}$/;
async function loadList() {
  if (S.cfg.mode === "pilot" && !NAME_RE.test(labelerName())) {
    S.notices = [];
    renderList();
    $("#list").innerHTML = '<div class="grp">상단에 라벨러 이름을 입력하세요 (한글·영문·숫자·-_ 1~20자)</div>';
    return;
  }
  const r = await api("api/notices");
  S.notices = r.status === 200 ? r.body : [];
  renderList();
}
function rememberName(n) {
  try {
    const names = JSON.parse(localStorage.getItem("labelers") || "[]").filter((x) => x !== n);
    names.unshift(n);
    localStorage.setItem("labelers", JSON.stringify(names.slice(0, 8)));
    localStorage.setItem("labeler", n);
  } catch (e) { /* 무시 */ }
}
function fillNameList() {
  try {
    const names = JSON.parse(localStorage.getItem("labelers") || "[]");
    $("#labelers").innerHTML = names.map((n) => `<option value="${esc(n)}">`).join("");
  } catch (e) { /* 무시 */ }
}
function resetView() {
  S.cur = null; S.model = null; S.text = ""; S.dirty = false; S.errors = []; S.msg = null; S.activeId = null;
  $("#text").textContent = "왼쪽에서 공고를 고르세요.";
  $("#form").innerHTML = "";
}
async function openNotice(source, source_id, force = false) {
  if (!force && S.dirty && !confirm("저장하지 않은 변경이 있습니다. 버리고 이동할까요?")) return;
  const { status, body } = await api(`api/notice/${encodeURIComponent(source)}/${encodeURIComponent(source_id)}`);
  if (status !== 200) return;
  S.cur = { source, source_id };
  S.text = body.text;
  S.model = body.label ? modelFromLabel(body.label) : emptyModel();
  if (S.cfg.mode !== "pilot" && body.label && body.label.labeler && !$("#labeler").value) $("#labeler").value = body.label.labeler;
  S.dirty = false; S.errors = []; S.activeId = null; S.selection = "";
  S.hash = body.label_hash ?? null; S.readonly = body.readonly || null; S.conflict = false;
  const missing = body.missing.map((k) => NONE_LABEL[k]).join(", ");
  if (S.readonly === "legacy") setMsg("warnbox", "기존 전체 스키마 라벨(label_version 없음)이라 읽기 전용입니다. 이 도구로 저장하면 다른 필드가 사라지므로 저장할 수 없습니다.");
  else if (S.readonly === "unreadable") setMsg("warnbox", "라벨 파일을 읽을 수 없어(깨진 JSON) 읽기 전용입니다. 파일을 직접 확인하세요.");
  else setMsg(body.status === "incomplete" ? "warnbox" : null, body.status === "incomplete" ? `미확정 필드: ${missing}` : "");
  renderList(); renderText(); renderForm();
  $("#center").scrollTop = 0;
}
function insertEvidence() {
  const id = S.activeId;
  if (!id || !findById(id)) { setMsg("warnbox", "근거를 넣을 조건을 먼저 클릭하세요."); renderForm(); return; }
  let q = S.selection.replace(/\s+/g, " ").trim();
  if (!q) { setMsg("warnbox", "원문에서 근거 구절을 드래그로 선택하세요."); renderForm(); return; }
  const x = findById(id);
  let field = "";
  if (S.cur.source === "kosaf_csv") {
    const re = quoteRegex(q), m = re && re.exec(S.text);
    if (m) {
      const ls = S.text.lastIndexOf("\n", m.index - 1) + 1;
      const pm = /^([^:\n]+): /.exec(S.text.slice(ls));
      if (pm) { field = pm[1]; if (q.startsWith(pm[0].trim() + " ") || q.startsWith(pm[0])) q = q.slice(pm[0].length).trim(); }
    }
  }
  x.ev.quote = q;
  if (field) x.ev.source_field = field;
  S.dirty = true; setMsg(null, "");
  renderForm(); renderText();
}
async function save() {
  if (!S.cur || S.readonly) return;
  const labeler = $("#labeler").value.trim();
  if (!labeler) { setMsg("errbox", "상단에 라벨러 이름을 입력하세요."); renderForm(); return; }
  if (S.cfg.mode === "pilot" && !NAME_RE.test(labeler)) { setMsg("errbox", "이름은 한글·영문·숫자·-_ 1~20자만 쓸 수 있습니다."); renderForm(); return; }
  rememberName(labeler);
  let L;
  try { L = buildLabel(); } catch (e) { setMsg("errbox", e.message); renderForm(); return; }
  const { status, body } = await api(`api/label/${encodeURIComponent(S.cur.source)}/${encodeURIComponent(S.cur.source_id)}`,
    { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ base_hash: S.hash, label: L }) });
  S.conflict = false;
  if (status === 200) {
    S.dirty = false; S.errors = []; S.hash = body.hash;
    const miss = body.missing.map((k) => NONE_LABEL[k]).join(", ");
    setMsg(body.status === "complete" ? "okbox" : body.status === "excluded" ? "warnbox" : "warnbox",
      body.status === "complete" ? "저장됨 — 완료" : body.status === "excluded" ? "저장됨 — 제외(표본 교체 대상)" : `저장됨 — 진행 중 (미확정: ${miss})`);
    await loadList();
  } else if (status === 409) {
    S.conflict = true;
    $("#right").scrollTop = 0;
    setMsg("errbox", "다른 곳에서 저장됨 — 다시 불러오기 (지금 입력은 저장되지 않았다. 다시 불러오면 화면의 변경이 사라진다)");
  } else {
    assignErrors(body.errors || [{ path: "$", message: "저장 실패 " + status }]);
    setMsg("errbox", `저장하지 못했습니다 (오류 ${S.errors.length}건). 항목 옆 빨간 글씨를 확인하세요.`);
  }
  renderForm(); renderText();
}

// ---------- 이벤트 ----------
document.addEventListener("DOMContentLoaded", async () => {
  try { const v = localStorage.getItem("labeler"); if (v) $("#labeler").value = v; } catch (e) { /* 무시 */ }
  fillNameList();
  S.cfg = (await api("api/config")).body;
  if (S.cfg.labeler) $("#labeler").value = S.cfg.labeler;
  const badge = $("#modebadge");
  badge.className = "mbadge " + (S.cfg.mode === "pilot" ? "pilot" : "final");
  badge.textContent = S.cfg.mode === "pilot" ? "시범 모드 — 다른 사람 라벨은 보이지 않습니다" : "본 라벨링 — 공용 폴더";
  $("#outdir").textContent = "저장: " + S.cfg.out;
  if (S.cfg.mode === "final" && S.cfg.shared_out) { const b = $("#banner"); b.hidden = false; b.textContent = "공용 폴더(eval/goldset)에 저장됩니다 — 시범은 서버를 --mode pilot 으로 띄우세요"; }
  S.deps = (await api("api/departments")).body;
  S.depMap = Object.fromEntries(S.deps.map((d) => [d.code, d]));
  await loadList();
});
$("#labeler").addEventListener("change", async () => {
  const n = labelerName();
  if (S.cfg.mode === "pilot") {
    if (S.dirty && !confirm("저장하지 않은 변경이 있습니다. 버리고 이름을 바꿀까요?")) return;
    resetView();
    if (NAME_RE.test(n)) { rememberName(n); fillNameList(); }
    await loadList();
  } else if (n) { rememberName(n); fillNameList(); }
});
$("#q").addEventListener("input", renderList);
$("#sf").addEventListener("change", renderList);
$("#list").addEventListener("click", (e) => {
  const it = e.target.closest(".item");
  if (it) openNotice(it.dataset.s, it.dataset.i);
});
function captureSelection() {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed) return;
  const box = $("#text");
  if (box.contains(sel.anchorNode) && box.contains(sel.focusNode)) S.selection = sel.toString();
}
$("#text").addEventListener("mouseup", captureSelection);
$("#text").addEventListener("keyup", captureSelection);

const form = $("#form");
form.addEventListener("focusin", setActive);
form.addEventListener("click", (e) => {
  setActive(e);
  const b = e.target.closest("[data-act]");
  if (!b) return;
  const act = b.dataset.act, id = b.dataset.id;
  const m = S.model;
  if (act === "save") return save();
  if (act === "reload") { S.dirty = false; return openNotice(S.cur.source, S.cur.source_id, true); }
  if (act === "ins") { if (id) S.activeId = id; return insertEvidence(); }
  if (act === "del") { removeById(id); if (S.activeId === id) S.activeId = null; }
  else if (act === "add") { const c = newCond(b.dataset.type); m.items.push(c); S.activeId = c.id; }
  else if (act === "add-step") { const s = { id: uid(), step: m.steps.length ? "" : "신청", start: "", endDate: "", endTime: "", dl: !m.steps.length, ev: { quote: "", source_field: "" } }; m.steps.push(s); S.activeId = s.id; }
  else if (act === "add-anyof") { const it = { id: uid(), kind: "anyof", alts: [[], []], ev: { quote: "", source_field: "" } }; m.items.push(it); S.activeId = it.id; }
  else if (act === "add-alt") findById(id).alts.push([]);
  else if (act === "del-alt") findById(id).alts.splice(Number(b.dataset.gi), 1);
  else if (act === "add-in") {
    const it = findById(id), type = form.querySelector(`[data-addsel="${id}:${b.dataset.gi}"]`).value;
    const c = newCond(type); it.alts[Number(b.dataset.gi)].push(c); S.activeId = c.id;
  } else if (act === "dept-add") { const c = findById(id); if (!c.f.include.includes(b.dataset.code)) c.f.include.push(b.dataset.code); }
  else if (act === "dept-del") { const c = findById(id); c.f.include = c.f.include.filter((x) => x !== b.dataset.code); }
  S.dirty = true; S.msg = S.msg && S.msg.cls === "okbox" ? null : S.msg;
  renderForm(); renderText();
});
function setActive(e) {
  const card = e.target.closest && e.target.closest("[data-card]");
  if (!card) return;
  // 가장 안쪽 카드가 현재 조건
  if (S.activeId !== card.dataset.card) {
    S.activeId = card.dataset.card;
    document.querySelectorAll("#form .card.active").forEach((n) => n.classList.remove("active"));
    card.classList.add("active");
    renderText();
  }
}
function onField(e) {
  const t = e.target;
  if (t.dataset.none) {
    const s = S.model.none; if (t.checked) s.add(t.dataset.none); else s.delete(t.dataset.none);
    return markDirtyRender();
  }
  if (t.dataset.model) {
    S.model[t.dataset.model] = t.value;
    S.dirty = true;
    if (t.dataset.model === "notice_type") renderForm(); else markBadge();
    return;
  }
  const id = t.dataset.id, k = t.dataset.k;
  if (!id) return;
  const x = findById(id);
  if (!x) return;
  if (t.dataset.arr) {
    const arr = x.f[t.dataset.arr], v = t.dataset.arr === "values" || t.dataset.arr.startsWith("ov") ? Number(t.dataset.v) : t.dataset.v;
    const i = arr.indexOf(v); if (t.checked && i < 0) arr.push(v); if (!t.checked && i >= 0) arr.splice(i, 1);
    return markBadge();
  }
  if (k === "dq") return deptSearch(x, t);
  const val = t.type === "checkbox" ? t.checked : t.value;
  if (k === "evq") x.ev.quote = val;
  else if (k === "evs") x.ev.source_field = val;
  else if (x.f && k in x.f) x.f[k] = val;
  else x[k] = val;
  // evq는 폼을 다시 그리지 않는다: 다시 그리면 입력란을 떠나며 누른 버튼(저장·추가)이 사라져 클릭이 무시된다
  if (e.type === "change" && k === "evq") { markBadge(); renderText(); return; }
  if (e.type === "change" && k === "term") { S.dirty = true; renderForm(); renderText(); return; }
  markBadge();
}
function markDirtyRender() { S.dirty = true; renderForm(); }
function markBadge() { if (!S.dirty) { S.dirty = true; const h = form.querySelector(".row b"); if (h && !form.querySelector(".badge.incomplete")) h.insertAdjacentHTML("afterend", '<span class="badge incomplete">저장 안 됨</span>'); } }
form.addEventListener("input", onField);
form.addEventListener("change", onField);
function deptSearch(c, input) {
  const q = input.value.replace(/\s+/g, "").toLowerCase();
  const box = form.querySelector(`[data-res="${c.id}"]`);
  if (!q) { box.innerHTML = ""; return; }
  const hits = S.deps.filter((d) => [d.name, d.code, ...d.aliases].some((n) => n.replace(/\s+/g, "").toLowerCase().includes(q))).slice(0, 12);
  box.innerHTML = hits.map((d) => `<div data-act="dept-add" data-id="${c.id}" data-code="${esc(d.code)}">${esc(d.name)} <span class="mute">${esc(d.college)} · ${esc(d.code)}</span></div>`).join("");
}
window.addEventListener("beforeunload", (e) => { if (S.dirty) { e.preventDefault(); e.returnValue = ""; } });
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") { e.preventDefault(); save(); }
  else if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); insertEvidence(); }
});
