"use strict";
(() => {
  const tg = window.Telegram?.WebApp;
  const $ = id => document.getElementById(id);
  const numeric = value => typeof value === "number" && Number.isFinite(value);
  const fmt = (value, digits = 0) => numeric(value) ? value.toLocaleString("ru-RU", {maximumFractionDigits: digits}) : "—";
  const day = value => value ? value.split("-").reverse().join(".") : "—";
  const short = value => day(value).slice(0, 5);
  const prefix = location.pathname.startsWith("/foodbot/") ? "/foodbot" : "";
  const tabs = ["nutrition", "weight", "agent"];
  const notifyFields = ["meal", "weight", "weekly", "monthly", "walk"];
  const initialTab = {week: "nutrition", month: "nutrition", settings: "agent", reports: "agent"}[location.hash.slice(1)] || location.hash.slice(1);
  let lastTab;
  try { lastTab = sessionStorage.getItem("merka-tab"); } catch {}
  let selectedTab = tabs.includes(initialTab) ? initialTab : tabs.includes(lastTab) ? lastTab : "nutrition";
  function feedback(success = false) {
    if (reducedMotion.matches || !tg?.isVersionAtLeast?.("6.1")) return;
    try { if (success) tg.HapticFeedback?.notificationOccurred("success"); else tg.HapticFeedback?.selectionChanged(); } catch {}
  }
  let selectedPeriod = location.hash === "#month" ? 30 : 7;
  let selectedDay = null, current = null, loading = false, saving = false, settingsSnapshot = null;
  let selectedWeightDay = null, showAllWeights = false, lifetime = false, historyRequest = 0;
  let refreshTimer = null, reloadRequested = false;
  const themes = ["ios-light", "calm-dark", "eco-sage", "telegram"];
  let currentTheme = "ios-light", themeSaving = false, themeRevision = 0;
  const clean = value => String(value).replace(/[\u{1F000}-\u{1FFFF}\u2600-\u27bf\ufe0f\u200d]/gu, "");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const chartSignatures = new Map(), valueAnimations = new WeakMap();

  function text(id, value) { $(id).textContent = clean(value); }
  function valueText(id, value) {
    const node = $(id), next = clean(value);
    if (node.textContent === next) return;
    valueAnimations.get(node)?.cancel(); node.textContent = next;
    if (!reducedMotion.matches && node.animate) valueAnimations.set(node, node.animate(
      [{opacity: .45, transform: "translateY(3px)"}, {opacity: 1, transform: "translateY(0)"}],
      {duration: 180, easing: "cubic-bezier(.2,.7,.2,1)"}));
  }
  function theme(value = currentTheme) {
    currentTheme = themes.includes(value) ? value : "ios-light";
    const resolved = currentTheme === "telegram" ? (tg?.colorScheme === "dark" ? "calm-dark" : "ios-light") : currentTheme;
    document.documentElement.dataset.theme = resolved;
    document.querySelector('meta[name="color-scheme"]').content = resolved === "calm-dark" ? "dark" : "light";
    $("theme-toggle").value = currentTheme;
    const background = getComputedStyle(document.documentElement).getPropertyValue("--bg-page").trim();
    for (const [method, version] of [["setHeaderColor", "6.9"], ["setBackgroundColor", "6.1"], ["setBottomBarColor", "7.10"]]) {
      if (typeof tg?.[method] !== "function" || (typeof tg.isVersionAtLeast === "function" && !tg.isVersionAtLeast(version))) continue;
      try { tg[method](background); } catch { /* Older Telegram clients may expose unsupported setters. */ }
    }
  }
  function themeAvailability() { $("theme-toggle").disabled = themeSaving || saving || !current; }
  async function changeTheme() {
    if (themeSaving || saving || !current) return;
    const previous = currentTheme, next = $("theme-toggle").value;
    const revision = ++themeRevision;
    themeSaving = true; theme(next); themeAvailability();
    try {
      const settings = await request("/api/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({theme: next})});
      if (revision === themeRevision && current) { current.settings.theme = settings.theme; theme(settings.theme); }
    } catch (error) {
      if (revision === themeRevision) { theme(previous); if (current) current.settings.theme = previous; }
      if (error.status === 401) authFailure();
      else text("settings-notice", "Не удалось сохранить тему. " + error.message);
    } finally { themeSaving = false; themeAvailability(); }
  }
  function stamp(value) {
    if (!value) return "данные ещё не поступили";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "время неизвестно" : date.toLocaleString("ru-RU", {
      day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", timeZone: current?.timezone || "Europe/Moscow"
    });
  }
  function measureTime(value) {
    return value ? value.slice(11, 16) : "";
  }
  function element(tag, className, value) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = clean(value);
    return node;
  }
  function ingredientSources(provenance) {
    const line = element("small", "ingredient-provenance");
    for (const field of ["quantity", "nutrition"]) {
      if (!provenance?.[field]) continue;
      if (line.childNodes.length) line.append(" · ");
      const label = provenance[field], url = provenance[field + "_url"];
      if (typeof url === "string" && /^https?:\/\//i.test(url)) {
        const link = element("a", "", label);
        link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer";
        line.append(link);
      } else line.append(clean(label));
    }
    return line;
  }
  function empty(id, message) {
    const box = element("div", "empty-chart");
    box.append(element("p", "", message)); $(id).replaceChildren(box);
  }
  function svgElement(name, attrs = {}, value) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const [key, item] of Object.entries(attrs)) node.setAttribute(key, item);
    if (value !== undefined) node.textContent = value;
    return node;
  }
  function chartBase(id, rows, maximum, minimum = 0) {
    const width = Math.max(240, Math.round($(id).clientWidth)), height = 246;
    const left = maximum >= 10000 ? 53 : minimum ? 44 : 39, right = 16, top = 34, bottom = 30;
    const plotWidth = width - left - right, plotHeight = height - top - bottom;
    const dated = id === "weight-chart" && lifetime && rows.length > 1;
    const dates = dated ? rows.map(row => Date.parse(row.day)) : [];
    const span = dated ? dates.at(-1) - dates[0] : 0;
    const x = index => dated ? left + 5 + (dates[index] - dates[0]) / span * (plotWidth - 10) :
      left + (index + .5) / rows.length * plotWidth;
    const y = value => top + (maximum - value) / (maximum - minimum || 1) * plotHeight;
    const svg = svgElement("svg", {viewBox: `0 0 ${width} ${height}`});
    const signature = JSON.stringify(rows.map(row => [row.day, row.kcal, row.target_kcal, row.raw_kg, row.ema_kg, row.steps]));
    if (chartSignatures.get(id) !== signature) svg.classList.add("chart-enter");
    chartSignatures.set(id, signature);
    for (let tick = 0; tick < 3; tick++) {
      const value = minimum + (maximum - minimum) * tick / 2, position = y(value);
      svg.append(svgElement("line", {x1: left, y1: position, x2: width - right, y2: position, class: "gridline"}));
      svg.append(svgElement("text", {x: left - 8, y: position + 3, "text-anchor": "end"}, fmt(value, minimum ? 1 : 0)));
    }
    for (const index of [...new Set([0, Math.floor((rows.length - 1) / 2), rows.length - 1])]) {
      if (dated && index !== 0 && index !== rows.length - 1 &&
          Math.min(x(index) - x(0), x(rows.length - 1) - x(index)) < 60) continue;
      const anchor = dated && !index ? "start" : index === rows.length - 1 && (dated || width - x(index) < 20) ? "end" : "middle";
      const label = dated && span >= 31536000000 ? day(rows[index].day).slice(3) : short(rows[index].day);
      svg.append(svgElement("text", {x: x(index), y: height - 7, "text-anchor": anchor}, label));
    }
    $(id).replaceChildren(svg);
    return {svg, x, y, plotWidth, plotHeight, top, left, width, height};
  }
  function selectChartPoint(base, index) {
    base.svg.dataset.index = index;
    base.svg.setAttribute("aria-valuenow", index);
    base.moveSelection?.(base.x(index), index);
  }
  function exploreChart(base, rows, label, choose, initial = rows.length - 1, selectable = rows.map((_, index) => index)) {
    base.svg.setAttribute("tabindex", "0"); base.svg.setAttribute("role", "slider");
    base.svg.setAttribute("aria-valuemin", selectable[0]); base.svg.setAttribute("aria-valuemax", selectable.at(-1));
    base.svg.setAttribute("aria-label", label + ". Проведи по графику или используй стрелки влево и вправо.");
    base.svg.setAttribute("aria-describedby", label === "Калории" ? "calorie-hint" : label === "Вес" ? "weight-hint" : "steps-hint");
    base.svg.chartLayout = base;
    const track = svgElement("g", {class: "selection-track", "aria-hidden": "true"});
    const bandWidth = Math.min(44, base.plotWidth / rows.length * .8);
    track.append(svgElement("rect", {x: -bandWidth / 2, y: base.top, width: bandWidth,
      height: base.plotHeight, rx: 8, class: "selection-band"}),
    svgElement("line", {x1: 0, x2: 0, y1: base.top, y2: base.top + base.plotHeight, class: "selection-cursor"}));
    const badge = svgElement("g", {class: "selection-badge", "aria-hidden": "true"});
    badge.append(svgElement("rect", {x: -25, y: 5, width: 50, height: 22, rx: 8, class: "selection-date-bg"}));
    const dateLabel = svgElement("text", {x: 0, y: 20, "text-anchor": "middle", class: "selection-date"});
    badge.append(dateLabel);
    const marker = svgElement("g", {class: "selection-marker", "aria-hidden": "true"});
    marker.append(svgElement("circle", {r: 12, class: "selection-halo"}), svgElement("circle", {r: 5, class: "selection-dot"}));
    base.svg.append(track, marker, badge);
    let frame = null, lastTime = null, position = null, target = null;
    const paint = () => {
      track.setAttribute("transform", `translate(${position.x} 0)`);
      badge.setAttribute("transform", `translate(${Math.max(base.left + 25, Math.min(base.width - 37, position.x))} 0)`);
      marker.setAttribute("transform", `translate(${position.mx} ${position.my})`);
    };
    const tick = now => {
      frame = null;
      if (!base.svg.isConnected || base.svg.closest("[hidden]") || document.hidden) { lastTime = null; return; }
      const dt = Math.min(50, lastTime === null ? 16 : now - lastTime); lastTime = now;
      const amount = reducedMotion.matches ? 1 : 1 - Math.exp(-dt / 42);
      let distance = 0;
      for (const key of ["x", "mx", "my"]) {
        position[key] += (target[key] - position[key]) * amount;
        distance = Math.max(distance, Math.abs(target[key] - position[key]));
      }
      if (distance < .1) { position = {...target}; lastTime = null; }
      else frame = requestAnimationFrame(tick);
      paint();
    };
    base.moveSelection = (x, index) => {
      const row = rows[index], value = label === "Вес" ? row.raw_kg : label === "Калории" ? row.kcal : row.steps;
      target = {x, mx: base.x(index), my: numeric(value) ? base.y(value) : base.top + base.plotHeight};
      dateLabel.textContent = short(row.day); marker.style.opacity = numeric(value) ? "1" : "0";
      if (!position || reducedMotion.matches) {
        if (frame !== null) cancelAnimationFrame(frame);
        frame = null; lastTime = null; position = {...target}; paint();
      } else if (frame === null) frame = requestAnimationFrame(tick);
    };
    const select = index => {
      selectChartPoint(base, index); choose(rows[index], index);
      if (label === "Калории") return;
      base.svg.setAttribute("aria-valuetext", label === "Вес" ?
        [$("latest-day").textContent, numeric(rows[index].raw_kg) ? fmt(rows[index].raw_kg, 1) + " кг" : "",
          $("selected-body-fat").textContent, $("weight-surplus").textContent].filter(Boolean).join(" · ") :
        $(base.svg.getAttribute("aria-describedby")).textContent);
    };
    const selectAt = clientX => {
      const bounds = base.svg.getBoundingClientRect();
      const point = Math.max(base.left, Math.min(base.width - 12, (clientX - bounds.left) * base.width / bounds.width));
      const index = selectable.reduce((best, value) => Math.abs(base.x(value) - point) < Math.abs(base.x(best) - point) ? value : best, selectable[0]);
      if (index !== Number(base.svg.dataset.index)) select(index);
      base.moveSelection(point, index);
    };
    let pointer = null, moveFrame = null, pendingX = null;
    base.svg.addEventListener("pointerdown", event => {
      if (!event.isPrimary || event.button !== 0) return;
      pointer = event.pointerId; base.svg.setPointerCapture(pointer);
      base.svg.classList.remove("chart-enter"); base.svg.classList.add("scrubbing"); selectAt(event.clientX);
    });
    base.svg.addEventListener("pointermove", event => {
      if (event.pointerId !== pointer) return;
      pendingX = event.clientX;
      if (moveFrame === null) moveFrame = requestAnimationFrame(() => {
        moveFrame = null;
        if (base.svg.isConnected && pendingX !== null) selectAt(pendingX);
        pendingX = null;
      });
    });
    const release = event => {
      if (event.pointerId !== pointer) return;
      if (moveFrame !== null) cancelAnimationFrame(moveFrame);
      moveFrame = null;
      if (pendingX !== null) selectAt(pendingX);
      pendingX = null; pointer = null; base.svg.classList.remove("scrubbing");
      selectChartPoint(base, Number(base.svg.dataset.index));
    };
    base.svg.addEventListener("pointerup", release);
    base.svg.addEventListener("pointercancel", release);
    base.svg.addEventListener("lostpointercapture", release);
    base.svg.addEventListener("click", event => {
      if (event.detail) { selectAt(event.clientX); selectChartPoint(base, Number(base.svg.dataset.index)); }
    });
    base.svg.addEventListener("keydown", event => {
      let position = selectable.indexOf(Number(base.svg.dataset.index));
      if (event.key === "ArrowRight") position++;
      else if (event.key === "ArrowLeft") position--;
      else if (event.key === "Home") position = 0;
      else if (event.key === "End") position = selectable.length - 1;
      else return;
      base.svg.classList.remove("chart-enter");
      event.preventDefault(); select(selectable[Math.max(0, Math.min(selectable.length - 1, position))]);
    });
    select(initial);
    for (const [index, bar] of [...base.svg.querySelectorAll(".food-bar")].entries()) bar.style.setProperty("--bar-delay", Math.min(index * 20, 160) + "ms");
    for (const line of base.svg.querySelectorAll(".ema-line, .raw-line")) line.style.setProperty("--line-length", line.getTotalLength());
  }
  function lineSegments(svg, rows, key, x, y, className) {
    let points = [];
    const flush = () => {
      if (points.length > 1) svg.append(svgElement("polyline", {points: points.join(" "), class: className}));
      points = [];
    };
    rows.forEach((row, index) => { if (numeric(row[key])) points.push(x(index) + "," + y(row[key])); else flush(); });
    flush();
  }
  function smoothTrend(base, rows) {
    let points = [];
    const flush = () => {
      if (points.length > 1) {
        const slopes = points.slice(1).map((point, index) => (point[1] - points[index][1]) / (point[0] - points[index][0]));
        const tangents = points.map((_, index) => {
          if (index === 0) return slopes[0];
          if (index === points.length - 1) return slopes.at(-1);
          const before = slopes[index - 1], after = slopes[index];
          return before * after <= 0 ? 0 : 2 * before * after / (before + after);
        });
        let path = `M ${points[0][0]} ${points[0][1]}`;
        points.slice(1).forEach((point, index) => {
          const previous = points[index], span = (point[0] - previous[0]) / 3;
          path += ` C ${previous[0] + span} ${previous[1] + tangents[index] * span} ${point[0] - span} ${point[1] - tangents[index + 1] * span} ${point[0]} ${point[1]}`;
        });
        const floor = base.top + base.plotHeight;
        base.svg.append(svgElement("path", {d: path + ` L ${points.at(-1)[0]} ${floor} L ${points[0][0]} ${floor} Z`, class: "ema-fill"}));
        base.svg.append(svgElement("path", {d: path, class: "ema-line"}));
      }
      points = [];
    };
    rows.forEach((row, index) => {
      if (numeric(row.raw_kg) && numeric(row.ema_kg)) points.push([base.x(index), base.y(row.ema_kg)]);
      else flush();
    });
    flush();
  }
  function visibleDays() { return current.daily.slice(-selectedPeriod); }
  function calorieChart(rows) {
    const highest = Math.max(...rows.map(row => Math.max(row.target_kcal, row.kcal || 0)));
    const base = chartBase("calorie-chart", rows, Math.max(500, Math.ceil(highest * 1.1 / 500) * 500));
    const width = Math.max(2, Math.min(rows.length <= 7 ? 34 : 14, base.plotWidth / rows.length * .68));
    rows.forEach((row, index) => {
      if (!numeric(row.kcal)) return;
      const top = base.y(row.kcal);
      base.svg.append(svgElement("rect", {
        x: base.x(index) - width / 2, y: top, width, height: Math.max(1, base.y(0) - top),
        rx: rows.length <= 7 ? 6 : 3, class: "food-bar" + (row.kcal > row.target_kcal ? " above" : "") + (!row.complete ? " partial" : "") + (row.day === selectedDay ? " selected" : ""), "data-day": row.day
      }));
    });
    const targets = rows.map((row, index) => numeric(row.target_kcal) ? `${base.x(index)},${base.y(row.target_kcal)}` : null);
    if (targets.every(Boolean)) {
      targets.unshift(`${base.x(0) - width / 2},${base.y(rows[0].target_kcal)}`);
      targets.push(`${base.x(rows.length - 1) + width / 2},${base.y(rows.at(-1).target_kcal)}`);
      base.svg.append(svgElement("polyline", {points: targets.join(" "), class: "target-line"}));
    } else lineSegments(base.svg, rows, "target_kcal", base.x, base.y, "target-line");
    exploreChart(base, rows, "Калории", row => selectDay(row.day), Math.max(0, rows.findIndex(row => row.day === selectedDay)));
  }
  const portionEdits = new Map();
  function dayMacro(row, key) {
    if (numeric(row[key])) return fmt(row[key]);
    const known = (row.food_log || []).flatMap(meal => meal.items || []).map(item => item[key]).filter(numeric);
    return known.length ? "≥" + fmt(Math.floor(known.reduce((sum, value) => sum + value, 0))) : "—";
  }
  let changingDay = false;
  function dayControls(row) {
    const info = current.day_status?.[row.day], panel = $("coverage-control");
    panel.hidden = !info;
    if (!info) return;
    const select = $("day-status"), marked = info.source === "manual_incomplete";
    select.replaceChildren();
    if (!marked && (!row.complete || info.source !== "manual")) {
      select.add(new Option(row.complete ? "Учтён автоматически" : "Без отметки", ""));
      select.options[0].disabled = true;
    }
    if (row.food_log?.length) select.add(new Option("Всё записано", "complete"));
    select.add(new Option("День неполный", "incomplete"));
    select.value = marked ? "incomplete" : row.complete && info.source === "manual" ? "complete" : "";
    select.disabled = changingDay || select.options.length < 2;
    text("day-feedback", marked ? "Исключён из средних. Записи сохранены." : "");
  }
  async function changeDay(complete) {
    const day = selectedDay, info = current?.day_status?.[day];
    if (!info || changingDay) return;
    changingDay = true; $("day-status").disabled = true;
    text("day-feedback", "Сохраняю…");
    try {
      await request("/api/day/status", {method:"POST", headers:{"Content-Type":"application/json"},
        body: JSON.stringify({day, complete, revision: info.revision, request_id: mealRequestId()})});
      feedback(true); await load();
      if (day === selectedDay) text("day-feedback", complete ? "День подтверждён." : "День исключён из средних.");
    } catch (error) {
      if (error.status === 401) { authFailure(); return; }
      if (error.status === 409) await load();
      if (day === selectedDay) text("day-feedback", error.message);
    } finally {
      changingDay = false;
      if (current) {
        const message = $("day-feedback").textContent;
        const row = current.daily.find(r => r.day === selectedDay);
        if (row) dayControls(row);
        if (selectedDay === day) text("day-feedback", message);
      }
    }
  }
  $("day-status").onchange = e => { if (e.target.value) changeDay(e.target.value === "complete"); };
  function selectDay(value) {
    selectedDay = value;
    $("day-picker").value = value;
    const row = visibleDays().find(item => item.day === value);
    if (!row) return;
    document.querySelectorAll("#calorie-chart [data-day]").forEach(node => node.classList.toggle("selected", node.dataset.day === value));
    const calorieSvg = $("calorie-chart").querySelector("svg");
    if (calorieSvg) selectChartPoint(calorieSvg.chartLayout, visibleDays().findIndex(item => item.day === value));
    const readout = short(value) + " · " + (numeric(row.kcal) ? fmt(row.kcal) + " / " + fmt(row.target_kcal) + " ккал" : "нет записей");
    dayControls(row);
    const status = current.day_status?.[value]?.source === "manual_incomplete" ? "День отмечен неполным" :
      numeric(row.kcal) && !row.complete ? (value === current.today ? "День продолжается" : "Неполный день") : "";
    text("calorie-value", readout);
    text("calorie-status", status);
    if (calorieSvg) calorieSvg.setAttribute("aria-valuetext", status ? readout + " · " + status : readout);
    text("selected-day-summary", numeric(row.kcal) ?
      "Б " + dayMacro(row, "protein_g") + " · Ж " + dayMacro(row, "fat_g") + " · У " + dayMacro(row, "carbs_g") + " г" : "Записи появятся здесь после добавления в чате.");
    const list = $("food-log");
    const expandedIds = new Set([...list.querySelectorAll("details[open]")].map(node => node.dataset.mealId));
    list.replaceChildren();
    if (!row.food_log?.length) {
      list.append(element("p", "empty-state", numeric(row.kcal) ? "Подробные записи за этот день недоступны." : "За этот день записей нет."));
      return;
    }
    for (const item of row.food_log) {
      const entry = element("article", "food-entry"), details = element("details"), title = element("summary");
      details.dataset.mealId = String(item.id);
      details.open = expandedIds.has(details.dataset.mealId);
      const top = element("div", "meal-heading");
      top.append(element("strong", "meal-name", item.description || "Приём пищи"), element("strong", "meal-energy", fmt(item.kcal) + " ккал"));
      title.append(top);
      const names = (item.items || []).map(r => r.name).join(", ");
      if (names && names.toLowerCase() !== item.description?.toLowerCase()) title.append(element("span", "meal-preview", names));
      const macros = ["protein_g", "fat_g", "carbs_g"].map(key => dayMacro({...item, food_log:[item]}, key));
      title.append(element("p", "food-values", (item.time ? item.time + "   ·   " : "") + `Б ${macros[0]}  ·  Ж ${macros[1]}  ·  У ${macros[2]} г`));
      details.append(title);
      for (const [index, ingredient] of (item.items || []).entries()) {
        const line = element("div", "ingredient");
        const liquid = numeric(ingredient.volume_ml), serving = numeric(ingredient.servings);
        const quantity = serving ? fmt(ingredient.servings,2) + " порц." : (ingredient.approximate ? "≈" : "") +
          fmt(liquid ? ingredient.volume_ml : ingredient.grams,2) + (liquid ? " мл" : " г");
        line.append(element("span", "", ingredient.name + " · " + quantity),
          element("span", "ingredient-values", fmt(ingredient.kcal) + " ккал\nБ " + fmt(ingredient.protein_g) + " · Ж " + fmt(ingredient.fat_g) + " · У " + fmt(ingredient.carbs_g)));
        const source = ingredientSources(ingredient.provenance);
        if (source.childNodes.length) line.append(source);
        if (serving) {
          line.append(element("small", "ingredient-provenance", "Калорийность указана за порцию. Количество можно уточнить в чате."));
          details.append(line); continue;
        }
        const change = element("button", "text-button meal-adjust", liquid ? "Изменить объём" : "Изменить вес");
        change.type = "button";
        change.setAttribute("aria-label", change.textContent + ": " + ingredient.name);
        change.addEventListener("click", () => editPortion(item, ingredient, index, line, change));
        line.append(change);
        details.append(line);
        const edit = portionEdits.get(`${item.id}:${index}`);
        if (edit) {
          details.open = true;
          editPortion(item, ingredient, index, line, change, edit);
        }
      }
      const actions = element("div", "meal-actions");
      const repeat = element("button", "text-button", "Повторить сегодня");
      repeat.type = "button";
      const status = element("p", "meal-action-status");
      status.setAttribute("role", "status");
      const repeatId = mealRequestId();
      repeat.addEventListener("click", async () => {
        if (repeat.dataset.confirm !== "yes") {
          repeat.dataset.confirm = "yes"; repeat.textContent = "Добавить в дневник сегодня?";
          setTimeout(() => {
            if (!repeat.disabled) { repeat.dataset.confirm = ""; repeat.textContent = "Повторить сегодня"; }
          }, 6000);
          return;
        }
        await mealAction("repeat", {meal_id: item.id, revision: item.revision, request_id: repeatId}, repeat, status);
      });
      const remove = element("button", "danger-button", "Удалить запись"); remove.type = "button";
      remove.addEventListener("click", () => deleteMeal(item, remove, status));
      actions.append(repeat, remove);
      details.append(actions, status);
      entry.append(details);
      list.append(entry);
    }
  }
  function mealRequestId() {
    return window.crypto?.randomUUID?.() || String(Date.now()) + Math.random().toString(36).slice(2);
  }
  async function mealAction(action, payload, button, status) {
    button.disabled = true;
    status.textContent = "Сохраняю…";
    try {
      const result = await request("/api/meals/" + action, {method: "POST",
        headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
      if (action === "portion") portionEdits.delete(`${payload.meal_id}:${payload.item_index}`);
      if (action === "delete") {
        for (const key of portionEdits.keys()) if (key.startsWith(payload.meal_id + ":")) portionEdits.delete(key);
      }
      feedback(true); if (result.day) selectedDay = result.day;
      await load();
    } catch (error) {
      if (error.status === 401) authFailure();
      else if (error.status === 409 || error.status === 404) {
        await load();
        if (current) { $("notice").hidden = false; text("notice", error.message); }
      }
      else status.textContent = error.message;
    } finally { button.disabled = false; }
  }
  function editPortion(meal, ingredient, index, line, opener, saved) {
    const key = `${meal.id}:${index}`;
    const liquid = numeric(ingredient.volume_ml), unit = liquid ? "мл" : "г";
    const quantity = liquid ? ingredient.volume_ml : ingredient.grams;
    const edit = saved || {revision: meal.revision, name: ingredient.name, value: String(quantity).replace(".", ","), unit};
    portionEdits.set(key, edit);
    const form = element("form", "meal-portion"),
      input = element("input"),
      save = element("button", "text-button", "Сохранить"),
      cancel = element("button", "text-button", "Отмена"),
      status = element("p", "meal-action-status");
    input.type = "text";
    input.inputMode = "decimal";
    input.value = edit.value;
    input.addEventListener("input", () => { edit.value = input.value; });
    if (edit.revision !== meal.revision || edit.name !== ingredient.name) {
      save.disabled = true;
      status.textContent = `Запись изменилась. Сейчас: ${ingredient.name}, ${fmt(quantity,2)} ${unit}. Ввод для «${edit.name}» сохранён выше. Отмени правку и открой её заново.`;
    }
    input.setAttribute("aria-label", (liquid ? "Объём в миллилитрах: " : "Масса в граммах: ") + ingredient.name);
    save.type = "submit";
    cancel.type = "button";
    status.setAttribute("role", "status");
    cancel.addEventListener("click", () => { portionEdits.delete(key); form.remove(); opener.hidden = false; opener.focus(); });

    form.addEventListener("submit", async event => {
      event.preventDefault();
      if (save.disabled) return;
      const raw = input.value.trim().replace(",", ".");
      const grams = Number(raw);
      if (!/^\d+(?:\.\d+)?$/.test(raw) || !numeric(grams) || grams <= 0 || grams > 20000) {
        status.textContent = `Введи число больше нуля и не больше 20 000 ${unit}.`;
        return;
      }
      if (grams !== edit.grams) { edit.requestId = mealRequestId(); edit.grams = grams; }
      cancel.disabled = true;
      input.disabled = true;
      await mealAction("portion", {meal_id: meal.id, item_index: index, [liquid ? "volume_ml" : "grams"]: grams, revision: meal.revision,
        request_id: edit.requestId}, save, status);
      cancel.disabled = input.disabled = false;
    });
    opener.hidden = true;
    form.append(input, element("span", "muted", edit.unit), save, cancel, status);
    line.append(form);
    if (!saved) { input.focus(); input.select(); }
  }
  async function deleteMeal(item, button, status) {
    if (button.dataset.confirm !== "yes") {
      button.dataset.confirm = "yes"; button.textContent = "Подтвердить удаление";
      setTimeout(() => { button.dataset.confirm = ""; button.textContent = "Удалить запись"; }, 6000); return;
    }
    await mealAction("delete", {meal_id: item.id, revision: item.revision, request_id: mealRequestId()}, button, status);
  }
  function renderToday() {
    const row = current.daily.find(r => r.day === current.today), goals = current.goals;
    const target = row?.target_kcal ?? goals.kcal, logged = numeric(row?.kcal);
    const date = new Date(current.today + "T12:00:00Z");
    text("today-date", date.toLocaleDateString("ru-RU", {day:"numeric", month:"long",timeZone:"UTC"}));
    valueText("today-used", fmt(row?.kcal)); text("today-goal", "/ " + fmt(target) + " ккал");
    function bar(node, amount, goal) {
      const ratio = numeric(amount) && goal > 0 ? amount / goal : 0;
      node.style.transform = `scaleX(${Math.max(0, Math.min(1, ratio))})`;
      node.classList.toggle("over", ratio > 1);
    }
    bar($("today-bar"),row?.kcal,target);
    const left = Math.round(target) - Math.round(row?.kcal);
    text("today-left", !logged ? "Пока нет записей" : !left ? "Цель достигнута" :
      left < 0 ? `Выше цели на ${fmt(-left)} ккал` : `Осталось ${fmt(left)} ккал`);
    $("today-left").classList.toggle("over", logged && left < 0);
    for (const [key,label] of [["protein_g","Белки"],["fat_g","Жиры"],["carbs_g","Углеводы"]]) {
      const id = "now-" + key;
      if (!$(id)) {
        const box = element("div"), track = element("div","track"), fill = element("i"), score = element("strong");
        score.id = id; fill.id = id + "-bar"; track.append(fill); box.append(element("span","",label), score, track); $("today-macros").append(box);
      }
      const known = (row?.food_log || []).flatMap(m => m.items || []).map(i => i[key]).filter(numeric);
      const amount = logged ? row[key] ?? (known.length ? known.reduce((a,b)=>a+b,0) : null) : null;
      const lower = logged && !numeric(row[key]) && numeric(amount);
      valueText(id, (lower ? "≥" + fmt(Math.floor(amount)) : fmt(amount)) + " / " + fmt(goals[key]) + " г");
      bar($(id+"-bar"), amount, goals[key]);
    }
  }
  function renderNutrition() {
    const rows = visibleDays(), logged = rows.filter(row => numeric(row.kcal));
    text("dates", short(rows[0].day) + " – " + short(rows.at(-1).day));
    if (!rows.some(row => row.day === selectedDay)) selectedDay = rows.some(row => row.day === current.today) ? current.today : rows.at(-1).day;
    calorieChart(rows);
    const full = logged.filter(row => row.complete);
    const sum = key => full.reduce((total, row) => total + row[key], 0);
    const gap = full.length ? Math.round(sum("kcal") - sum("target_kcal")) : null;
    text("average-kcal", full.length ? fmt(full.reduce((total, row) => total + row.kcal, 0) / full.length) : "—");
    text("target-gap", numeric(gap) ? (gap > 0 ? "+" : "") + fmt(gap) : "—");
    text("coverage", logged.length + " / " + rows.length);
    text("confirmed", "Полных дней: " + rows.filter(row => row.complete).length);
    const coverage = $("coverage-grid"); coverage.replaceChildren();
    for (const row of rows) {
      const cell = element("span", "coverage-cell" + (row.complete ? " complete" : numeric(row.kcal) ? " logged" : ""));
      cell.title = day(row.day) + " · " + (row.complete ? "учтён в анализе" : numeric(row.kcal) ? "есть записи" : "нет записей");
      coverage.append(cell);
    }
    const counts = [];
    for (const key of ["protein", "fat", "carbs"]) {
      const values = full.map(row => row[key + "_g"]).filter(numeric);
      counts.push(values.length);
      text(key, values.length ? fmt(values.reduce((a,b) => a+b, 0) / values.length) : "—");
    }
    text("difference-note", full.length ?
      `За полные дни: ${fmt(sum("kcal"))} из ${fmt(sum("target_kcal"))} ккал.` +
      (counts.some(n => n !== full.length) ? ` Дней с известными Б / Ж / У: ${counts.join(" / ")}.` : "") :
      "Средние и разница появятся после первого полного дня.");
    $("day-picker").replaceChildren();
    const yesterday = new Date(Date.parse(current.today)-86400000).toISOString().slice(0,10);
    for (const row of [...rows].reverse()) {
      const option = element("option", "", row.day === current.today ? "Сегодня" : row.day === yesterday ? "Вчера" : day(row.day)); option.value = row.day; $("day-picker").append(option);
    }
    selectDay(selectedDay);
  }
  function addRow(parent, ...values) {
    const row = element("div", "data-row");
    values.forEach(value => row.append(element("span", "", value))); parent.append(row);
  }
  function weightSource(row) {
    const methods = {cloud: "Xiaomi Home", bluetooth: "Весы по Bluetooth", screenshot: "Снимок Xiaomi Home"};
    const sources = {xiaomi_s400: "Весы Xiaomi", health_connect: "Health Connect", manual: "Вручную", csv: "CSV"};
    return methods[row.method] || sources[row.source] || "Импорт";
  }
  function bodyValues(rows) {
    const median = values => {
      if (!values.length) return null;
      values.sort((a,b) => a-b);
      return (values[Math.floor(values.length/2)] + values[Math.floor((values.length-1)/2)]) / 2;
    };
    const fatRows = rows.filter(r => numeric(r.body_fat_pct));
    const cloud = fatRows.filter(r => r.cloud_fat || r.method === "cloud");
    const sameSource = cloud.length ? cloud : fatRows.filter(r => weightSource(r) === weightSource(fatRows[0]));
    const fat = median(sameSource.map(r => r.body_fat_pct));
    const muscle = median(rows.filter(r => r.metrics_source === "cloud" && numeric(r.kg) && r.kg > 0 &&
      numeric(r.metrics?.skeletal) && r.metrics.skeletal > 0 && r.metrics.skeletal < r.kg)
      .map(r => 100 * r.metrics.skeletal / r.kg));
    return [numeric(fat) ? `Жир ${fmt(fat,1)}%` : "", numeric(muscle) ? `Скелетные мышцы ${fmt(muscle,1)}%` : ""];
  }
  function readingDetails(row) {
    const details = element("details", "reading-details");
    details.dataset.reading = String(row.id);
    details.append(element("summary", "", "Показатели замера"));
    const fields = row.metrics || {}, original = row.metrics_source === "cloud";
    const list = element("div", "metric-list");
    const add = (name, value) => {
      const line = element("div");
      line.append(element("span", "", name), element("strong", "", value));
      list.append(line);
    };
    if (numeric(row.body_fat_pct)) add("Жир · " + (row.cloud_fat ? "Xiaomi Home" : "оценка"), fmt(row.body_fat_pct, 2) + "%");
    const pulse = fields.heartRate ?? row.ble_pulse;
    add(row.ble_pulse && !fields.heartRate ? "Пульс · Bluetooth" : "Пульс", numeric(pulse) ? fmt(pulse) + " уд/мин" : "Нет данных");
    for (const [key,label,unit] of [
      ["skeletal","Скелетные мышцы"," кг"],["muscleMass","Мышечная масса"," кг"],
      ["fatMass","Жировая масса"," кг"],["fatFree","Безжировая масса"," кг"],
      ["waterPercent","Вода","%"],["waterMass","Масса воды"," кг"],
      ["visceralFat","Висцеральный жир"," ур."],["proteinPercent","Белок","%"],
      ["proteinMass","Масса белка"," кг"],["boneMinerals","Минералы костей"," кг"],
      ["boneMass","Костная масса"," кг"],["bmi","ИМТ",""],["bmr","Основной обмен"," ккал/сут"],
      ["metabolicAge","Метаболический возраст"," лет"],["impedance","Импеданс"," Ом"],
      ["physiqueRating","Тип телосложения (код)",""]]) {
      if (numeric(fields[key])) add(label, fmt(fields[key],2) + unit);
    }
    details.append(list,element("p","footnote",original ? "Состав тела · Xiaomi Home" : "Состав тела · оценка по Bluetooth"));
    return details;
  }
  function weightLog(measurements, selected) {
    const list = $("weight-values"), mode = $("weight-log-mode");
    const opened = new Set([...list.querySelectorAll("details[open]")].map(node => node.dataset.reading));
    list.replaceChildren();
    text("weight-log-date", selected ? showAllWeights ? (lifetime ? "Все замеры" : "Замеры за 30 дней") : "Замеры · " + day(selected) : "");
    mode.hidden = !selected || !measurements.some(row => row.day !== selected);
    mode.textContent = showAllWeights ? "К выбранному дню" : (lifetime ? "Все замеры" : "Все за 30 дней");
    mode.onclick = () => { showAllWeights = !showAllWeights; weightLog(measurements, selected); };
    for (const row of measurements) {
      if (!showAllWeights && row.day !== selected) continue;
      const entry = element("div", "measurement-row"), time = measureTime(row.measured_at);
      const title = showAllWeights || !time ? day(row.day) + (time ? " · " + time : "") : time;
      entry.append(element("span", "", title), element("strong", "", fmt(row.kg, 1) + " кг"),
        element("small", "", bodyValues([row]).filter(Boolean).join(" · ")));
      if (row.source === "xiaomi_s400" && (row.metrics || row.ble_pulse)) {
        const details = readingDetails(row);
        details.open = opened.has(String(row.id));
        entry.append(details);
      }
      list.append(entry);
    }
  }
  function energyCard() {
    const info = current?.progress, key = $("energy-window").value, row = info?.periods?.[key];
    $("energy-card").hidden = !row;
    if (!row) return;
    const rate = info.expenditure, delta = row.balance;
    const today = key === "today";
    const logged = row.open + row.logged;
    text("energy-days", `${day(row.first)}${row.first === row.last ? "" : " — " + day(row.last)}` +
      (today ? "" : ` · полных дней ${row.count}/${row.days}, вручную ${row.manual}`));
    const emptyToday = today && !row.items;
    const difference = today ? logged - row.today_target : delta;
    text("energy-summary", emptyToday ? "Пока нет записей" : !numeric(difference) ? "Нет полных дней" : difference === 0 ? "По плану" :
      `${fmt(Math.abs(difference))} ккал ${difference > 0 ? "выше плана" : today ? "осталось" : "ниже плана"}`);
    text("energy-totals", emptyToday ? "Потребление неизвестно" : today ? `Записано ${fmt(logged)} из ${fmt(row.today_target)} ккал` :
      (row.count ? `За полные дни: ${fmt(row.logged)} из ${fmt(row.plan)} ккал · в среднем ${fmt(row.average)} ккал/сут.` : "") +
      (row.open ? ` Ещё ${fmt(row.open)} ккал в незакрытых днях, вне сравнения.` : ""));
    const extra = numeric(row.energy_delta) ? (row.energy_delta === 0 ? "Примерно на уровне расхода. " :
      `Оценка: ${row.energy_delta > 0 ? "профицит" : "дефицит"} ≈${fmt(Math.abs(row.energy_delta))} ккал/сут. `) : "";
    text("energy-expenditure", rate ? extra + `Расход за последние ${rate.window_days} завершённых дней ≈${fmt(rate.estimate_kcal)} ккал/сут ` +
      `(${fmt(rate.range_kcal[0])}–${fmt(rate.range_kcal[1])} при разных допущениях). Уверенность ${rate.confidence === "low" ? "низкая" : "умеренная"}.` :
      "Для оценки расхода нужны регулярные взвешивания и минимум 14 полных дней.");
    const list = $("quality-list"); list.replaceChildren();
    for (const [k,label] of Object.entries({fiber:"Клетчатка",sugar:"Сахара",salt:"Соль",saturated:"Насыщенные жиры"})) {
      const values = row.extras[k], line = element("div", "");
      line.append(element("span", "", label), element("strong", "", values ?
        `${values[1] < row.items ? "≥" : ""}${fmt(values[0],2)} г · ${values[1]}/${row.items}` : "—")); list.append(line);
    }
    const notes = [];
    if (row.protein_meals.length) notes.push("Белок по приёмам пищи, г: " + row.protein_meals.map(v => fmt(v,1)).join(" · "));
    if (row.plants?.length) notes.push("Овощи и фрукты по названиям продуктов: ≈" + fmt(row.plants[0]) + " г · " + row.plants[1] + " поз.");
    if (row.protein_sources?.length) notes.push("Источники белка: " + row.protein_sources.join(", "));
    text("quality-info", [row.precision, notes.join(". ")].filter(Boolean).join("\n"));
  }
  $("energy-window").onchange = energyCard;

  function weightNotes(data) {
    text("cloud-warning", [data.insights?.sync, data.progress?.sync_note].filter(Boolean).join(" "));
    const trend = data.progress?.outlook;
    const forecast = trend?.weeks ? `До ${fmt(trend.target,1)} кг — примерно ${trend.weeks.join("–")} нед. при сохранении темпа.` :
      numeric(trend?.projection?.[2]) ? `Если темп сохранится, через две недели — около ${fmt(trend.projection[2],1)} кг.` : "";
    text("weight-insight", data.insights?.mode || data.insights?.weight?.text || "");
    text("weight-forecast", data.insights?.mode || data.insights?.weight ? "" : trend?.note || forecast);
  }
  async function renderWeight() {
    const generation = ++historyRequest, data = current;
    if (!data) return;
    let error = "";
    if (lifetime && !data.history) {
      text("weight-period-info", "Загружаю историю веса…");
      try {
        const history = await request("/api/analytics?weights=all");
        if (generation !== historyRequest || current !== data) return;
        if (!Array.isArray(history.weights) || !Array.isArray(history.weight_measurements)) throw new Error();
        data.history = history;
      } catch (e) {
        if (generation !== historyRequest || current !== data) return;
        if (e.status === 401) { authFailure(); return; }
        lifetime = false;
        error = "Не удалось загрузить историю. Показаны последние 30 дней.";
      }
    }
    for (const button of document.querySelectorAll("[data-weight-period]")) {
      button.setAttribute("aria-pressed", String((button.dataset.weightPeriod === "all") === lifetime));
    }
    const visible = lifetime ? {...data, ...data.history} : data;
    weightChart(visible); weightNotes(visible);
    if (error) text("weight-period-info", error);
  }
  for (const button of document.querySelectorAll("[data-weight-period]")) {
    button.onclick = () => {
      feedback(); lifetime = button.dataset.weightPeriod === "all";
      selectedWeightDay = null;
      showAllWeights = lifetime;
      renderWeight();
    };
  }
  function weightChart(data) {
    const samples = data.weights.filter(row => numeric(row.raw_kg));
    const selectableDay = row => numeric(row.raw_kg) || row.surplus_kcal > 0;
    const firstSample = data.weights.findIndex(selectableDay);
    const lastSample = data.weights.findLastIndex(selectableDay);
    const rows = samples.length ? data.weights.slice(Math.max(0, firstSample - 1), lastSample + 2) : data.weights;
    $("weight-surplus-legend").hidden = !samples.length || !rows.some(row => row.surplus_kcal > 0);
    const measurements = data.weight_measurements || [];
    const change = lifetime ? (samples.length > 1 ? samples.at(-1).raw_kg - samples[0].raw_kg : null) : data.weight.change_7d_kg;
    text("weight-change-period", lifetime ? "за всё время" : "за 7 дней");
    text("weight-period-info", lifetime && samples.length ?
      `${day(samples[0].day)} — ${day(samples.at(-1).day)} · замеров: ${measurements.length}` : "");

    text("weight-change", numeric(change) ? (change > 0 ? "+" : "") + fmt(change, 2) + " кг" : "—");
    const monthly = data.weight.change_30d_kg;
    text("weight-change-month", numeric(monthly) ? (monthly > 0 ? "+" : "") + fmt(monthly, 2) + " кг" : "—");
    if (!samples.length) {
      weightLog(measurements, null);
      text("selected-muscle", "");
      text("latest-weight", "—");
      text("latest-day", lifetime ? "Нет замеров" : "За последние 30 дней нет замеров");
      empty("weight-chart", "Замеры веса ещё не поступили."); text("weight-hint", "Статус подключения — ниже.");
      text("weight-surplus", "");
      text("selected-body-fat", ""); return;
    }
    const values = samples.flatMap(row => [row.raw_kg, row.ema_kg]).filter(numeric);
    const spread = Math.max(.6, Math.max(...values) - Math.min(...values));
    const base = chartBase("weight-chart", rows, Math.max(...values) + spread * .2, Math.min(...values) - spread * .2);
    lineSegments(base.svg, rows, "raw_kg", base.x, base.y, "raw-line");
    const goal = data.insights?.mode ? null : data.weight.target_kg;
    if (numeric(goal) && base.y(goal) >= base.top && base.y(goal) <= base.top + base.plotHeight) {
      base.svg.append(svgElement("line", {x1:base.left,x2:base.left+base.plotWidth,y1:base.y(goal),y2:base.y(goal),class:"target-line"}));
      base.svg.append(svgElement("text", {x:base.left+4,y:base.y(goal)-5}, "Цель " + fmt(goal,1)));
    }
    smoothTrend(base, rows);
    rows.forEach((row, index) => {
      if (row.surplus_kcal > 0) {
        const measured = numeric(row.raw_kg);
        base.svg.append(svgElement("circle", {cx: base.x(index), cy: measured ? base.y(row.raw_kg) : base.top + base.plotHeight - 4,
          r: measured ? 7 : 3, class: "weight-surplus-marker", "aria-hidden": "true"}));
      }
      if (!numeric(row.raw_kg)) return;
      base.svg.append(svgElement("circle", {cx: base.x(index), cy: base.y(row.raw_kg), r: 3.5, class: "raw-point", "data-index": index}));
      if (numeric(row.ema_kg)) base.svg.append(svgElement("circle", {cx: base.x(index), cy: base.y(row.ema_kg), r: 2.7, class: "ema-point"}));
    });
    const selectable = rows.flatMap((row, index) => selectableDay(row) ? [index] : []);
    const latest = rows.findLastIndex(row => numeric(row.raw_kg));
    const initial = rows.findIndex(row => row.day === selectedWeightDay && selectableDay(row));
    exploreChart(base, rows, "Вес", (row, index) => {
      const selection = index === latest ? null : row.day;
      if (selection !== selectedWeightDay) showAllWeights = false;
      selectedWeightDay = selection;
      weightLog(measurements, row.day);
      const selected = measurements.filter(value => value.day === row.day);
      const time = selected.length === 1 ? measureTime(selected[0].measured_at) : "";
      valueText("latest-weight", fmt(row.raw_kg, 1));
      text("latest-day", day(row.day) + (row.measurement_count > 1 ? " · медиана " + row.measurement_count + " замеров" :
        time ? " · " + time : selected.length ? " · замер" : " · без замера"));
      const [fat, muscle] = bodyValues(selected);
      valueText("selected-body-fat", fat);
      valueText("selected-muscle", muscle);
      text("weight-hint", numeric(row.ema_kg) ? "Сглаженный вес · " + fmt(row.ema_kg, 2) + " кг" : "");
      const surplus = [];
      if (row.surplus_previous_kcal > 0) surplus.push("Накануне +" + fmt(row.surplus_previous_kcal) + " ккал к ориентиру.");
      if (row.surplus_today_kcal > 0) surplus.push("В этот день +" + fmt(row.surplus_today_kcal) + " ккал к ориентиру.");
      if (numeric(row.raw_kg) && row.surplus_previous_kcal > 0) surplus.push("Колебание веса может быть связано с водой.");
      text("weight-surplus", surplus.join(" "));
      base.svg.querySelectorAll(".raw-point").forEach(node => node.classList.toggle("selected", Number(node.dataset.index) === index));
    }, initial >= 0 ? initial : latest, selectable);
  }
  $("activity-card").ontoggle = () => {
    if (current && $("activity-card").open) activityChart(current);
  };
  let walkSelection = null;
  function weekRings(walk, today) {
    const container = $("walk-week"), labels = ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"];
    const monday = Date.parse(today) - walk.index * 86400000;
    const dates = labels.map((_, i) => new Date(monday + i*86400000).toISOString().slice(0,10));
    const total = walk.days.filter(numeric).reduce((a,b) => a+b,0);
    const recorded = walk.days.filter(numeric).length;
    const remaining = walk.minutes ? `До цели ≈${walk.minutes} мин · ${walk.pace ? "твой темп" : "расчёт"} ${walk.pace || 100} шаг/мин` : "Цель достигнута";
    const freshness = !numeric(walk.minutes) ? "Сегодня данных пока нет" : walk.fresh ? remaining : "Шаги могут быть неполными";
    text("walk-info", current.insights?.sync || freshness + (walk.sync !== "—" ? ` · на ${walk.sync}` : ""));
    container.replaceChildren();
    const choose = i => {
      walkSelection = i === walk.index ? null : dates[i];
      [...container.children].forEach((el,k)=>el.setAttribute("aria-pressed", String(i===k)));
      const value = walk.days[i];
      text("steps-hint", short(dates[i]) + " · " + (!numeric(value) ? "нет данных" : `${fmt(value)} шагов` +
        (value >= walk.goal ? " · цель достигнута" : value >= walk.minimum ? " · минимум выполнен" : "")));
    };
    walk.days.forEach((value,i) => {
      const button = element("button", "walk-day"); button.type = "button";
      button.disabled = i > walk.index;
      button.setAttribute("aria-label", day(dates[i]) + (button.disabled ? "" : numeric(value) ? ` · ${fmt(value)} шагов` : " · нет данных"));
      if (i===walk.index) button.setAttribute("aria-current", "date");
      const svg = svgElement("svg", {viewBox:"0 0 42 42", "aria-hidden":"true"});
      function circle(extra) { svg.append(svgElement("circle", {cx:21,cy:21,r:17,fill:"none", "stroke-width":4,...extra})); }
      circle({stroke:"var(--bg-control)"});
      if (numeric(value)) {
        if (value>0) circle({stroke:value>=walk.minimum ? "var(--accent)" : "var(--walk-color)",pathLength:100,
          "stroke-dasharray":`${Math.min(100,100*value/walk.goal)} 100`,transform:"rotate(-90 21 21)","stroke-linecap":"round"});
        if (value>=walk.goal) svg.append(svgElement("path",{d:"M14 21l5 5 9-10",stroke:"var(--accent)","stroke-width":3,fill:"none","stroke-linecap":"round"}));
        else {
          const angle=2*Math.PI*walk.minimum/walk.goal;
          svg.append(svgElement("circle", {cx:21+17*Math.sin(angle),cy:21-17*Math.cos(angle),r:1.75,fill:value>=walk.minimum?"var(--card)":"var(--muted)"}));
          svg.append(svgElement("text",{x:21,y:25,"text-anchor":"middle",fill:"var(--text)"},(value>0 && value*100<walk.goal ? "<1" : Math.floor(value*100/walk.goal))+"%"));
        }
      } else if (!button.disabled) svg.append(svgElement("text",{x:21,y:25,"text-anchor":"middle",fill:"var(--muted)"},"—"));
      button.append(svg, element("span", "", labels[i]));
      button.onclick = () => { feedback(); choose(i); }; container.append(button);
    });
    const index = dates.indexOf(walkSelection);
    choose(index>=0 && index<walk.index ? index : walk.index);
    text("phone-last-sync", `Минимум ${fmt(walk.minimum)} · цель ${fmt(walk.goal)} шагов. ` +
      (recorded ? `С понедельника записано ${fmt(total)} из ${fmt(7*walk.goal)} шагов · данные за ${recorded} из ${walk.index+1} дн.` : "За неделю данных пока нет."));
  }
  function activityChart(data) {
    const activity = data.activity || {}, today = activity.today || {}, rows = activity.daily || [];
    const walk = activity.walk;
    text("activity-title", walk ? `Шаги · ${fmt(today.steps)} / ${fmt(walk.goal)}` : "Активность");
    text("today-steps", fmt(today.steps)); text("today-active-kcal", fmt(today.active_kcal));
    text("average-steps", fmt(activity.summary?.average_steps)); text("average-active-kcal", fmt(activity.summary?.average_active_kcal));
    text("activity-minutes", fmt(activity.summary?.total_training_minutes));
    text("tdee-value", fmt(data.adaptive_tdee?.estimate_kcal));
    text("tdee-note", data.adaptive_tdee?.ready ? "Расход оценён по дневнику и тренду веса, с погрешностью порций и воды." : "Для оценки расхода пока недостаточно сопоставимых данных еды и веса.");
    text("phone-last-sync", "Последняя доставка телефона · " + stamp(activity.last_sync));
    $("steps-chart").hidden = !!walk;
    $("walk-info").hidden = $("walk-week").hidden = !walk;
    if (walk) { weekRings(walk, data.today); return; }
    if (!rows.some(row => numeric(row.steps))) {
      empty("steps-chart", "Данные о шагах ещё не поступили."); text("steps-hint", "Отсутствующие данные не считаются нулём."); return;
    }
    const base = chartBase("steps-chart", rows, Math.max(2000, Math.ceil(Math.max(...rows.map(row => row.steps || 0)) / 2000) * 2000));
    const width = Math.min(34, base.plotWidth / rows.length * .65);
    rows.forEach((row, index) => {
      if (!numeric(row.steps)) return;
      const top = base.y(row.steps);
      base.svg.append(svgElement("rect", {x: base.x(index) - width / 2, y: top, width,
        height: Math.max(1, base.y(0) - top), rx: 6, class: "food-bar", "data-index": index}));
    });
    exploreChart(base, rows, "Шаги", (row, index) => {
      base.svg.querySelectorAll("[data-index]").forEach(node => node.classList.toggle("selected", Number(node.dataset.index) === index));
      text("steps-hint", short(row.day) + " · " + (numeric(row.steps) ? fmt(row.steps) + " шагов" : "данных нет"));
    });
  }
  function syncList(id) {
    const list = $(id); list.replaceChildren();
    const latest = current.weight?.latest_xiaomi_measurement;
    if (latest) {
      const time = measureTime(latest.measured_at);
      list.append(element("p", "footnote", "Последний замер Xiaomi · " + day(latest.day) + (time ? " · " + time : "")));
    }
    for (const [key, name] of [["health_connect", "Health Connect"], ["xiaomi", "Весы по Bluetooth"],
      ["xiaomi_cloud", "История Xiaomi Home"], ["alarm", "Будильник"]]) {
      const state = current.sync?.[key] || {}, row = element("div", "sync-row"), value = element("div", "sync-value");
      const age = numeric(state.age_seconds) ? state.age_seconds < 60 ? "менее минуты назад" : state.age_seconds < 3600 ? fmt(state.age_seconds / 60) + " мин назад" : fmt(state.age_seconds / 3600, 1) + " ч назад" : "нет данных";
      if (key === "xiaomi_cloud") {
        const statuses = {ok: "Синхронизация прошла", partial: "История загружена частично",
          auth_required: "Нужно переподключить в боте", unavailable: "История временно недоступна"};
        value.append(element("strong", "", statuses[state.status] || (state.last_sync ? "Есть синхронизация" : "Нет данных")));
        if (state.last_checked) value.append(element("small", "", "Проверка · " + stamp(state.last_checked)));
        if (state.last_sync && state.last_sync !== state.last_checked)
          value.append(element("small", "", "Последняя успешная · " + stamp(state.last_sync)));
        if (state.status === "ok" && numeric(state.records_updated))
          value.append(element("small", "", state.records_updated ? "Обновлено записей · " + fmt(state.records_updated) : "Новых записей нет"));
      } else {
        value.append(element("strong", "", age), element("small", "", stamp(state.last_sync)));
      }
      row.append(element("span", "", name), value); list.append(row);
    }
  }
  function reportsFeed() {
    const feed = $("reports-feed");
    const opened = new Set([...feed.querySelectorAll("details[open]")].map(node=>node.dataset.key));
    feed.replaceChildren();
    if (!current.reports?.length) { feed.append(element("div", "card empty-state", "Здесь появятся недельные и месячные разборы после их подготовки.")); return; }
    for (const report of current.reports) {
      const outcome = report.agent_outcome, decision = outcome?.decision;
      const card = element("article", "card"), header = element("div", "report-header");
      header.append(element("h2", "", report.period === "month" ? "Месячный разбор" : "Недельный разбор"),
        element("span", "muted", report.generated_at ? stamp(report.generated_at) : ""));
      card.append(header, element("p", "report-period", day(report.start) + " — " + day(report.end)));
      if (decision?.summary_points?.length) {
        const points = element("ul", "report-points");
        for (const point of decision.summary_points) points.append(element("li", "", point));
        card.append(points);
      } else if (report.summary) {
        const summary = report.summary.length > 280 ? report.summary.slice(0, 280).trimEnd() + "…" : report.summary;
        card.append(element("p", "report-summary", summary));
      }
      if (decision) {
        const labels = {progress: "Есть прогресс", regress: "Нужно внимание", plateau: "Вес без изменений", insufficient_data: "Нужно больше данных"};
        header.after(element("p", "report-verdict", labels[decision.verdict] || "Разбор"));
        if (outcome.applied && outcome.previous_profile && outcome.profile) {
          card.append(element("p", "report-change", "Норма: " + fmt(outcome.previous_profile.target_kcal) + " → " + fmt(outcome.profile.target_kcal) + " ккал" + (outcome.undone ? " · отменено" : "")));
        }
        if (outcome.applied && outcome.event_key && !outcome.undone && outcome.undo_available) {
          const undo = element("button", "danger-button", "Отменить изменение нормы"); undo.type = "button";
          undo.addEventListener("click", async () => {
            undo.disabled = true;
            try { await request("/api/agent/undo", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({event_key: outcome.event_key})}); await load(); }
            catch (error) { if (error.status === 401) authFailure(); else { $("notice").hidden = false; text("notice", error.message); } }
            finally { undo.disabled = false; }
          }); card.append(undo);
        }
      }
      if (report.stats) {
        const stats = report.stats, grid = element("div", "report-stats");
        const signed = n => (n>0?"+":"") + fmt(n,2);
        for (const [name,val] of [["Тренд веса",numeric(stats.kg)?signed(stats.kg)+" кг":null],
          ["Жир за неделю",numeric(stats.fat)?signed(stats.fat)+" п.п.":null],
          ["За полный день",numeric(stats.average)?fmt(stats.average)+" ккал":null],["Полных дней",`${stats.full} / ${stats.days}`]]) {
          if (!val) continue;
          const box = element("div"); box.append(element("strong","",val),element("span","",name)); grid.append(box);
        }
        card.querySelector(".report-period").after(grid);
      }
      if (decision?.reasoning_short && !decision.summary_points?.includes(decision.reasoning_short)) {
        card.append(element("p","report-reason",decision.reasoning_short));
      }
      const details = element("details", "report-analysis");
      details.dataset.key = report.id; details.open = opened.has(report.id);
      details.append(element("summary", "", "Полный разбор"), element("p", "report-text", report.text || report.summary || "Разбор пока недоступен."));
      card.append(details);
      if (report.revisions?.length) {
        const history = element("details", "report-analysis"); history.append(element("summary", "", "Предыдущие версии · " + report.revisions.length));
        history.dataset.key = report.id + ":old"; history.open = opened.has(history.dataset.key);
        for (const revision of [...report.revisions].reverse()) history.append(element("p", "report-text", stamp(revision.generated_at) + "\n" + (revision.summary || "")));
        card.append(history);
      }
      feed.append(card);
    }
  }
  function selectTab(name, focus = false) {
    if (!tabs.includes(name)) return;
    if (name !== selectedTab) {
      feedback();
      try { sessionStorage.setItem("merka-tab",name); } catch {}
      if (window.scrollY > 50) window.scrollTo(0,0);
    }
    selectedTab = name;
    for (const button of document.querySelectorAll("[data-tab]")) {
      const active = button.dataset.tab === name;
      button.setAttribute("aria-selected", String(active)); button.tabIndex = active ? 0 : -1;
      if (active && focus) button.focus();
    }
    const nutrition = name === "nutrition";
    $("nutrition-panel").hidden = !nutrition;
    $("weight-panel").hidden = name !== "weight"; $("agent-panel").hidden = name !== "agent";
    if (current && nutrition) { renderToday(); renderNutrition(); }
    if (current && name === "weight") { renderWeight(); activityChart(current); }
  }
  function render(data) {
    current = data; themeAvailability(); $("content").hidden = false; $("settings-open").disabled = false;
    $("weekly-budget-card").hidden = !data.weekly_budget;
    const plan = data.weekly_budget, balance = plan?.net_balance_kcal;
    let budget = plan?.text || "";
    if (numeric(balance)) {
      const status = balance === 0 ? "по плану" : `на ${fmt(Math.abs(balance))} ккал ${balance < 0 ? "ниже" : "выше"} плана`;
      const range = plan.week_start && plan.week_end ? ` ${day(plan.week_start)} – ${day(plan.week_end)}` : "";
      budget = `Неделя${range}: ${status}.` + (plan.unknown_days?.length ? " Есть неполные дни." : "") +
        (budget.includes("\n") ? budget.slice(budget.indexOf("\n")) : "");
    }
    text("weekly-budget-text", budget); energyCard();
    const weightGoal = [];
    if (!data.insights?.mode && numeric(data.weight.target_kg)) {
      weightGoal.push("Цель " + fmt(data.weight.target_kg, 1) + " кг");
      if (numeric(data.weight.latest_ema_kg)) {
        const gap = data.weight.latest_ema_kg - data.weight.target_kg;
        const formattedGap = fmt(Math.abs(gap), 1);
        weightGoal.push(Math.abs(gap) < 0.05 ? "Цель достигнута" : formattedGap + (gap > 0 ? " кг выше цели" : " кг ниже цели"));
      }
    }
    if (numeric(data.weight.ema_trend_kg_per_week)) {
      weightGoal.push("Темп " + (data.weight.ema_trend_kg_per_week > 0 ? "+" : "") + fmt(data.weight.ema_trend_kg_per_week, 2) + " кг/нед.");
    }
    if (data.weight.goal_eta && !data.progress) {
      const eta = data.weight.goal_eta;
      weightGoal.splice(0, weightGoal.length, "До цели " + fmt(eta.target_kg, 1) + " кг: ≈" + fmt(eta.weeks, 1) +
        " нед., около " + day(eta.date) + " (ориентир при темпе −" + fmt(Math.abs(eta.rate_kg_per_week), 2) + " кг/нед.)");
    }
    $("weight-goal").hidden = !weightGoal.length;
    text("weight-goal", weightGoal.join(" · "));
    const warning = !!data.insights?.sync || !!data.progress?.sync_note || data.sync?.xiaomi_cloud?.status === "auth_required";
    text("sync-title", warning ? "Подключения · проверь связь" : "Подключения");
    syncList("sync-status"); reportsFeed(); selectTab(selectedTab);
    text("active-goals", (data.insights?.mode ? "Поддержание · " : "") + fmt(data.goals.kcal) + " ккал · Б " + fmt(data.goals.protein_g) + " · Ж " + fmt(data.goals.fat_g) + " · У " + fmt(data.goals.carbs_g));
  }
  function authFailure() {
    portionEdits.clear();
    $("content").hidden = true; $("settings-open").disabled = true; current = null; themeAvailability();
    if ($("settings-dialog").open) $("settings-dialog").close();
    $("notice").hidden = false; text("notice", "Срок входа истёк. Закрой аналитику и открой её заново кнопкой в боте.");
  }
  async function request(path, options = {}) {
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(prefix + path, {...options, headers: {Authorization: "tma " + tg.initData, ...(options.headers || {})},
        cache: "no-store", credentials: "omit", redirect: "error", signal: controller.signal});
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const error = new Error(response.status === 401 ? "Нужен свежий вход из Telegram." :
          data?.error || "Не удалось получить данные. Попробуй ещё раз через минуту.");
        error.status = response.status; throw error;
      }
      if (!data || typeof data !== "object") throw new Error("Сервер вернул неполный ответ. Попробуй обновить данные.");
      return data;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("Сервер не ответил вовремя. Попробуй ещё раз.");
      throw error;
    } finally { clearTimeout(timer); }
  }
  async function load() {
    if (loading) { reloadRequested = true; return; }
    if (!tg?.initData) {
      $("skeleton").hidden = true;
      $("content").hidden = true; $("notice").hidden = false; $("settings-open").disabled = true;
      text("notice", "Открой аналитику кнопкой в Telegram-боте, чтобы увидеть свои записи."); return;
    }
    const revision = themeRevision, themeWasSaving = themeSaving;
    loading = true; $("refresh").disabled = true; $("notice").hidden = true;
    try {
      const data = await request("/api/analytics?days=30");
      if (revision === themeRevision && !themeSaving && !themeWasSaving) theme(data.settings?.theme);
      else if (data.settings) data.settings.theme = currentTheme;
      const y = window.scrollY, restore = !!current;
      if (current && current.today !== data.today && selectedDay === current.today) selectedDay = null;
      render(data); $("notice").hidden = true;
      if (restore) window.scrollTo(0,y);
    }
    catch (error) { $("notice").hidden = false; if (error.status === 401) authFailure(); else text("notice", error.message || "Не удалось загрузить записи."); }
    finally { $("skeleton").hidden = true; loading = false; $("refresh").disabled = false; if (reloadRequested) { reloadRequested = false; load(); } }
  }
  function fillSettings() {
    const settings = current.settings;
    for (const [id, key] of [["goal-kcal", "kcal"], ["goal-protein", "protein_g"], ["goal-fat", "fat_g"], ["goal-carbs", "carbs_g"]]) $(id).value = Math.round(settings.goals[key]);
    $("accuracy-mode").value = settings.accuracy_mode;
    $("weekly-budget-enabled").checked = settings.weekly_budget_enabled;
    $("weight-target").value = settings.target_weight_kg ?? "";
    $("walk-setting").hidden = typeof settings.notifications.walk_enabled !== "boolean";
    for (const key of notifyFields) $("notify-" + key).checked = settings.notifications[key + "_enabled"];
    $("weight-delay").value = settings.schedule.weight_delay_minutes;
    $("weekly-weekday").value = settings.schedule.weekly_weekday;
    $("weekly-time").value = settings.schedule.weekly_time;
    $("monthly-time").value = settings.schedule.monthly_time;
    text("schedule-zone", "Время · " + current.timezone + ". О весе — только после первого утреннего будильника, если замера ещё нет.");
    text("settings-notice", ""); syncList("settings-sync-status");
    settingsSnapshot = formValues();
  }
  function recalcGoals(carbsChanged) {
    const kcal = Number.parseFloat($("goal-kcal").value), protein = Number.parseFloat($("goal-protein").value);
    const fat = Number.parseFloat($("goal-fat").value), carbs = Number.parseFloat($("goal-carbs").value);
    if (![protein, fat, carbsChanged ? carbs : kcal].every(numeric)) return;
    if (carbsChanged) $("goal-kcal").value = Math.round(4 * protein + 9 * fat + 4 * carbs);
    else $("goal-carbs").value = Math.round((kcal - 4 * protein - 9 * fat) / 4);
  }
  function formValues() {
    return {goals: {kcal: Number($("goal-kcal").value), protein_g: Number($("goal-protein").value),
      fat_g: Number($("goal-fat").value), carbs_g: Number($("goal-carbs").value)}, accuracy_mode: $("accuracy-mode").value,
      weekly_budget_enabled: $("weekly-budget-enabled").checked,
      target_weight_kg: $("weight-target").value === "" ? null : Number($("weight-target").value),
      notifications: Object.fromEntries(notifyFields.map(key => [key + "_enabled", $("notify-" + key).checked])),
      schedule: {weight_delay_minutes: Number($("weight-delay").value), weekly_weekday: Number($("weekly-weekday").value),
        weekly_time: $("weekly-time").value, monthly_time: $("monthly-time").value}};
  }
  async function saveSettings(event) {
    event.preventDefault();
    if (saving || !current || !$("settings-form").reportValidity()) return;
    if (themeSaving) { text("settings-notice", "Дождись сохранения темы и нажми ещё раз."); return; }
    const entered = formValues(), payload = {};
    for (const key of ["goals", "accuracy_mode", "notifications", "schedule", "weekly_budget_enabled", "target_weight_kg"]) {
      if (JSON.stringify(entered[key]) === JSON.stringify(settingsSnapshot[key])) continue;
      payload[key] = key === "notifications" || key === "schedule" ?
        Object.fromEntries(Object.entries(entered[key]).filter(([name, value]) => settingsSnapshot[key][name] !== value)) : entered[key];
    }
    if (!Object.keys(payload).length) { text("settings-notice", "Изменений нет."); return; }
    saving = true; themeAvailability(); $("settings-save").disabled = true; text("settings-notice", "Сохраняю…");
    document.querySelectorAll("#settings-form fieldset").forEach(field => field.disabled = true);
    try {
      current.settings = await request("/api/settings", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
      settingsSnapshot = entered;
      feedback(true); text("settings-notice", "Настройки сохранены."); await load();
    } catch (error) {
      if (error.status === 401) authFailure(); else text("settings-notice", error.message || "Не удалось сохранить. Значения остались в форме.");
    } finally {
      saving = false; themeAvailability(); $("settings-save").disabled = false;
      document.querySelectorAll("#settings-form fieldset").forEach(field => field.disabled = false);
    }
  }
  $("refresh").addEventListener("click", load);
  $("theme-toggle").addEventListener("change", changeTheme);
  function setPeriod(period, render = true) {
    selectedPeriod = period;
    document.querySelectorAll("[data-period]").forEach(item => item.setAttribute("aria-pressed", String(Number(item.dataset.period) === selectedPeriod)));
    if (current && render) renderNutrition();
  }
  for (const button of document.querySelectorAll("[data-period]")) button.addEventListener("click", () => {
    feedback(); setPeriod(Number(button.dataset.period));
  });
  window.addEventListener("hashchange", () => {
    const hash = location.hash.slice(1);
    if (hash === "week" || hash === "month") {
      setPeriod(hash === "month" ? 30 : 7, false); selectTab("nutrition");
    } else {
      const tab = {settings: "agent", reports: "agent"}[hash] || hash;
      if (tabs.includes(tab)) selectTab(tab);
    }
  });
  document.querySelectorAll("[data-period]").forEach(item => item.setAttribute("aria-pressed", String(Number(item.dataset.period) === selectedPeriod)));
  $("settings-open").addEventListener("click", () => { if (current?.settings) { fillSettings(); $("settings-dialog").showModal(); } });
  $("settings-close").addEventListener("click", () => $("settings-dialog").close());
  $("settings-form").addEventListener("submit", saveSettings);
  for (const id of ["goal-kcal", "goal-protein", "goal-fat"]) $(id).addEventListener("input", () => recalcGoals(false));
  $("goal-carbs").addEventListener("input", () => recalcGoals(true));
  $("day-picker").addEventListener("change", () => selectDay($("day-picker").value));
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => selectTab(button.dataset.tab));
    button.addEventListener("keydown", event => {
      let index = tabs.indexOf(selectedTab);
      if (event.key === "ArrowRight") index = (index + 1) % tabs.length;
      else if (event.key === "ArrowLeft") index = (index + tabs.length - 1) % tabs.length;
      else if (event.key === "Home") index = 0;
      else if (event.key === "End") index = tabs.length - 1;
      else return;
      event.preventDefault(); selectTab(tabs[index], true);
    });
  }
  let lastWidth = window.innerWidth, resizeTimer;
  window.addEventListener("resize", () => {
    if (lastWidth === window.innerWidth) return;
    lastWidth = window.innerWidth;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      if (!current) return;
      if (selectedTab === "nutrition") calorieChart(visibleDays());
      if (selectedTab === "weight") { renderWeight(); activityChart(current); }
    }, 140);
  });
  function refreshOnReturn() {
    if (document.hidden) return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
      if (!document.hidden && !$("settings-dialog").open && !portionEdits.size && !changingDay) load();
    }, 1200);
  }
  document.addEventListener("visibilitychange", refreshOnReturn);
  tg?.onEvent?.("activated", refreshOnReturn);
  theme(); selectTab(selectedTab); tg?.onEvent?.("themeChanged", () => theme()); tg?.ready?.(); tg?.expand?.(); load();
})();
