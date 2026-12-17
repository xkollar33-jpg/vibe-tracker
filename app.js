const tg = window.Telegram?.WebApp;
if (tg) {
  tg.ready(); tg.expand();
  tg.setHeaderColor?.("#0a0a0c");
  tg.setBackgroundColor?.("#0a0a0c");
}
const initData = tg?.initData || "";

let viewingDate = null;   // null = сегодня; строка YYYY-MM-DD — выбранный день
let todayIso = null;      // текущая дата по серверу (обновляется из API)
let calMonth = null;      // YYYY-MM для открытого календаря

function haptic(type = "light") {
  try {
    if (type === "success") tg?.HapticFeedback?.notificationOccurred?.("success");
    else if (type === "error") tg?.HapticFeedback?.notificationOccurred?.("error");
    else tg?.HapticFeedback?.impactOccurred?.("light");
  } catch {}
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function api(path, method = "GET", body = null) {
  const opts = {
    method,
    headers: { "X-Telegram-Init-Data": initData, "Content-Type": "application/json" },
  };
  if (body) opts.body = JSON.stringify(body);
  const resp = await fetch(`/api${path}`, opts);
  if (!resp.ok) {
    const txt = await resp.text();
    let msg = `HTTP ${resp.status}`;
    try { msg = JSON.parse(txt).error || msg; } catch {}
    throw new Error(msg);
  }
  return resp.json();
}

function photoUrl(fileId) {
  return `/api/photo/${encodeURIComponent(fileId)}?initData=${encodeURIComponent(initData)}`;
}

function toast(msg, isError = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
  haptic(isError ? "error" : "success");
}

function animateNumber(el, target) {
  const start = parseFloat(el.textContent) || 0;
  if (start === target) return;
  const t0 = performance.now();
  const diff = target - start;
  function frame(now) {
    const p = Math.min(1, (now - t0) / 320);
    const eased = 1 - Math.pow(1 - p, 3);
    el.textContent = Math.round(start + diff * eased);
    if (p < 1) requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
}

/* ===== ДАТЫ ===== */
function addDays(iso, delta) {
  const d = new Date(iso + "T12:00:00");
  d.setDate(d.getDate() + delta);
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${dd}`;
}

function fmtHuman(iso) {
  const d = new Date(iso + "T12:00:00");
  return d.toLocaleDateString("ru-RU", { day: "2-digit", month: "long" });
}

function updateDateUI() {
  const today = todayIso || new Date().toISOString().slice(0, 10);
  const cur = viewingDate || today;

  // Заголовок в шапке
  const hdr = document.getElementById("header-date");
  if (cur === today) {
    hdr.textContent = new Date().toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
  } else {
    const d = new Date(cur + "T12:00:00");
    hdr.textContent = d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
  }

  // Метка в навигации
  const label = document.getElementById("date-label");
  if (cur === today) {
    label.innerHTML = `Сегодня`;
  } else {
    const yest = addDays(today, -1);
    if (cur === yest) {
      label.innerHTML = `Вчера <span class="sub">${fmtHuman(cur)}</span>`;
    } else {
      label.innerHTML = `${fmtHuman(cur)}`;
    }
  }

  const nextBtn = document.getElementById("date-next");
  if (cur >= today) nextBtn.disabled = true;
  else nextBtn.disabled = false;

  // Баннер прошлого дня
  const banner = document.getElementById("past-banner");
  const bannerText = document.getElementById("past-banner-text");
  if (cur === today) {
    banner.classList.add("hidden");
  } else {
    banner.classList.remove("hidden");
    bannerText.textContent = `Просмотр за ${fmtHuman(cur)} — только чтение`;
  }

  // Скрываем блоки добавления для прошлого
  const isToday = cur === today;
  document.getElementById("food-add-card").classList.toggle("hidden", !isToday);
  document.getElementById("photo-add-block").classList.toggle("hidden", !isToday);
}

function setViewingDate(iso) {
  const today = todayIso || new Date().toISOString().slice(0, 10);
  viewingDate = (iso === today) ? null : iso;
  updateDateUI();
  loadMeals();
  loadPhotos();
}

function goToday() {
  viewingDate = null;
  updateDateUI();
  loadMeals();
  loadPhotos();
}

/* ===== ЕДА ===== */
function updateStreakPill(streak) {
  const pill = document.getElementById("streak-pill");
  const val = document.getElementById("streak-val");
  if (!pill || !val) return;
  if (streak > 0) {
    val.textContent = streak;
    pill.classList.remove("hidden");
  } else {
    pill.classList.add("hidden");
  }
}

async function updateCopyYesterdayBtn() {
  const btn = document.getElementById("copy-yesterday-btn");
  if (!btn) return;
  if (viewingDate) {
    btn.classList.add("hidden");
    return;
  }
  const today = todayIso || new Date().toISOString().slice(0, 10);
  const yesterday = addDays(today, -1);
  try {
    const data = await api(`/meals?date=${encodeURIComponent(yesterday)}`);
    btn.classList.toggle("hidden", !(data.meals && data.meals.length));
  } catch {
    btn.classList.add("hidden");
  }
}

async function copyYesterday() {
  const btn = document.getElementById("copy-yesterday-btn");
  btn.disabled = true;
  haptic();
  try {
    const data = await api("/meals/copy-yesterday", "POST");
    applyMealsPayload(data);
    toast("Скопировано из вчера");
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

function applyMealsPayload(data) {
  animateNumber(document.getElementById("kcal-val"), Math.round(data.total_kcal));
  document.getElementById("kcal-target").textContent = data.target_kcal;
  document.getElementById("kcal-left").textContent =
    Math.max(0, Math.round(data.target_kcal - data.total_kcal));
  const kcalPct = Math.min(100, (data.total_kcal / data.target_kcal) * 100);
  document.getElementById("kcal-bar").style.width = kcalPct + "%";
  document.getElementById("kcal-pct").textContent = Math.round(kcalPct) + "%";

  animateNumber(document.getElementById("protein-val"), Math.round(data.total_protein));
  document.getElementById("protein-target").textContent = data.target_protein;
  document.getElementById("protein-left").textContent =
    Math.max(0, Math.round(data.target_protein - data.total_protein));
  const protPct = Math.min(100, (data.total_protein / data.target_protein) * 100);
  document.getElementById("protein-bar").style.width = protPct + "%";
  document.getElementById("protein-pct").textContent = Math.round(protPct) + "%";

  updateStreakPill(data.streak || 0);

  document.getElementById("meals-count").textContent = data.meals.length;
  const list = document.getElementById("meals-list");
  const dateQ = viewingDate ? `?date=${encodeURIComponent(viewingDate)}` : "";

  if (!data.meals.length) {
    list.innerHTML = '<div class="empty">Добавь первый приём пищи</div>';
  } else {
    list.innerHTML = data.meals.map((m, i) => `
      <div class="row-item">
        <div class="row-main">
          <div class="row-title truncate">${escapeHtml(m.name)}</div>
          <div class="row-sub">
            ${Math.round(m.kcal)} ккал · Б ${m.protein} · Ж ${m.fat} · У ${m.carbs}${m.time ? " · " + escapeHtml(m.time) : ""}
          </div>
        </div>
        <button class="icon-btn" data-idx="${i}" data-date="${dateQ}">✕</button>
      </div>
    `).join("");
    list.querySelectorAll(".icon-btn").forEach((btn) => {
      btn.onclick = async () => {
        haptic();
        try {
          await api(`/meals/${btn.dataset.idx}${btn.dataset.date}`, "DELETE");
          await loadMeals();
        } catch (e) { toast(e.message, true); }
      };
    });
  }

  updateCopyYesterdayBtn();
}

async function loadMeals() {
  try {
    const q = viewingDate ? `?date=${encodeURIComponent(viewingDate)}` : "";
    const data = await api("/meals" + q);

    if (data.today && !todayIso) {
      todayIso = data.today;
      updateDateUI();
    }

    applyMealsPayload(data);
  } catch (e) {
    document.getElementById("meals-list").innerHTML =
      `<div class="empty">Ошибка: ${escapeHtml(e.message)}</div>`;
  }
}

document.getElementById("food-submit").onclick = async () => {
  const input = document.getElementById("food-input");
  const text = input.value.trim();
  if (!text) return;
  const btn = document.getElementById("food-submit");
  const label = btn.querySelector(".btn-label");
  btn.disabled = true;
  label.textContent = "Распознаю…";
  haptic();
  try {
    await api("/meals", "POST", { text });
    input.value = "";
    await loadMeals();
    toast("Добавлено");
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; label.textContent = "Добавить"; }
};

document.getElementById("copy-yesterday-btn").onclick = copyYesterday;

/* ===== ФОТО ===== */
async function loadPhotos() {
  try {
    const q = viewingDate ? `?date=${encodeURIComponent(viewingDate)}` : "";
    const data = await api("/photos" + q);
    const list = document.getElementById("photos-list");
    document.getElementById("photos-count").textContent = data.photos.length;

    if (!data.photos.length) {
      list.innerHTML = '<div class="empty w-full">Отправь фото боту или сними здесь</div>';
      return;
    }
    list.innerHTML = data.photos.map((p) => `
      <div class="photo-wrap">
        <img class="photo-thumb" src="${photoUrl(p.file_id)}" alt="${escapeHtml(p.caption || "")}" loading="lazy" />
        <button class="photo-retry-btn only-today" data-file-id="${p.file_id}" title="Уточнить">✎</button>
      </div>
    `).join("");
    list.querySelectorAll(".photo-thumb").forEach((img) => {
      img.onclick = () => openLightbox(img.src);
    });
    list.querySelectorAll(".photo-retry-btn").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        retryPhoto(btn.dataset.fileId);
      };
    });
    if (viewingDate) {
      list.querySelectorAll(".photo-retry-btn").forEach((b) => b.classList.add("hidden"));
    }
  } catch (e) { console.error(e); }
}

async function retryPhoto(fileId) {
  const hintInput = document.getElementById("photo-hint");
  const currentHint = hintInput ? hintInput.value.trim() : "";
  const hint = window.prompt("Что на фото? Уточни (вес, блюда):", currentHint || "");
  if (hint === null) return;
  const clean = hint.trim();
  if (!clean) { toast("Напиши описание", true); return; }

  haptic();
  try {
    const body = { file_id: fileId, hint: clean };
    if (viewingDate) body.date = viewingDate;
    const data = await api("/photo-retry", "POST", body);
    if (hintInput) hintInput.value = "";
    await loadMeals();
    await loadPhotos();
    const names = (data.items || []).map((i) => i.name).join(", ");
    toast("Распознано: " + names);
  } catch (e) {
    toast(e.message, true);
  }
}

function openLightbox(src) {
  document.getElementById("lightbox-img").src = src;
  document.getElementById("lightbox").classList.remove("hidden");
  haptic();
}
document.getElementById("lightbox-close").onclick = () =>
  document.getElementById("lightbox").classList.add("hidden");
document.getElementById("lightbox").onclick = (e) => {
  if (e.target.id === "lightbox") document.getElementById("lightbox").classList.add("hidden");
};

async function compressImage(file, maxSize = 1600, quality = 0.82) {
  let sourceBlob = file;
  const isHeic =
    /heic|heif/i.test(file.type || "") ||
    /\.(heic|heif)$/i.test(file.name || "");

  if (isHeic && typeof window.heic2any === "function") {
    try {
      const res = await window.heic2any({ blob: file, toType: "image/jpeg", quality: 0.9 });
      sourceBlob = Array.isArray(res) ? res[0] : res;
    } catch (e) {
      console.error("heic2any failed:", e);
      throw new Error("Не удалось конвертировать HEIC");
    }
  }

  try {
    const img = await new Promise((res, rej) => {
      const i = new Image();
      i.onload = () => res(i);
      i.onerror = rej;
      i.src = URL.createObjectURL(sourceBlob);
    });

    const scale = Math.min(1, maxSize / Math.max(img.width, img.height));
    let w = Math.round(img.width * scale);
    let h = Math.round(img.height * scale);
    const ratio = Math.max(w, h) / Math.min(w, h);
    if (ratio > 10) {
      if (w > h) h = Math.round(w / 10);
      else w = Math.round(h / 10);
    }

    const canvas = document.createElement("canvas");
    canvas.width = w; canvas.height = h;
    canvas.getContext("2d").drawImage(img, 0, 0, w, h);

    const blob = await new Promise((res) =>
      canvas.toBlob((b) => res(b), "image/jpeg", quality)
    );
    if (!blob) throw new Error("Не удалось сжать изображение");
    return blob;
  } catch (e) {
    console.error("Image decode failed:", e);
    if (isHeic) throw new Error("HEIC не поддерживается на этом устройстве");
    return file;
  }
}

document.getElementById("photo-add-btn").onclick = () =>
  document.getElementById("photo-upload").click();

document.getElementById("photo-upload").onchange = async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  haptic();

  const btn = document.getElementById("photo-add-btn");
  const hintInput = document.getElementById("photo-hint");
  const originalText = btn.textContent;
  const hint = hintInput ? hintInput.value.trim() : "";

  btn.disabled = true;
  btn.textContent = "Распознаю…";

  try {
    const blob = await compressImage(file);
    const fd = new FormData();
    fd.append("file", blob, "food.jpg");
    fd.append("hint", hint);

    const resp = await fetch("/api/photo-upload", {
      method: "POST",
      headers: { "X-Telegram-Init-Data": initData },
      body: fd,
    });
    const txt = await resp.text();
    let data = {};
    try { data = JSON.parse(txt); } catch {}
    if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);

    e.target.value = "";

    if (data.recognized) {
      if (hintInput) hintInput.value = "";
      await loadMeals();
      await loadPhotos();
      const names = (data.items || []).map((i) => i.name).join(", ");
      toast("Распознано: " + names);
    } else {
      await loadPhotos();
      toast(data.error || "Фото сохранено, но ИИ не понял. Нажми ✎ на фото и уточни", true);
    }
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = originalText;
  }
};

/* ===== КАЛЕНДАРЬ ===== */
function monthHuman(ym) {
  const [y, m] = ym.split("-").map(Number);
  const d = new Date(y, m - 1, 1);
  return d.toLocaleDateString("ru-RU", { month: "long", year: "numeric" });
}

async function openCalendar() {
  const base = viewingDate || todayIso || new Date().toISOString().slice(0, 10);
  calMonth = base.slice(0, 7);
  document.getElementById("calendar-modal").classList.remove("hidden");
  haptic();
  await renderCalendar();
}

async function renderCalendar() {
  try {
    const data = await api(`/calendar?month=${encodeURIComponent(calMonth)}`);
    if (data.today && !todayIso) todayIso = data.today;

    document.getElementById("cal-month").textContent = monthHuman(calMonth);

    const [y, m] = calMonth.split("-").map(Number);
    const first = new Date(y, m - 1, 1);
    const last = new Date(y, m, 0);
    const startWeekday = (first.getDay() + 6) % 7; // Пн=0
    const daysInMonth = last.getDate();

    const grid = document.getElementById("cal-grid");
    const cells = [];

    for (let i = 0; i < startWeekday; i++) {
      cells.push('<div class="cal-cell empty"></div>');
    }
    const today = todayIso || new Date().toISOString().slice(0, 10);
    const selected = viewingDate || today;

    for (let day = 1; day <= daysInMonth; day++) {
      const iso = `${y}-${String(m).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
      const info = data.days?.[iso] || {};
      const isFuture = iso > today;
      const isToday = iso === today;
      const isSelected = iso === selected;

      let cls = "cal-cell";
      if (isFuture) cls += " future";
      if (isToday) cls += " today";
      if (isSelected) cls += " selected";

      const kcal = info.kcal || 0;
      const protein = info.protein || 0;
      const hasData = kcal > 0 || info.weight || info.workouts || info.photos;

      if (kcal >= data.target_kcal * 0.95 && protein >= data.target_protein * 0.95) {
        cls += " done";
      } else if (hasData) {
        cls += " partial";
      }

      const dot = (kcal > 0 || info.weight || info.workouts) ? '<span class="dot"></span>' : "";

      cells.push(`<div class="${cls}" data-date="${iso}">${day}${dot}</div>`);
    }
    grid.innerHTML = cells.join("");

    grid.querySelectorAll(".cal-cell[data-date]").forEach((el) => {
      el.onclick = () => {
        const iso = el.dataset.date;
        document.getElementById("calendar-modal").classList.add("hidden");
        setViewingDate(iso);
      };
    });

    const nextBtn = document.getElementById("cal-next");
    const curMonth = today.slice(0, 7);
    if (calMonth >= curMonth) nextBtn.disabled = true;
    else nextBtn.disabled = false;
  } catch (e) {
    toast("Календарь: " + e.message, true);
  }
}

document.getElementById("date-calendar").onclick = openCalendar;
document.getElementById("cal-close").onclick = () =>
  document.getElementById("calendar-modal").classList.add("hidden");
document.getElementById("calendar-modal").onclick = (e) => {
  if (e.target.id === "calendar-modal")
    document.getElementById("calendar-modal").classList.add("hidden");
};
document.getElementById("cal-prev").onclick = async () => {
  const [y, m] = calMonth.split("-").map(Number);
  const d = new Date(y, m - 2, 1);
  calMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
  await renderCalendar();
};
document.getElementById("cal-next").onclick = async () => {
  const [y, m] = calMonth.split("-").map(Number);
  const d = new Date(y, m, 1);
  calMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
  await renderCalendar();
};

/* ===== КНОПКИ ДАТ ===== */
document.getElementById("date-prev").onclick = () => {
  haptic();
  const cur = viewingDate || todayIso || new Date().toISOString().slice(0, 10);
  setViewingDate(addDays(cur, -1));
};
document.getElementById("date-next").onclick = () => {
  haptic();
  const cur = viewingDate || todayIso || new Date().toISOString().slice(0, 10);
  const today = todayIso || new Date().toISOString().slice(0, 10);
  const next = addDays(cur, 1);
  if (next > today) return;
  setViewingDate(next);
};
document.getElementById("date-label").onclick = goToday;
document.getElementById("past-banner-today").onclick = goToday;

/* ===== ВАЙБКОД ===== */
async function loadTasks() {
  try {
    const data = await api("/tasks");
    const list = document.getElementById("tasks-list");
    const active = data.tasks.filter((t) => !t.done);
    document.getElementById("tasks-count").textContent = active.length;
    if (!active.length) {
      list.innerHTML = '<div class="empty">Всё чисто</div>';
      return;
    }
    list.innerHTML = active.map((t) => `
      <div class="row-item">
        <span class="type-dot type-${t.type}"></span>
        <span class="row-main row-title truncate">${escapeHtml(t.title)}</span>
        <button class="check-btn" data-id="${t.id}">✓</button>
      </div>
    `).join("");
    list.querySelectorAll(".check-btn").forEach((btn) => {
      btn.onclick = async () => {
        haptic("success");
        try {
          await api(`/tasks/${btn.dataset.id}/toggle`, "POST");
          await loadTasks();
        } catch (e) { toast(e.message, true); }
      };
    });
  } catch (e) {
    document.getElementById("tasks-list").innerHTML =
      `<div class="empty">Ошибка: ${escapeHtml(e.message)}</div>`;
  }
}

document.getElementById("task-submit").onclick = async () => {
  const input = document.getElementById("task-input");
  const title = input.value.trim();
  if (!title) return;
  haptic();
  try {
    await api("/tasks", "POST", {
      title,
      type: document.getElementById("task-type").value,
    });
    input.value = "";
    await loadTasks();
  } catch (e) { toast(e.message, true); }
};

/* ===== ВЕС ===== */
async function loadWeights() {
  try {
    const data = await api("/weight");
    const list = document.getElementById("weights-list");
    const trendEl = document.getElementById("weight-trend");
    if (!data.weights.length) {
      list.innerHTML = '<div class="text-[11px] text-zinc-600">Нет записей</div>';
      trendEl.textContent = "";
      return;
    }
    const sorted = [...data.weights].sort((a, b) => a.date.localeCompare(b.date));
    const last = sorted[sorted.length - 1];
    const prev = sorted[sorted.length - 2];
    if (prev) {
      const diff = (last.kg - prev.kg).toFixed(1);
      trendEl.textContent = `${diff > 0 ? "▲" : "▼"} ${Math.abs(diff)} кг`;
    } else { trendEl.textContent = ""; }
    list.innerHTML = data.weights.slice().reverse().map((w) => `
      <span class="weight-chip">${escapeHtml(w.date)} <b>${w.kg}</b> кг</span>
    `).join("");
  } catch (e) { console.error(e); }
}

document.getElementById("weight-submit").onclick = async () => {
  const input = document.getElementById("weight-input");
  const val = parseFloat(input.value);
  if (!val || val <= 0) return;
  haptic();
  try {
    await api("/weight", "POST", { kg: val });
    input.value = "";
    await loadWeights();
    toast("Сохранено");
  } catch (e) { toast(e.message, true); }
};

/* ===== ТРЕНИРОВКИ ===== */
async function loadWorkouts() {
  try {
    const data = await api("/workouts");
    const list = document.getElementById("workouts-list");
    if (!data.workouts.length) {
      list.innerHTML = '<div class="empty">Пока нет тренировок</div>';
      return;
    }
    list.innerHTML = data.workouts.slice().reverse().map((w) => {
      const d = new Date(w.date);
      const dateStr = isNaN(d)
        ? escapeHtml(w.date)
        : d.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
      const dur = w.duration_min ? ` · ${w.duration_min} мин` : "";
      return `
        <div class="row-item">
          <div class="row-main">
            <div class="row-title">${escapeHtml(w.note)}</div>
            <div class="row-sub">${dateStr}${dur}</div>
          </div>
        </div>
      `;
    }).join("");
  } catch (e) {
    document.getElementById("workouts-list").innerHTML =
      `<div class="empty">Ошибка: ${escapeHtml(e.message)}</div>`;
  }
}

document.getElementById("workout-submit").onclick = async () => {
  const input = document.getElementById("workout-input");
  const durInput = document.getElementById("workout-duration");
  const note = input.value.trim();
  if (!note) return;
  haptic();
  try {
    await api("/workouts", "POST", {
      note,
      duration_min: durInput.value ? parseInt(durInput.value) : 0,
    });
    input.value = "";
    durInput.value = "";
    await loadWorkouts();
    toast("Записано");
  } catch (e) { toast(e.message, true); }
};

/* ===== ВКЛАДКИ ===== */
document.querySelectorAll(".seg-btn").forEach((btn) => {
  btn.onclick = () => {
    haptic();
    document.querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-content").forEach((c) => c.classList.add("hidden"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.remove("hidden");
  };
});

/* ===== INIT ===== */
(async function init() {
  try {
    // Загрузим "сегодня" из API, чтобы синхронизировать дату с сервером (МСК)
    const data = await api("/meals");
    if (data.today) todayIso = data.today;
    updateDateUI();
    // Уже получили данные — отрисуем из них
    applyMealsPayload(data);
  } catch (e) {
    updateDateUI();
    loadMeals();
  }
  loadPhotos();
  loadTasks();
  loadWeights();
  loadWorkouts();
})();
