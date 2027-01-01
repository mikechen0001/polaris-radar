/**
 * 北極星看盤 PRO — Frontend Application
 * Beginner-friendly dual-market (Canada TSX/ETF + Taiwan TWSE/ETF) investment dashboard.
 */

const state = {
  catalog: [],
  customSymbols: JSON.parse(localStorage.getItem("mt_custom_symbols") || "[]"),
  favorites: JSON.parse(localStorage.getItem("mt_favorites") || '["XEQT.TO","VFV.TO","XIU.TO","RY.TO","2330.TW","0050.TW","00878.TW"]'),
  activeSymbol: "XEQT.TO",
  interval: "1d",
  bars: 180,
  sidebarCat: "all",
  wlCat: "all",
  wlSort: "qk_desc",
  wlPrice: "all",
  wlItems: [],
  top5Market: "ALL",
  top5Style: "balanced",
  top5Asset: "all",
  top5Price: "all",
  top5Data: null,
  naColors: localStorage.getItem("mt_na_colors") === "1",
  showBeginnerTips: localStorage.getItem("mt_beginner_tips") !== "0",
  toggles: {
    ma: true,
    pattern: true,
    control: true,
    fibSup: false,
    fibReb: false,
    qkColor: false,
    mainForce: true,
    poc: true,
    darvas: false,
    chan: false,
    smc: false,
  },
  showNewsOrig: true,
  subchartCount: 2,
  currentAnalysis: null,
  btYears: 3,
  btFilterSideways: true,
  tfsaMode: "CA", // "CA" (CAD TFSA) or "TW" (TWD 存股)
  latestPrices: {}, // symbol -> { price, currency, name }
  latestDividends: {}, // symbol -> dividend summary object
  paper: loadPaperState(),
};

// Official CRA Annual TFSA Dollar Limits (2009 - 2026)
const TFSA_ANNUAL_LIMITS = {
  2009: 5000, 2010: 5000, 2011: 5000, 2012: 5000,
  2013: 5500, 2014: 5500, 2015: 10000,
  2016: 5500, 2017: 5500, 2018: 5500,
  2019: 6000, 2020: 6000, 2021: 6000, 2022: 6000,
  2023: 6500, 2024: 7000, 2025: 7000, 2026: 7000,
};

// Lightweight Charts instances
let mainChart = null;
let volChart = null;
let qkChart = null;
let mfChart = null;
let btChart = null;
let tfsaChart = null;
let mainSeriesMap = {};
let isSyncingRange = false;

// ---------------------------------------------------------------------------
// Paper Ledger Persistence (CAD $100,000 & TWD $1,000,000)
// ---------------------------------------------------------------------------
function defaultPaperState() {
  return {
    cash: { CAD: 100000, TWD: 1000000, USD: 100000 },
    initial: { CAD: 100000, TWD: 1000000, USD: 100000 },
    holdings: {}, // symbol -> { qty, avgPrice, currency, name }
    history: [], // [{ time, action, symbol, name, qty, price, currency, note }]
  };
}

function loadPaperState() {
  try {
    const raw = localStorage.getItem("mt_paper_v1");
    if (!raw) return defaultPaperState();
    const parsed = JSON.parse(raw);
    if (!parsed.cash || !parsed.holdings) return defaultPaperState();
    return parsed;
  } catch {
    return defaultPaperState();
  }
}

function savePaperState() {
  localStorage.setItem("mt_paper_v1", JSON.stringify(state.paper));
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function getColors() {
  if (state.naColors) {
    return { up: "#10b981", down: "#ef4444", upSoft: "rgba(16,185,129,0.5)", downSoft: "rgba(239,68,68,0.5)" };
  }
  return { up: "#ef4444", down: "#10b981", upSoft: "rgba(239,68,68,0.5)", downSoft: "rgba(16,185,129,0.5)" };
}

function fmtNum(v, digits = 2) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "--";
  return Number(v).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

function fmtVol(v) {
  if (v === null || v === undefined) return "--";
  const n = Number(v);
  if (n >= 1e8) return (n / 1e8).toFixed(2) + "億";
  if (n >= 1e4) return (n / 1e4).toFixed(1) + "萬";
  return Math.round(n).toLocaleString("en-US");
}

function fmtMoney(amount, currency) {
  const n = Number(amount || 0);
  if (currency === "TWD") return "NT$" + Math.round(n).toLocaleString("en-US");
  return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function allCatalogItems() {
  const map = new Map();
  for (const item of state.catalog) map.set(item.symbol, item);
  for (const item of state.customSymbols) {
    if (!map.has(item.symbol)) map.set(item.symbol, item);
  }
  return Array.from(map.values());
}

function showBanner(elId, msg, isError = false) {
  const el = document.getElementById(elId);
  if (!el) return;
  if (!msg) {
    el.classList.add("hidden");
    return;
  }
  el.textContent = msg;
  el.classList.toggle("error", isError);
  el.classList.remove("hidden");
}

function applyThemePreferences() {
  document.body.classList.toggle("theme-na-colors", state.naColors);
  document.body.classList.toggle("theme-tw-colors", !state.naColors);
  document.getElementById("colorModeBtn").textContent = state.naColors
    ? "🇨🇦 綠漲紅跌"
    : "🇹🇼 紅漲綠跌";

  document.body.classList.toggle("hide-beginner-tips", !state.showBeginnerTips);
  const tipBtn = document.getElementById("beginnerTipsBtn");
  tipBtn.textContent = state.showBeginnerTips ? "💬 白話模式：開" : "💬 白話模式：關";
  tipBtn.classList.toggle("active", state.showBeginnerTips);
}

// ---------------------------------------------------------------------------
// Initialization
// ---------------------------------------------------------------------------
async function init() {
  applyThemePreferences();
  bindEvents();

  try {
    const res = await fetch("/api/catalog");
    const data = await res.json();
    state.catalog = data.items || [];
  } catch (err) {
    showBanner("radarStatus", "無法載入股票清單：" + err.message, true);
  }

  renderSidebar();
  populateSymbolSelects();
  initTfsaControls();
  loadMarketRegimes();
  loadSidebarQuotes();
  await loadAnalysis(state.activeSymbol);
  renderPaperView();
}

async function loadSidebarQuotes() {
  try {
    const syms = allCatalogItems().map((x) => x.symbol).join(",");
    if (!syms) return;
    const res = await fetch(`/api/quotes?symbols=${encodeURIComponent(syms)}`);
    const data = await res.json();
    if (!res.ok || !data.quotes) return;
    for (const [sym, q] of Object.entries(data.quotes)) {
      const existing = state.latestPrices[sym] || {};
      state.latestPrices[sym] = {
        ...existing,
        price: q.price,
        change_pct: q.change_pct,
        currency: q.currency || existing.currency,
      };
    }
    renderSidebar();
  } catch {
    // Silent background fetch; individual prices still populate on click
  }
}

async function loadMarketRegimes() {
  const pillsEl = document.getElementById("regimePills");
  if (!pillsEl) return;
  try {
    const res = await fetch("/api/market-regime");
    const data = await res.json();
    if (!res.ok || !data.markets) return;
    const marketPills = data.markets
      .map((m) => {
        const flag = m.market === "CA" ? "🇨🇦" : m.market === "TW" ? "🇹🇼" : "🇺🇸";
        const up = (m.change_pct || 0) >= 0;
        const sign = up ? "+" : "";
        return `
          <span class="regime-pill tone-${m.regime_code}" title="${m.advice}">
            <b>${flag} ${m.name}</b>
            <span class="${up ? "price-up" : "price-down"}">${m.change_pct !== null ? sign + fmtNum(m.change_pct) + "%" : "--"}</span>
            <span class="regime-tag">${m.regime_label}</span>
            ${m.etf_tactic ? `<span class="regime-tactic">${m.etf_tactic}</span>` : ""}
          </span>`;
      })
      .join("");
    const extraPills = [];
    if (data.dow_barometer && data.dow_barometer.available) {
      extraPills.push(
        `<span class="regime-pill tone-${data.dow_barometer.code}" title="${data.dow_barometer.detail}">
          <b>🚂 晴雨表</b>
          <span class="regime-tag">${data.dow_barometer.label}</span>
        </span>`
      );
    }
    if (data.macro_barometer && data.macro_barometer.available) {
      extraPills.push(
        `<span class="regime-pill tone-${data.macro_barometer.code}" title="${data.macro_barometer.detail}">
          <b>🏛️ 美債10Y-3M</b>
          <span class="regime-tag">${data.macro_barometer.label}</span>
        </span>`
      );
    }
    if (data.vix_barometer && data.vix_barometer.available) {
      extraPills.push(
        `<span class="regime-pill tone-${data.vix_barometer.code}" title="${data.vix_barometer.detail}">
          <b>😱 恐慌VIX</b>
          <span class="regime-tag">${data.vix_barometer.label}</span>
        </span>`
      );
    }
    if (data.credit_barometer && data.credit_barometer.available) {
      extraPills.push(
        `<span class="regime-pill tone-${data.credit_barometer.code}" title="${data.credit_barometer.detail}">
          <b>🌡️ 信用</b>
          <span class="regime-tag">${data.credit_barometer.label}</span>
        </span>`
      );
    }
    pillsEl.innerHTML = marketPills + extraPills.join("");
  } catch {
    pillsEl.innerHTML = `<span class="regime-loading">大盤環境載入失敗</span>`;
  }
}

function bindEvents() {
  // Main view tabs
  document.querySelectorAll(".nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  // Theme & Beginner toggles
  document.getElementById("colorModeBtn").addEventListener("click", () => {
    state.naColors = !state.naColors;
    localStorage.setItem("mt_na_colors", state.naColors ? "1" : "0");
    applyThemePreferences();
    renderSidebar();
    if (state.currentAnalysis) renderAnalysis(state.currentAnalysis);
    if (state.wlItems.length) renderWatchlistGrid();
  });

  document.getElementById("beginnerTipsBtn").addEventListener("click", () => {
    state.showBeginnerTips = !state.showBeginnerTips;
    localStorage.setItem("mt_beginner_tips", state.showBeginnerTips ? "1" : "0");
    applyThemePreferences();
  });

  // Tutorial modal
  const modal = document.getElementById("tutorialModal");
  document.getElementById("tutorialBtn").addEventListener("click", () => modal.classList.remove("hidden"));
  document.getElementById("closeTutorialBtn").addEventListener("click", () => modal.classList.add("hidden"));
  document.getElementById("closeTutorialBtn2").addEventListener("click", () => modal.classList.add("hidden"));
  modal.addEventListener("click", (e) => {
    if (e.target === modal) modal.classList.add("hidden");
  });

  // Search
  const searchInput = document.getElementById("searchInput");
  const doSearch = async () => {
    const q = searchInput.value.trim();
    if (!q) return;
    const dd = document.getElementById("searchDropdown");
    dd.innerHTML = `<div class="search-item"><span>正在搜尋 "${q}"...</span></div>`;
    dd.classList.remove("hidden");
    try {
      const res = await fetch(`/api/search?q=${encodeURIComponent(q)}`);
      const data = await res.json();
      const results = data.results || [];
      if (!results.length) {
        dd.innerHTML = `<div class="search-item"><span>找不到「${q}」，請確認代號（如 XEQT.TO、RY.TO、2330、0050）</span></div>`;
        return;
      }
      dd.innerHTML = results
        .map(
          (r) => `
          <div class="search-item" data-sym="${r.symbol}">
            <div>
              <strong>${r.name}</strong> <span class="symbol-tag">${r.symbol}</span>
            </div>
            <div>
              <span>${r.currency} ${fmtNum(r.price)}</span>
            </div>
          </div>`
        )
        .join("");
      dd.querySelectorAll(".search-item").forEach((el) => {
        el.addEventListener("click", () => {
          const sym = el.dataset.sym;
          const found = results.find((x) => x.symbol === sym);
          if (found && !allCatalogItems().some((x) => x.symbol === sym)) {
            state.customSymbols.unshift(found);
            localStorage.setItem("mt_custom_symbols", JSON.stringify(state.customSymbols.slice(0, 30)));
            renderSidebar();
            populateSymbolSelects();
          }
          dd.classList.add("hidden");
          searchInput.value = "";
          switchView("radar");
          loadAnalysis(sym);
        });
      });
    } catch (err) {
      dd.innerHTML = `<div class="search-item"><span>搜尋失敗：${err.message}</span></div>`;
    }
  };
  document.getElementById("searchBtn").addEventListener("click", doSearch);
  searchInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") doSearch();
    if (e.key === "Escape") document.getElementById("searchDropdown").classList.add("hidden");
  });
  document.addEventListener("click", (e) => {
    if (!e.target.closest(".topbar-search")) {
      document.getElementById("searchDropdown").classList.add("hidden");
    }
  });

  // Sidebar filters
  document.querySelectorAll("#sidebarFilters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#sidebarFilters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.sidebarCat = btn.dataset.cat;
      renderSidebar();
    });
  });

  // Favorite toggle
  document.getElementById("favToggleBtn").addEventListener("click", () => {
    const sym = state.activeSymbol;
    if (state.favorites.includes(sym)) {
      state.favorites = state.favorites.filter((s) => s !== sym);
    } else {
      state.favorites.push(sym);
    }
    localStorage.setItem("mt_favorites", JSON.stringify(state.favorites));
    updateFavButton();
    renderSidebar();
  });

  // Quick action buttons on hero card & dividend card
  const openTfsaWithCurrent = () => {
    const sel = document.getElementById("tfsaSymbolSelect");
    if (sel) sel.value = state.activeSymbol;
    switchView("tfsa");
    applySymbolToTfsa(state.activeSymbol);
  };
  document.getElementById("quickTfsaBtn").addEventListener("click", openTfsaWithCurrent);
  document.getElementById("divCardToTfsaBtn").addEventListener("click", openTfsaWithCurrent);
  document.getElementById("quickBacktestBtn").addEventListener("click", () => {
    document.getElementById("btSymbolSelect").value = state.activeSymbol;
    switchView("backtest");
    loadBacktest();
  });
  document.getElementById("quickBuyPaperBtn").addEventListener("click", () => {
    document.getElementById("paperSymbolSelect").value = state.activeSymbol;
    updatePaperTicketPrice();
    switchView("paper");
  });

  // Chart interval & bars
  document.querySelectorAll(".tb-btn[data-interval]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tb-btn[data-interval]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.interval = btn.dataset.interval;
      loadAnalysis(state.activeSymbol);
    });
  });
  document.querySelectorAll(".tb-btn[data-bars]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tb-btn[data-bars]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.bars = Number(btn.dataset.bars);
      loadAnalysis(state.activeSymbol);
    });
  });

  // Chart overlay toggles
  const toggleMap = [
    ["togPattern", "pattern"],
    ["togControl", "control"],
    ["togMA", "ma"],
    ["togFibSup", "fibSup"],
    ["togFibReb", "fibReb"],
    ["togQkColor", "qkColor"],
    ["togMainForce", "mainForce"],
    ["togPoc", "poc"],
    ["togDarvas", "darvas"],
    ["togChan", "chan"],
    ["togSmc", "smc"],
  ];
  toggleMap.forEach(([id, key]) => {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener("click", (e) => {
      state.toggles[key] = !state.toggles[key];
      e.currentTarget.classList.toggle("active", state.toggles[key]);
      if (state.currentAnalysis) renderCharts(state.currentAnalysis);
    });
  });

  // Subchart count cycle: 2 -> 1 -> 0 -> 2 (like Shawn's 副圖:2 / 副圖:0)
  const subBtn = document.getElementById("subchartModeBtn");
  if (subBtn) {
    subBtn.addEventListener("click", () => {
      state.subchartCount = state.subchartCount === 2 ? 1 : state.subchartCount === 1 ? 0 : 2;
      subBtn.textContent = `📊 副圖:${state.subchartCount}`;
      subBtn.classList.toggle("active", state.subchartCount > 0);
      if (state.currentAnalysis) renderCharts(state.currentAnalysis);
    });
  }

  // Sideways 1-click jump to liquid trending watchlist stocks
  const jumpLiquidBtn = document.getElementById("jumpLiquidBtn");
  if (jumpLiquidBtn) {
    jumpLiquidBtn.addEventListener("click", () => {
      state.wlCat = "liquid_trend";
      document.querySelectorAll("#wlMarketFilters .filter-chip").forEach((b) => {
        b.classList.toggle("active", b.dataset.wlcat === "liquid_trend");
      });
      switchView("watchlist");
      if (state.wlItems.length) renderWatchlistGrid();
    });
  }

  // Backtest sideways filter toggle
  const btFilterEl = document.getElementById("btFilterSideways");
  if (btFilterEl) {
    btFilterEl.addEventListener("change", () => {
      state.btFilterSideways = btFilterEl.checked;
      loadBacktest();
    });
  }

  // Watchlist view controls
  document.querySelectorAll("#wlMarketFilters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#wlMarketFilters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.wlCat = btn.dataset.wlcat;
      renderWatchlistGrid();
    });
  });
  document.getElementById("wlSortSelect").addEventListener("change", (e) => {
    state.wlSort = e.target.value;
    renderWatchlistGrid();
  });
  const wlPriceEl = document.getElementById("wlPriceSelect");
  if (wlPriceEl) {
    wlPriceEl.addEventListener("change", (e) => {
      state.wlPrice = e.target.value;
      renderWatchlistGrid();
    });
  }
  document.getElementById("refreshWatchlistBtn").addEventListener("click", () => loadWatchlist(true));

  // Daily Top 5 controls
  document.querySelectorAll("#top5MarketFilters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#top5MarketFilters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.top5Market = btn.dataset.t5market;
      loadDailyTop5(false);
    });
  });
  document.querySelectorAll("#top5StyleFilters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#top5StyleFilters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.top5Style = btn.dataset.t5style;
      loadDailyTop5(false);
    });
  });
  document.querySelectorAll("#top5AssetFilters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#top5AssetFilters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.top5Asset = btn.dataset.t5asset;
      loadDailyTop5(false);
    });
  });
  document.querySelectorAll("#top5PriceFilters .filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#top5PriceFilters .filter-chip").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.top5Price = btn.dataset.t5price;
      loadDailyTop5(false);
    });
  });
  const refreshTop5Btn = document.getElementById("refreshTop5Btn");
  if (refreshTop5Btn) {
    refreshTop5Btn.addEventListener("click", () => loadDailyTop5(true));
  }

  // Backtest view controls
  document.querySelectorAll(".tb-btn[data-years]").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tb-btn[data-years]").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.btYears = Number(btn.dataset.years);
    });
  });
  document.getElementById("runBacktestBtn").addEventListener("click", () => loadBacktest());

  // Paper trading controls
  document.getElementById("paperSymbolSelect").addEventListener("change", updatePaperTicketPrice);
  document.getElementById("paperQtyInput").addEventListener("input", updatePaperEstCost);
  document.getElementById("paperBuyBtn").addEventListener("click", () => executePaperTrade("BUY"));
  document.getElementById("paperSellBtn").addEventListener("click", () => executePaperTrade("SELL"));
  document.getElementById("resetPaperBtn").addEventListener("click", () => {
    if (confirm("確定要重置模擬帳戶（恢復 CAD $100,000 與 TWD $1,000,000）嗎？")) {
      state.paper = defaultPaperState();
      savePaperState();
      renderPaperView();
      showBanner("paperMsg", "已重置模擬資金與交易紀錄！");
    }
  });

  // Toggle original English headline under translated Mandarin news
  const newsOrigBtn = document.getElementById("toggleNewsOrigBtn");
  if (newsOrigBtn) {
    newsOrigBtn.addEventListener("click", () => {
      state.showNewsOrig = !state.showNewsOrig;
      newsOrigBtn.textContent = state.showNewsOrig ? "🌐 英文原文：開" : "🌐 英文原文：關";
      if (state.currentAnalysis) renderAnalysis(state.currentAnalysis);
    });
  }

  // Rebalance Helper target selector
  const rebSel = document.getElementById("rebalanceTargetSelect");
  if (rebSel) {
    rebSel.addEventListener("change", renderPaperView);
  }
  const moodSel = document.getElementById("paperMoodSelect");
  if (moodSel) {
    moodSel.addEventListener("change", updatePaperPsychAlert);
  }

  // Pre-trade 8-point checklist counter
  const ptGrid = document.getElementById("pretradeGrid");
  if (ptGrid) {
    ptGrid.addEventListener("change", () => {
      const chks = ptGrid.querySelectorAll(".pt-chk");
      const checked = Array.from(chks).filter((c) => c.checked).length;
      const cntEl = document.getElementById("pretradeCount");
      if (cntEl) {
        cntEl.textContent = checked === chks.length ? `✅ 全部確認 ${checked}/8` : `已勾選 ${checked}/8`;
      }
    });
  }

  // Risk Position Calculator live listeners
  ["rcCapital", "rcRiskPct", "rcEntry", "rcStop"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("input", recalcRiskPosition);
  });
  document.querySelectorAll(".rc-pct-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = document.getElementById("rcRiskPct");
      if (inp) {
        inp.value = btn.dataset.rpct;
        recalcRiskPosition();
      }
    });
  });
  const rcAtrBtn = document.getElementById("rcUseAtrBtn");
  if (rcAtrBtn) {
    rcAtrBtn.addEventListener("click", () => {
      const q = state.currentAnalysis && state.currentAnalysis.quote;
      if (q && q.vol_stop_price) {
        document.getElementById("rcStop").value = q.vol_stop_price;
        recalcRiskPosition();
      }
    });
  }

  // Resize listener for charts
  window.addEventListener("resize", () => {
    [mainChart, volChart, qkChart, mfChart, btChart, tfsaChart].forEach((ch) => {
      if (ch && ch._containerEl) {
        ch.applyOptions({ width: ch._containerEl.clientWidth });
      }
    });
  });
}

function switchView(viewName) {
  document.querySelectorAll(".nav-tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === viewName);
  });
  document.querySelectorAll(".view-section").forEach((sec) => {
    sec.classList.toggle("active", sec.id === "view-" + viewName);
  });

  if (viewName === "top5") {
    loadDailyTop5(false);
  }
  if (viewName === "watchlist" && !state.wlItems.length) {
    loadWatchlist(false);
  }
  if (viewName === "tfsa") {
    recalcTfsa();
  }
  if (viewName === "backtest") {
    const sel = document.getElementById("btSymbolSelect");
    if (!sel.value) sel.value = state.activeSymbol;
    if (!btChart) loadBacktest();
  }
  if (viewName === "paper") {
    updatePaperTicketPrice();
    renderPaperView();
  }
  // Ensure charts fit container after becoming visible
  setTimeout(() => {
    [mainChart, volChart, qkChart, mfChart, btChart, tfsaChart].forEach((ch) => {
      if (ch && ch._containerEl && ch._containerEl.clientWidth > 0) {
        ch.applyOptions({ width: ch._containerEl.clientWidth });
      }
    });
  }, 50);
}

// ---------------------------------------------------------------------------
// Sidebar & Select Lists
// ---------------------------------------------------------------------------
function renderSidebar() {
  const items = allCatalogItems().filter((it) => {
    if (state.sidebarCat === "all") return true;
    if (state.sidebarCat === "fav") return state.favorites.includes(it.symbol);
    if (state.sidebarCat === "p_1_10") {
      const p = state.latestPrices[it.symbol]?.price;
      return p !== null && p !== undefined && Number(p) >= 1 && Number(p) <= 10;
    }
    if (state.sidebarCat === "p_20_50") {
      const p = state.latestPrices[it.symbol]?.price;
      return p !== null && p !== undefined && Number(p) >= 20 && Number(p) <= 50;
    }
    return it.category === state.sidebarCat;
  });

  document.getElementById("sidebarCount").textContent = `${items.length} 檔`;
  const container = document.getElementById("sidebarList");
  if (!items.length) {
    container.innerHTML = `<div class="muted-text" style="padding:12px;">${
      state.sidebarCat.startsWith("p_") ? "價格載入中或無符合此價位的標的..." : "尚無符合條件的標的"
    }</div>`;
    return;
  }

  container.innerHTML = items
    .map((it) => {
      const flag = it.market === "CA" ? "🇨🇦" : it.market === "TW" ? "🇹🇼" : "🇺🇸";
      const isFav = state.favorites.includes(it.symbol) ? "★ " : "";
      const activeCls = it.symbol === state.activeSymbol ? "active" : "";
      const q = state.latestPrices[it.symbol];
      let priceHtml = `<span class="sr-cur">${it.currency} --</span>`;
      if (q && q.price !== null && q.price !== undefined) {
        const curPrefix = it.currency === "TWD" ? "NT$" : "$";
        const digits = it.currency === "TWD" && Number(q.price) >= 100 ? 1 : 2;
        const hasChg = q.change_pct !== null && q.change_pct !== undefined;
        const isUp = Number(q.change_pct || 0) >= 0;
        const chgHtml = hasChg
          ? `<div class="sr-chg ${isUp ? "price-up" : "price-down"}">${isUp ? "+" : ""}${fmtNum(q.change_pct, 2)}%</div>`
          : `<div class="sr-cur">${it.currency}</div>`;
        priceHtml = `<div class="sr-price">${curPrefix}${fmtNum(q.price, digits)}</div>${chgHtml}`;
      }
      return `
        <div class="stock-row ${activeCls}" data-sym="${it.symbol}">
          <div class="sr-left">
            <div class="sr-name">${flag} ${isFav}${it.short_name || it.name}</div>
            <div class="sr-sym">${it.symbol} · ${it.currency}</div>
          </div>
          <div class="sr-right">${priceHtml}</div>
        </div>`;
    })
    .join("");

  container.querySelectorAll(".stock-row").forEach((el) => {
    el.addEventListener("click", () => loadAnalysis(el.dataset.sym));
  });
}

function populateSymbolSelects() {
  const items = allCatalogItems();
  const optionsHtml = items
    .map((it) => {
      const flag = it.market === "CA" ? "🇨🇦" : it.market === "TW" ? "🇹🇼" : "🌐";
      return `<option value="${it.symbol}">${flag} ${it.short_name || it.name} (${it.symbol})</option>`;
    })
    .join("");
  ["btSymbolSelect", "paperSymbolSelect", "tfsaSymbolSelect"].forEach((id) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = optionsHtml;
    if (prev && items.some((x) => x.symbol === prev)) {
      sel.value = prev;
    } else {
      sel.value = state.activeSymbol;
    }
  });
}

function updateFavButton() {
  const btn = document.getElementById("favToggleBtn");
  const isFav = state.favorites.includes(state.activeSymbol);
  btn.textContent = isFav ? "★" : "☆";
  btn.title = isFav ? "已加入自選（點擊移除）" : "點擊加入自選";
}

// ---------------------------------------------------------------------------
// View 1: Single Stock Radar Analysis
// ---------------------------------------------------------------------------
async function loadAnalysis(symbol) {
  state.activeSymbol = symbol.toUpperCase();
  renderSidebar();
  updateFavButton();
  showBanner("radarStatus", `正在載入 ${state.activeSymbol} 即時行情與五大系統指標...`);

  try {
    const url = `/api/analyze?symbol=${encodeURIComponent(state.activeSymbol)}&interval=${state.interval}&bars=${state.bars}`;
    const res = await fetch(url);
    const data = await res.json();
    if (!res.ok || data.error) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    state.currentAnalysis = data;
    state.latestPrices[data.meta.symbol] = {
      price: data.quote.close,
      change_pct: data.quote.change_pct,
      currency: data.meta.currency,
      name: data.meta.name,
    };
    renderSidebar();
    showBanner("radarStatus", "");
    renderAnalysis(data);
  } catch (err) {
    showBanner("radarStatus", `載入 ${state.activeSymbol} 失敗：${err.message}`, true);
  }
}

function renderAnalysis(data) {
  const { meta, quote, evaluation, pattern } = data;
  const isUp = (quote.change || 0) >= 0;

  // Identity & price
  const marketText =
    meta.market === "CA" ? "🇨🇦 加拿大 TSX" : meta.market === "TW" ? "🇹🇼 台灣股市" : "🌐 海外市場";
  const catText = meta.category.endsWith("etf") ? "ETF 基金" : "上市個股";
  document.getElementById("stockMarketBadge").textContent = marketText;
  document.getElementById("stockCategoryBadge").textContent = catText;
  document.getElementById("stockDateBadge").textContent = `最新交易日 ${quote.date}（顯示 ${data.shown_bars}/${data.total_bars} 根）`;
  document.getElementById("stockTitle").textContent = meta.name;
  document.getElementById("stockSymbol").textContent = meta.symbol;
  document.getElementById("stockBeginnerNote").textContent = "💡 " + (meta.beginner_note || "");
  document.getElementById("stockCurrency").textContent = meta.currency;
  document.getElementById("stockPrice").textContent = fmtNum(quote.close);

  const chgEl = document.getElementById("stockChange");
  const sign = isUp ? "+" : "";
  chgEl.textContent = `${isUp ? "▲" : "▼"} ${sign}${fmtNum(quote.change)} (${sign}${fmtNum(quote.change_pct)}%)`;
  chgEl.className = "price-change " + (isUp ? "price-up" : "price-down");

  // Unified 3-second verdict
  const v = evaluation.verdict;
  const vb = document.getElementById("verdictBanner");
  vb.className = `verdict-banner tone-${v.code}`;
  document.getElementById("verdictTitle").textContent = v.title;
  document.getElementById("verdictSubtitle").textContent = v.subtitle;
  document.getElementById("verdictAction").textContent = v.action;
  document.getElementById("verdictRisk").textContent = v.risk_level;
  document.getElementById("verdictQkScore").textContent = `${evaluation.qk_score >= 0 ? "+" : ""}${evaluation.qk_score} / 3`;

  // 5-System cards
  document.getElementById("systemsGrid").innerHTML = evaluation.systems
    .map((s) => {
      const statusLabel = s.status === "bull" ? "偏多 ✓" : s.status === "bear" ? "偏空 ✕" : "警戒 !";
      return `
        <div class="sys-card">
          <div class="sys-top">
            <span class="sys-name">${s.name}</span>
            <span class="sys-dot ${s.status}">${statusLabel}</span>
          </div>
          <div class="sys-detail">${s.detail}</div>
        </div>`;
    })
    .join("");

  // OHLCV default strip
  updateOhlcStrip({
    date: quote.date,
    open: quote.open,
    high: quote.high,
    low: quote.low,
    close: quote.close,
    volume: quote.volume,
    ma5: quote.ma5,
    ma20: quote.ma20,
    ma45: quote.ma45,
    ma60: quote.ma60,
    kd: `K=${fmtNum(quote.k9, 0)} / D=${fmtNum(quote.d9, 0)}`,
  });

  // Sub-chart legend values
  document.getElementById("lblChokeVol").textContent = fmtVol(quote.choke_vol);
  document.getElementById("lblStopVol").textContent = fmtVol(quote.stop_drop_vol);
  document.getElementById("lblTrend").textContent = `${evaluation.qk_badges.trend.label} (${evaluation.qk_badges.trend.value})`;
  document.getElementById("lblChip").textContent = `${evaluation.qk_badges.chip.label} (${evaluation.qk_badges.chip.value})`;
  document.getElementById("lblMom").textContent = `${evaluation.qk_badges.momentum.label} (${evaluation.qk_badges.momentum.value})`;

  // Sideways dual-strategy callout (Dec 25 Update)
  const saBox = document.getElementById("sidewaysAdviceBox");
  if (saBox) {
    const sa = evaluation.sideways_advice;
    if (sa) {
      document.getElementById("saHeadline").textContent = sa.headline;
      document.getElementById("saLongTerm").textContent = "📌 " + sa.long_term;
      document.getElementById("saShortTerm").textContent = "⚡ " + sa.short_term;
      saBox.classList.remove("hidden");
    } else {
      saBox.classList.add("hidden");
    }
  }

  // Bar count & pattern scale pills
  const intervalLabelMap = { "60m": "60分K", "1d": "日K", "1wk": "週K", "1mo": "月K" };
  const ivLbl = intervalLabelMap[data.interval] || data.interval;
  const bcEl = document.getElementById("barCountBadge");
  if (bcEl) bcEl.textContent = `顯示 ${data.shown_bars}/${data.total_bars} 根`;
  const psEl = document.getElementById("patternScaleBadge");
  if (psEl) psEl.textContent = `${ivLbl}・${data.shown_bars}根級距`;

  // Pattern & key levels
  document.getElementById("patternTag").textContent = pattern.pattern_tag;
  document.getElementById("patternName").textContent = pattern.pattern_name;
  document.getElementById("patternSummary").textContent = pattern.pattern_summary;
  const lv = pattern.levels || {};
  document.getElementById("lvTarget").textContent = lv.target_1 ? fmtNum(lv.target_1) : "暫不計算";
  const lvT2 = document.getElementById("lvTarget2");
  if (lvT2) lvT2.textContent = lv.target_2 ? fmtNum(lv.target_2) : "--";
  const lvDel = document.getElementById("lvDelta");
  if (lvDel) lvDel.textContent = lv.delta ? `Δ ${fmtNum(lv.delta)}` : "--";
  document.getElementById("lvRes").textContent = fmtNum(lv.resistance);
  document.getElementById("lvSup").textContent = fmtNum(lv.support);
  document.getElementById("lvStop").textContent = fmtNum(lv.stop_loss);

  document.getElementById("fibModeLabel").textContent = pattern.fib_mode || "支撐回檔";
  document.getElementById("fibList").innerHTML = (pattern.fibonacci || [])
    .map(
      (f) => `
      <div class="fib-row">
        <span>${f.label}</span>
        <strong>${fmtNum(f.price)}</strong>
      </div>`
    )
    .join("");

  // Beginner diagnostics
  document.getElementById("diagnosticsList").innerHTML = (evaluation.diagnostics || [])
    .map(
      (d) => `
      <div class="diag-item tone-${d.tone}">
        <div class="diag-title">${d.icon} ${d.title}</div>
        <div class="diag-text">${d.text}</div>
      </div>`
    )
    .join("");

  // Dividend Yield & TFSA Quick Card
  const div = data.dividends || {};
  state.latestDividends[meta.symbol] = div;
  const yieldVal = Number(div.yield_pct || 0);
  const badgeEl = document.getElementById("stockYieldBadge");
  badgeEl.textContent = yieldVal > 0
    ? `💵 殖利率 ${fmtNum(yieldVal)}%・${div.frequency || ""}`
    : `💵 無配息（成長型）`;

  document.getElementById("divYieldVal").textContent = yieldVal > 0 ? `${fmtNum(yieldVal)}%` : "0.00%";
  document.getElementById("divTtmVal").textContent = div.ttm_dividend > 0
    ? `${meta.currency} ${fmtNum(div.ttm_dividend, 3)}`
    : "無配息紀錄";
  document.getElementById("divFreqVal").textContent = div.frequency || "無配息";
  document.getElementById("divLastVal").textContent = div.last_payout
    ? `${div.last_payout.date} (${fmtNum(div.last_payout.amount, 3)})`
    : "尚無紀錄";

  const starterTip = document.getElementById("divStarterTip");
  if (yieldVal > 0) {
    const monthlyEst = (div.est_annual_on_starter || 0) / 12;
    starterTip.innerHTML = `💡 <b>新手試算參考</b>：若投入 <b>${fmtMoney(div.starter_principal, meta.currency)}</b>，依過去 12 個月配息推估，一年可領約 <b>${fmtMoney(div.est_annual_on_starter, meta.currency)}</b>（平均每月約 <b>${fmtMoney(monthlyEst, meta.currency)}</b>）。`;
  } else {
    starterTip.innerHTML = `💡 <b>成長型標的說明</b>：本標的近一年沒有現金配息，報酬主要來自長期股價成長（放進加拿大 TFSA 帳戶時，未來賣出的資本利得同樣 100% 免稅）。`;
  }

  const chipsEl = document.getElementById("divPayoutChips");
  const payouts = div.recent_payouts || [];
  chipsEl.innerHTML = payouts.length
    ? payouts.map((p) => `<span class="payout-chip">${p.date}：<b>${fmtNum(p.amount, 3)}</b></span>`).join("")
    : `<span class="muted-text" style="font-size:12px;">近兩年無現金配息紀錄</span>`;

  document.getElementById("divTaxNote").textContent = div.tax_note || "";

  // Book Quant Modules (主力雙線 / 10倍股顏值 / 樂活KD / 風險倉位計算器)
  const books = data.books || {};
  const mf = books.main_force || {};
  const bt = books.beauty || {};
  const lk = books.lohas_kd || {};

  const lblMfBench = document.getElementById("lblMfBench");
  if (lblMfBench) lblMfBench.textContent = mf.benchmark_name || "大盤";
  const lblMfSpread = document.getElementById("lblMfSpread");
  if (lblMfSpread) lblMfSpread.textContent = mf.spread !== null && mf.spread !== undefined ? `${mf.spread >= 0 ? "+" : ""}${fmtNum(mf.spread)}` : "--";
  const lblMfPulse = document.getElementById("lblMfPulse");
  if (lblMfPulse) lblMfPulse.textContent = mf.pulse !== null && mf.pulse !== undefined ? `${mf.pulse >= 0 ? "+" : ""}${fmtNum(mf.pulse)}` : "--";
  const lblMfSig = document.getElementById("lblMfSignal");
  if (lblMfSig) lblMfSig.textContent = mf.signal_label || "--";

  const bkMfBadge = document.getElementById("bkMfBadge");
  if (bkMfBadge) bkMfBadge.textContent = mf.signal_label || "--";
  const bkMfDetail = document.getElementById("bkMfDetail");
  if (bkMfDetail) bkMfDetail.textContent = mf.signal_detail || "--";

  const bkBeautyBadge = document.getElementById("bkBeautyBadge");
  if (bkBeautyBadge) bkBeautyBadge.textContent = `顏值 ${bt.beauty_score ?? "--"}/100`;
  const bkBeautyStats = document.getElementById("bkBeautyStats");
  if (bkBeautyStats) {
    bkBeautyStats.innerHTML = [
      `<span>平順度 R² <b>${bt.r2 ?? "--"}</b></span>`,
      `<span>距52週高點 <b>${bt.dist_52w_high_pct !== null && bt.dist_52w_high_pct !== undefined ? bt.dist_52w_high_pct + "%" : "--"}</b></span>`,
      `<span>1月 <b>${bt.ret_1m !== null && bt.ret_1m !== undefined ? (bt.ret_1m >= 0 ? "+" : "") + bt.ret_1m + "%" : "--"}</b></span>`,
      `<span>3月 <b>${bt.ret_3m !== null && bt.ret_3m !== undefined ? (bt.ret_3m >= 0 ? "+" : "") + bt.ret_3m + "%" : "--"}</b></span>`,
      `<span>6月 <b>${bt.ret_6m !== null && bt.ret_6m !== undefined ? (bt.ret_6m >= 0 ? "+" : "") + bt.ret_6m + "%" : "--"}</b></span>`,
    ].join("");
  }
  const bkBeautyDetail = document.getElementById("bkBeautyDetail");
  if (bkBeautyDetail) bkBeautyDetail.textContent = `${bt.label || ""}：${bt.detail || ""}`;

  const bkLohasBadge = document.getElementById("bkLohasBadge");
  if (bkLohasBadge) bkLohasBadge.textContent = lk.label || "--";
  const bkLohasDetail = document.getElementById("bkLohasDetail");
  if (bkLohasDetail) bkLohasDetail.textContent = lk.detail || "--";

  // Batch 3 Book Modules: 買在跌不下去 × V型投資 & 專業當沖樞紐點/VWAP
  const bv = books.bottom_v || {};
  const bvBadge = document.getElementById("bkBottomVBadge");
  if (bvBadge) bvBadge.textContent = `${bv.is_v_reversal ? "⚡V型反轉・" : ""}底部 ${bv.bottom_score ?? "--"}/100`;
  const bvStats = document.getElementById("bkBottomVStats");
  if (bvStats) {
    bvStats.innerHTML = [
      `<span>${bv.anchor_name || "年線"} <b>${bv.anchor_price ? fmtNum(bv.anchor_price) : "--"} (${bv.dist_anchor_pct !== null && bv.dist_anchor_pct !== undefined ? (bv.dist_anchor_pct >= 0 ? "+" : "") + bv.dist_anchor_pct + "%" : "--"})</b></span>`,
      `<span>52週位階 <b>${bv.pos_52w_pct ?? "--"}%</b></span>`,
      `<span>RSI底背離 <b>${bv.rsi_divergence ? "✅ 有" : "無"}</b></span>`,
    ].join("");
  }
  const bvDetail = document.getElementById("bkBottomVDetail");
  if (bvDetail) bvDetail.textContent = `${bv.label || ""}：${bv.detail || ""}`;

  const dt = books.daytrade || {};
  const dtAtr = document.getElementById("bkDtAtrBadge");
  if (dtAtr) dtAtr.textContent = `日均振幅 ATR ${dt.atr_pct ?? "--"}%`;
  const dtLevels = document.getElementById("bkDtLevels");
  if (dtLevels) {
    dtLevels.innerHTML = [
      `<span class="dt-chip">壓力 R1 <b>${fmtNum(dt.r1)}</b></span>`,
      `<span class="dt-chip">分界 Pivot <b>${fmtNum(dt.pivot)}</b></span>`,
      `<span class="dt-chip">支撐 S1 <b>${fmtNum(dt.s1)}</b></span>`,
      `<span class="dt-chip">機構 VWAP <b>${fmtNum(dt.vwap20)}</b></span>`,
    ].join("");
  }
  const dtDetail = document.getElementById("bkDtDetail");
  if (dtDetail) dtDetail.textContent = `${dt.vwap_status || ""}｜${dt.volatility_grade || ""}`;

  // Batch 2 Book Modules: 45MA, 13-Week MA, Gap Trilogy, Sell Plan & Live News Radar
  const pt = books.price_truth || {};
  const ytsEl = document.getElementById("ptYangTaoSha");
  if (ytsEl) {
    if (pt.yang_tao_sha_warning) {
      ytsEl.textContent = pt.yang_tao_sha_warning;
      ytsEl.classList.remove("hidden");
    } else {
      ytsEl.classList.add("hidden");
    }
  }
  const ma45Badge = document.getElementById("ptMa45Badge");
  if (ma45Badge) ma45Badge.textContent = pt.ma45_label || "--";
  const ma45Det = document.getElementById("ptMa45Detail");
  if (ma45Det) ma45Det.textContent = pt.ma45_detail || "--";
  const w13El = document.getElementById("ptW13Line");
  if (w13El) w13El.innerHTML = `<span>🗼 週線燈塔：<b>${pt.w13_label || "--"}</b></span>`;

  const gapsEl = document.getElementById("ptGapsList");
  if (gapsEl) {
    const gaps = pt.gaps || [];
    gapsEl.innerHTML = gaps.length
      ? gaps
          .map(
            (g) => `
            <div class="gap-item tone-${g.direction}">
              <strong>${g.label}</strong>
              <span>${g.date}（${g.gap_pct >= 0 ? "+" : ""}${fmtNum(g.gap_pct)}%｜區間 ${fmtNum(g.low)}～${fmtNum(g.high)}）</span>
              <small>${g.note}</small>
            </div>`
          )
          .join("")
      : `<span class="muted-text" style="font-size:12px;">目前檢視區間內無明顯跳空缺口（走勢較平順）。</span>`;
  }

  const sellEl = document.getElementById("ptSellPlan");
  if (sellEl) {
    const sp = pt.sell_plan || [];
    sellEl.innerHTML = sp
      .map(
        (s) => `
        <div class="sell-plan-row">
          <div><strong>${s.stage}</strong><small>${s.rule}</small></div>
          <span class="sell-price-pill">${fmtNum(s.price)}</span>
        </div>`
      )
      .join("");
  }

  const nw = books.news || {};
  const moodEl = document.getElementById("newsMoodBadge");
  if (moodEl) moodEl.textContent = nw.mood || "暫無快訊";
  const newsEl = document.getElementById("stockNewsList");
  if (newsEl) {
    const nItems = nw.items || [];
    newsEl.innerHTML = nItems.length
      ? nItems
          .map((it) => {
            const tags = (it.keywords || [])
              .map((kw) => `<span class="news-kw kw-${it.tone}">${kw}</span>`)
              .join("");
            const toneIcon = it.tone === "bull" ? "🔥" : it.tone === "bear" ? "⚠️" : "📰";
            const trBadge = it.translated ? `<span class="news-tr-badge">繁中譯</span>` : "";
            const origLine = (state.showNewsOrig && it.title_orig)
              ? `<div class="news-orig">${it.title_orig}</div>`
              : "";
            return `
              <a class="news-item tone-${it.tone}" href="${it.link || "#"}" target="_blank" rel="noopener noreferrer">
                <div class="news-title">${toneIcon} ${trBadge} ${it.title}</div>
                ${origLine}
                <div class="news-meta">
                  <span>${it.publisher || ""} ${it.published ? "・" + it.published : ""}</span>
                  <span class="news-kws">${tags}</span>
                </div>
              </a>`;
          })
          .join("")
      : `<div class="muted-text" style="font-size:12px;padding:10px 0;">目前查無此標的的近期財經新聞。</div>`;
  }

  // Batch 4 EPUB Modules: Volume Profile (POC/VA) & Buffett Value Moat Card
  const vp = books.volume_profile || {};
  const vpPosBadge = document.getElementById("vpPosBadge");
  if (vpPosBadge) vpPosBadge.textContent = vp.position_label || "--";
  const vpKeys = document.getElementById("vpKeyLevels");
  if (vpKeys) {
    vpKeys.innerHTML = vp.available
      ? [
          `<span class="dt-chip">🎯 核心籌碼 POC <b>${fmtNum(vp.poc)}</b></span>`,
          `<span class="dt-chip">🕳️ 低量真空 LVN <b>${fmtNum(vp.lvn)}</b></span>`,
          `<span class="dt-chip">🔺 70%價值上緣 VAH <b>${fmtNum(vp.vah)}</b></span>`,
          `<span class="dt-chip">🔻 70%價值下緣 VAL <b>${fmtNum(vp.val)}</b></span>`,
          `<span class="dt-chip">🌊 10週EMA <b>${fmtNum(vp.ema50)}</b></span>`,
        ].join("")
      : `<span class="muted-text" style="font-size:12px;">資料不足</span>`;
  }
  const vpHist = document.getElementById("vpHistogram");
  if (vpHist) {
    const bins = vp.bins || [];
    vpHist.innerHTML = bins.length
      ? bins
          .map((b) => {
            const cls = b.is_poc ? "is-poc" : b.in_va ? "in-va" : "";
            const curCls = b.is_current ? "is-cur" : "";
            const tag = b.is_poc ? "POC" : b.is_lvn ? "LVN" : b.is_current ? "現價" : "";
            return `
              <div class="vp-row ${curCls}">
                <span class="vp-price">${fmtNum(b.mid)}</span>
                <div class="vp-bar-track">
                  <div class="vp-bar-fill ${cls}" style="width:${Math.max(3, b.vol_rel_pct || 0)}%"></div>
                </div>
                <span class="vp-share">${b.vol_share_pct}% ${tag ? `<b>${tag}</b>` : ""}</span>
              </div>`;
          })
          .join("")
      : "";
  }
  const vpTidal = document.getElementById("vpTidalBadge");
  if (vpTidal) vpTidal.textContent = vp.tidal_label || "--";
  const vpDow = document.getElementById("vpDowBadge");
  if (vpDow) vpDow.textContent = vp.dow_line_label || "--";
  const vpAmtCvd = document.getElementById("vpAmtCvdTags");
  if (vpAmtCvd) {
    vpAmtCvd.innerHTML = `<span>${vp.amt_state || "--"}</span><span>${vp.cvd_label || "--"}</span>`;
  }
  const vpDet = document.getElementById("vpPosDetail");
  if (vpDet) vpDet.textContent = vp.position_detail || "--";
  const vpAbsorb = document.getElementById("vpAbsorbAlert");
  if (vpAbsorb) {
    if (vp.absorption_label) {
      vpAbsorb.textContent = vp.absorption_label;
      vpAbsorb.classList.remove("hidden");
    } else {
      vpAbsorb.classList.add("hidden");
    }
  }
  const vpWilde = document.getElementById("vpWildeAlert");
  if (vpWilde) {
    if (vp.wilde_label) {
      vpWilde.textContent = vp.wilde_label;
      vpWilde.classList.remove("hidden");
    } else {
      vpWilde.classList.add("hidden");
    }
  }

  const bf = books.buffett || {};
  const bfScoreBadge = document.getElementById("bfScoreBadge");
  if (bfScoreBadge) bfScoreBadge.textContent = `價值評分 ${bf.score ?? "--"}/100`;
  const bfGrade = document.getElementById("bfGradeTitle");
  if (bfGrade) bfGrade.textContent = bf.grade || "--";
  const bfGrid = document.getElementById("bfMetricsGrid");
  if (bfGrid) {
    bfGrid.innerHTML = bf.is_etf
      ? `<div class="bf-metric"><span>標的類型</span><strong>低成本分散 ETF</strong></div>
         <div class="bf-metric"><span>年配息殖利率</span><strong class="text-gold">${fmtNum(yieldVal)}%</strong></div>
         <div class="bf-metric"><span>巴菲特核心建議</span><strong>定期定額・長期複利</strong></div>`
      : [
          `<div class="bf-metric"><span>本益比 (P/E)</span><strong>${bf.pe !== null && bf.pe !== undefined ? bf.pe + "x" : "--"}</strong></div>`,
          `<div class="bf-metric"><span>ROE 獲利護城河</span><strong class="${(bf.roe_pct || 0) >= 15 ? "price-up" : ""}">${bf.roe_pct !== null && bf.roe_pct !== undefined ? bf.roe_pct + "%" : "--"}</strong></div>`,
          `<div class="bf-metric"><span>安全邊際 (距均標)</span><strong class="${(bf.safety_margin_pct || 0) >= 10 ? "price-up" : (bf.safety_margin_pct || 0) < 0 ? "price-down" : ""}">${bf.safety_margin_pct !== null && bf.safety_margin_pct !== undefined ? (bf.safety_margin_pct >= 0 ? "+" : "") + bf.safety_margin_pct + "%" : "--"}</strong></div>`,
          `<div class="bf-metric"><span>MJ 毛利率</span><strong>${bf.gross_margin_pct !== null && bf.gross_margin_pct !== undefined ? bf.gross_margin_pct + "%" : "--"}</strong></div>`,
          `<div class="bf-metric"><span>MJ 營業利益率</span><strong>${bf.operating_margin_pct !== null && bf.operating_margin_pct !== undefined ? bf.operating_margin_pct + "%" : "--"}</strong></div>`,
          `<div class="bf-metric"><span>MJ 流動比 / 氣長</span><strong>${bf.current_ratio !== null && bf.current_ratio !== undefined ? bf.current_ratio + "%" : (bf.cash_to_debt_label || "--")}</strong></div>`,
        ].join("");
  }
  const bfChecks = document.getElementById("bfChecksList");
  if (bfChecks) {
    bfChecks.innerHTML = (bf.checks || [])
      .map((c) => `<span class="bf-chk-pill ${c.pass ? "pass" : "warn"}">${c.pass ? "✅" : "⚠️"} ${c.label} (${c.val})</span>`)
      .join("");
  }
  const bfSum = document.getElementById("bfSummary");
  if (bfSum) bfSum.textContent = bf.summary || "--";

  // Batch 5 EPUB Modules: Darvas Box + MA Squeeze + 200MA + Turtle Pyramid
  const dv = books.darvas || {};
  const dvBadge = document.getElementById("dvStatusBadge");
  if (dvBadge) dvBadge.textContent = dv.darvas_status || "--";
  const dvKeys = document.getElementById("dvKeyLevels");
  if (dvKeys) {
    dvKeys.innerHTML = dv.available
      ? [
          `<span class="dt-chip">📦 達瓦斯箱頂 <b>${fmtNum(dv.box_top)}</b></span>`,
          `<span class="dt-chip">🛡️ 達瓦斯箱底 <b>${fmtNum(dv.box_bottom)}</b></span>`,
          `<span class="dt-chip">🚨 箱體移動停損 <b>${fmtNum(dv.darvas_stop)}</b></span>`,
          `<span class="dt-chip">📏 200日牛熊線 <b>${dv.ma200 ? fmtNum(dv.ma200) : "--"}</b></span>`,
        ].join("")
      : `<span class="muted-text" style="font-size:12px;">資料不足</span>`;
  }
  const dvDet = document.getElementById("dvDetailText");
  if (dvDet) dvDet.textContent = dv.darvas_detail || "--";
  const dvTags = document.getElementById("dvExtraTags");
  if (dvTags) {
    dvTags.innerHTML = `<span>🎯 ${dv.ma_squeeze_label || "--"}</span><span>⚖️ ${dv.ma200_label || "--"}</span>`;
  }
  const dvPyr = document.getElementById("dvPyramidList");
  if (dvPyr) {
    dvPyr.innerHTML = (dv.pyramid || [])
      .map(
        (p) => `
        <div class="sell-plan-row">
          <div><strong>${p.step}</strong><small>${p.note}（停損 ${fmtNum(p.stop)}）</small></div>
          <span class="sell-price-pill">${fmtNum(p.price)}</span>
        </div>`
      )
      .join("");
  }

  // Batch 6 Book Modules: Superperformance SEPA/VCP + Shiro Aiba Dual-Direction Chart
  const sa = books.sepa_aiba || {};
  const sepaBadge = document.getElementById("sepaScoreBadge");
  if (sepaBadge) sepaBadge.textContent = `通過 ${sa.sepa_passed ?? "--"}/${sa.sepa_total ?? 8}`;
  const sepaGradeEl = document.getElementById("sepaGradeTitle");
  if (sepaGradeEl) sepaGradeEl.textContent = sa.sepa_grade || "--";
  const sepaGrid = document.getElementById("sepaChecksGrid");
  if (sepaGrid) {
    sepaGrid.innerHTML = (sa.sepa_checks || [])
      .map((c) => `<span class="bf-chk-pill ${c.ok ? "pass" : "warn"}">${c.ok ? "✅" : "○"} ${c.label}</span>`)
      .join("");
  }
  const vcpBadge = document.getElementById("vcpBadge");
  if (vcpBadge) vcpBadge.textContent = sa.vcp_label || "--";
  const rsBadge = document.getElementById("sepaRsBadge");
  if (rsBadge) rsBadge.textContent = `RS 相對強度 ${sa.rs_score ?? "--"}`;
  const vcpDet = document.getElementById("vcpDetailText");
  if (vcpDet) vcpDet.textContent = sa.vcp_detail || "--";

  const aibaNineBadge = document.getElementById("aibaNineBadge");
  if (aibaNineBadge) {
    aibaNineBadge.textContent = `${sa.nine_bar_above ? "站上5MA" : "落5MA下"} 第 ${sa.nine_bar_count ?? "--"} 根`;
  }
  const aibaPpp = document.getElementById("aibaPppText");
  if (aibaPpp) aibaPpp.textContent = sa.ppp_label || "--";
  const aibaBias = document.getElementById("aibaBiasText");
  if (aibaBias) aibaBias.textContent = sa.dual_bias || "--";
  const aibaSig = document.getElementById("aibaSigText");
  if (aibaSig) aibaSig.textContent = sa.aiba_signal || "--";
  const aibaNote = document.getElementById("aibaNineNote");
  if (aibaNote) aibaNote.textContent = sa.nine_bar_note || "--";

  // Batch 7 Book Modules: Chan Theory (纏論) + Ghost's Gift + Livermore Pivot
  const cg = books.chan_ghost || {};
  const chanBadge = document.getElementById("chanSigBadge");
  if (chanBadge) chanBadge.textContent = cg.chan_signal || "--";
  const g3El = document.getElementById("ghostRule3Alert");
  if (g3El) {
    if (cg.ghost_rule3_warning) {
      g3El.textContent = cg.ghost_rule3_warning;
      g3El.classList.remove("hidden");
    } else {
      g3El.classList.add("hidden");
    }
  }
  const chanKeys = document.getElementById("chanKeyLevels");
  if (chanKeys) {
    chanKeys.innerHTML = cg.available
      ? [
          `<span class="dt-chip">🔺 纏論中樞上緣 ZG <b>${fmtNum(cg.zg)}</b></span>`,
          `<span class="dt-chip">🔻 纏論中樞下緣 ZD <b>${fmtNum(cg.zd)}</b></span>`,
          `<span class="dt-chip">👻 幽靈規則1 快平線 <b>${fmtNum(cg.ghost_rule1_stop)}</b></span>`,
          `<span class="dt-chip">🎯 利弗莫爾突破關鍵點 <b>${fmtNum(cg.livermore_pivot)}</b></span>`,
        ].join("")
      : `<span class="muted-text" style="font-size:12px;">資料不足</span>`;
  }
  const chanDet = document.getElementById("chanDetailText");
  if (chanDet) chanDet.textContent = cg.chan_detail || "--";
  const chanTags = document.getElementById("chanMetaTags");
  if (chanTags) {
    chanTags.innerHTML = `<span>${cg.fractal_label || "--"}</span><span>📊 ${cg.divergence_label || "--"}</span>`;
  }
  const ghostSum = document.getElementById("ghostSummaryText");
  if (ghostSum) ghostSum.textContent = cg.ghost_summary || "--";

  // Price Action Context K-line Reversal Detector (Pin Bar / Engulfing / Morning-Evening Star)
  const pa = books.price_action || {};
  const paCtx = document.getElementById("paContextBadge");
  if (paCtx) paCtx.textContent = pa.context_label || "--";
  const paList = document.getElementById("paPatternsList");
  if (paList) {
    const pats = pa.patterns || [];
    paList.innerHTML = pats.length
      ? pats
          .map(
            (p) =>
              `<span class="bf-chk-pill ${p.tone === "bull" ? "pass" : "warn"}">${p.name} (${p.date}) · ${p.credibility}</span>`
          )
          .join("")
      : `<span class="muted-text" style="font-size:11.5px;">近 3 日無極端反轉 K 線組合</span>`;
  }
  const paSum = document.getElementById("paSummaryText");
  if (paSum) paSum.textContent = pa.summary || "--";

  // Batch 8: Institutional SMC (BOS/CHoCH, FVG, OB, Discount/Premium) + 3-Touch + Overextension
  const smc = books.smc_overext || {};
  const smcBadge = document.getElementById("smcStructBadge");
  if (smcBadge) smcBadge.textContent = smc.structure_label || "--";
  const smcFvg = document.getElementById("smcFvgText");
  if (smcFvg) smcFvg.textContent = (smc.fvg && smc.fvg.label) ? `${smc.fvg.label}（${smc.fvg.date}）` : "近期無未回補 FVG 公允價值缺口（價格效率平順）。";
  const smcOb = document.getElementById("smcObText");
  if (smcOb) smcOb.textContent = (smc.order_block && smc.order_block.label) ? `${smc.order_block.label}（${smc.order_block.date}）` : "近期無明確急漲／急跌機構訂單塊 OB。";
  const smcDisc = document.getElementById("smcDiscountText");
  if (smcDisc) smcDisc.textContent = smc.discount_label || "--";
  const smcTouch = document.getElementById("smcTouchText");
  if (smcTouch) smcTouch.textContent = smc.touch_summary || "--";
  const smcExt = document.getElementById("smcOverextText");
  if (smcExt) smcExt.textContent = smc.overext_label || "--";

  // Pre-fill Risk Position Calculator with active stock
  const rcCurrEl = document.getElementById("rcCurrLabel");
  if (rcCurrEl) {
    const prevCurr = rcCurrEl.textContent;
    rcCurrEl.textContent = meta.currency || "CAD";
    if (prevCurr !== rcCurrEl.textContent) {
      document.getElementById("rcCapital").value = meta.currency === "TWD" ? 1000000 : 100000;
    }
  }
  const rcEntryEl = document.getElementById("rcEntry");
  const rcStopEl = document.getElementById("rcStop");
  if (rcEntryEl && quote.close) rcEntryEl.value = quote.close;
  if (rcStopEl) {
    const sugStop = (lv.stop_loss && lv.stop_loss < quote.close) ? lv.stop_loss : (quote.vol_stop_price || (quote.close * 0.92).toFixed(2));
    rcStopEl.value = Number(sugStop).toFixed(2);
  }
  recalcRiskPosition();

  renderCharts(data);
}

function recalcRiskPosition() {
  const cap = Number(document.getElementById("rcCapital")?.value || 0);
  const riskPct = Number(document.getElementById("rcRiskPct")?.value || 1.5);
  const entry = Number(document.getElementById("rcEntry")?.value || 0);
  const stop = Number(document.getElementById("rcStop")?.value || 0);
  const meta = state.currentAnalysis?.meta || { currency: "CAD" };
  const target1 = state.currentAnalysis?.pattern?.levels?.target_1;

  const sharesEl = document.getElementById("rcShares");
  const posEl = document.getElementById("rcPositionAmt");
  const lossEl = document.getElementById("rcMaxLoss");
  const rrEl = document.getElementById("rcRR");
  const warnEl = document.getElementById("rcWarnNote");
  if (!sharesEl) return;

  if (cap <= 0 || entry <= 0 || stop <= 0 || stop >= entry) {
    sharesEl.textContent = "-- 股";
    posEl.textContent = "停損價須低於進場價";
    lossEl.textContent = "--";
    rrEl.textContent = "--";
    if (warnEl) warnEl.classList.add("hidden");
    return;
  }

  const maxRiskAmt = cap * (riskPct / 100.0);
  const riskPerShare = entry - stop;
  const rawShares = Math.floor(maxRiskAmt / riskPerShare);
  const maxAffordShares = Math.floor(cap / entry);
  const shares = Math.min(rawShares, maxAffordShares);
  const posAmt = shares * entry;
  const posPct = (posAmt / cap) * 100.0;
  const actualLoss = shares * riskPerShare;

  sharesEl.textContent = `${shares.toLocaleString("en-US")} 股`;
  posEl.textContent = `${fmtMoney(posAmt, meta.currency)} (${posPct.toFixed(1)}%)`;
  lossEl.textContent = `-${fmtMoney(actualLoss, meta.currency)} (-${riskPct.toFixed(1)}%)`;

  if (target1 && target1 > entry) {
    const rr = (target1 - entry) / riskPerShare;
    rrEl.textContent = `1 : ${rr.toFixed(2)}` + (rr >= 2 ? " ✅" : " ⚠️");
  } else {
    rrEl.textContent = "依月線移動停利";
  }

  if (warnEl) {
    if (posPct > 15.0) {
      warnEl.textContent = `⚠️ 集中度提醒：依此停損距離算出的部位佔總本金 ${posPct.toFixed(1)}%，超過單一個股 15% 安全上限！建議將投入上限壓在 ${fmtMoney(cap * 0.15, meta.currency)}（約 ${Math.floor((cap * 0.15) / entry).toLocaleString("en-US")} 股）以分散風險。`;
      warnEl.classList.remove("hidden");
    } else {
      warnEl.classList.add("hidden");
    }
  }
}

function updateOhlcStrip(item) {
  document.getElementById("ohDate").textContent = item.date || "--";
  document.getElementById("ohOpen").textContent = fmtNum(item.open);
  document.getElementById("ohHigh").textContent = fmtNum(item.high);
  document.getElementById("ohLow").textContent = fmtNum(item.low);
  document.getElementById("ohClose").textContent = fmtNum(item.close);
  document.getElementById("ohVol").textContent = fmtVol(item.volume);
  if (item.ma5 !== undefined) document.getElementById("ohMa5").textContent = fmtNum(item.ma5);
  if (item.ma20 !== undefined) document.getElementById("ohMa20").textContent = fmtNum(item.ma20);
  if (item.ma45 !== undefined && document.getElementById("ohMa45")) document.getElementById("ohMa45").textContent = fmtNum(item.ma45);
  if (item.ma60 !== undefined) document.getElementById("ohMa60").textContent = fmtNum(item.ma60);
  if (item.kd !== undefined) document.getElementById("ohKd").textContent = item.kd;
}

// ---------------------------------------------------------------------------
// Interactive Lightweight Charts (Main K-Line + Volume + 乾坤三線)
// ---------------------------------------------------------------------------
function makeChartOptions(container, height, isIntraday = false) {
  return {
    width: container.clientWidth || 800,
    height,
    layout: {
      background: { color: "#0a101d" },
      textColor: "#94a3b8",
      fontSize: 11,
    },
    grid: {
      vertLines: { color: "rgba(37, 53, 82, 0.45)" },
      horzLines: { color: "rgba(37, 53, 82, 0.45)" },
    },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    rightPriceScale: { borderColor: "#253552" },
    timeScale: { borderColor: "#253552", timeVisible: !!isIntraday, secondsVisible: false },
  };
}

function renderCharts(data) {
  if (typeof LightweightCharts === "undefined") {
    document.getElementById("mainChart").innerHTML =
      `<div style="padding:30px;text-align:center;color:#94a3b8;">圖表元件載入中或目前離線，無法載入 Lightweight Charts CDN。</div>`;
    return;
  }

  // Clear old charts
  [mainChart, volChart, qkChart, mfChart].forEach((c) => {
    if (c) c.remove();
  });
  mainChart = null;
  volChart = null;
  qkChart = null;
  mfChart = null;

  const mainEl = document.getElementById("mainChart");
  const volEl = document.getElementById("volChart");
  const qkEl = document.getElementById("qkChart");
  const mfEl = document.getElementById("mfChart");
  const volWrap = document.getElementById("subchartVolWrap");
  const qkWrap = document.getElementById("subchartQkWrap");
  const mfWrap = document.getElementById("subchartMfWrap");
  mainEl.innerHTML = "";
  volEl.innerHTML = "";
  qkEl.innerHTML = "";
  if (mfEl) mfEl.innerHTML = "";

  const subCount = state.subchartCount;
  if (volWrap) volWrap.classList.toggle("hidden", subCount < 1);
  if (qkWrap) qkWrap.classList.toggle("hidden", subCount < 2);
  const mfData = data.books && data.books.main_force;
  const showMf = !!(state.toggles.mainForce && mfData && mfData.available && mfData.spread_series && mfData.spread_series.length >= 5 && !data.is_intraday);
  if (mfWrap) mfWrap.classList.toggle("hidden", !showMf);

  const colors = getColors();
  const { series, pattern, markers, quote } = data;
  const isIntraday = !!data.is_intraday;

  // Floating On-Chart Pattern Banner (like Shawn's [確立型態] / [觀察] pill)
  const bannerEl = document.getElementById("chartPatternBanner");
  if (bannerEl) {
    if (state.toggles.pattern && pattern && pattern.banner_text) {
      bannerEl.textContent = pattern.banner_text;
      bannerEl.className = `chart-pattern-banner tone-${pattern.pattern_tone || "neutral"}`;
    } else {
      bannerEl.classList.add("hidden");
    }
  }

  // 1. Main Candlestick Chart (auto-expands when subcharts are collapsed)
  const mainH = subCount === 0 ? 480 : subCount === 1 ? 410 : 360;
  mainEl.style.height = `${mainH}px`;
  mainChart = LightweightCharts.createChart(mainEl, makeChartOptions(mainEl, mainH, isIntraday));
  mainChart._containerEl = mainEl;

  const candleSeries = mainChart.addCandlestickSeries({
    upColor: colors.up,
    downColor: colors.down,
    borderUpColor: colors.up,
    borderDownColor: colors.down,
    wickUpColor: colors.up,
    wickDownColor: colors.down,
  });

  // Optional 乾坤 4-color K-bar coloring
  const regimeColors = {
    bull: colors.up,
    bear: colors.down,
    rebound: "#c084fc",
    neutral: "#64748b",
  };
  const candleData = series.candles.map((c) => {
    if (!state.toggles.qkColor) {
      return { time: c.time, open: c.open, high: c.high, low: c.low, close: c.close };
    }
    const col = regimeColors[c.regime] || "#64748b";
    return {
      time: c.time,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
      color: col,
      borderColor: col,
      wickColor: col,
    };
  });
  candleSeries.setData(candleData);

  // Moving Averages (including 神秘 45MA in teal dashed)
  if (state.toggles.ma) {
    const sMa5 = mainChart.addLineSeries({ color: "#facc15", lineWidth: 1.4, priceLineVisible: false, lastValueVisible: false });
    const sMa20 = mainChart.addLineSeries({ color: "#38bdf8", lineWidth: 1.8, priceLineVisible: false, lastValueVisible: false });
    const sMa45 = mainChart.addLineSeries({ color: "#14b8a6", lineWidth: 1.6, lineStyle: LightweightCharts.LineStyle.Dashed, priceLineVisible: false, lastValueVisible: false });
    const sMa60 = mainChart.addLineSeries({ color: "#c084fc", lineWidth: 1.8, priceLineVisible: false, lastValueVisible: false });
    sMa5.setData(series.ma5);
    sMa20.setData(series.ma20);
    if (series.ma45 && series.ma45.length) sMa45.setData(series.ma45);
    sMa60.setData(series.ma60);
    mainSeriesMap = { candleSeries, sMa5, sMa20, sMa45, sMa60 };
  } else {
    mainSeriesMap = { candleSeries };
  }

  // Deduplicated Price Line helper (prevents overlapping horizontal labels)
  const drawnPrices = [];
  const addLineUnique = (price, opts) => {
    if (price === null || price === undefined || Number.isNaN(Number(price))) return;
    const p = Number(price);
    const clash = drawnPrices.some((x) => Math.abs(x - p) / Math.max(Math.abs(p), 1e-6) < 0.008);
    if (clash) return;
    drawnPrices.push(p);
    candleSeries.createPriceLine({ price: p, axisLabelVisible: true, ...opts });
  };

  // Mode A: 📐 型態 (ZigZag structure + Neckline + 1x/2x targets + Stop + Trendline)
  if (state.toggles.pattern && pattern) {
    if (pattern.zigzag && pattern.zigzag.length >= 2) {
      const zzLine = mainChart.addLineSeries({
        color: "rgba(148, 163, 184, 0.72)",
        lineWidth: 1.5,
        priceLineVisible: false,
        lastValueVisible: false,
      });
      zzLine.setData(pattern.zigzag);
    }

    const lv = pattern.levels || {};
    if (lv.neckline) {
      addLineUnique(lv.neckline, {
        color: "#ef4444",
        lineWidth: 1.5,
        lineStyle: LightweightCharts.LineStyle.Solid,
        title: "頸線",
      });
    }
    if (lv.target_1) {
      addLineUnique(lv.target_1, {
        color: "#facc15",
        lineWidth: 1.4,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "1倍滿足",
      });
    }
    if (lv.target_2) {
      addLineUnique(lv.target_2, {
        color: "#f59e0b",
        lineWidth: 1.2,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "2倍滿足",
      });
    }
    if (lv.resistance) {
      addLineUnique(lv.resistance, {
        color: "#fb923c",
        lineWidth: 1.2,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "前高壓力",
      });
    }
    if (lv.stop_loss) {
      addLineUnique(lv.stop_loss, {
        color: "#f87171",
        lineWidth: 1.4,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "停損防守",
      });
    }
    if (pattern.trendline && pattern.trendline.start_time && pattern.trendline.end_time) {
      const tl = mainChart.addLineSeries({
        color: pattern.trendline.direction === "up" ? "rgba(56,189,248,0.75)" : "rgba(251,146,60,0.8)",
        lineWidth: 1.8,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        priceLineVisible: false,
        lastValueVisible: false,
      });
      tl.setData([
        { time: pattern.trendline.start_time, value: pattern.trendline.start_value },
        { time: pattern.trendline.end_time, value: pattern.trendline.end_value },
      ]);
    }
  }

  // Mode B: 🧭 主控 (Main Control levels: 多生線 / 空頸線 / 翻多壓 / 箱底線)
  if (state.toggles.control && pattern && pattern.control_levels) {
    const cl = pattern.control_levels;
    if (cl.bull_life_line) {
      addLineUnique(cl.bull_life_line, {
        color: "#22c55e",
        lineWidth: 1.3,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "多生線",
      });
    }
    if (cl.bear_neckline) {
      addLineUnique(cl.bear_neckline, {
        color: "#f43f5e",
        lineWidth: 1.3,
        lineStyle: LightweightCharts.LineStyle.Solid,
        title: "空頸線",
      });
    }
    if (cl.flip_bull_res) {
      addLineUnique(cl.flip_bull_res, {
        color: "#fb923c",
        lineWidth: 1.2,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "翻多壓",
      });
    }
    if (cl.box_floor) {
      addLineUnique(cl.box_floor, {
        color: "#38bdf8",
        lineWidth: 1.2,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "箱底線",
      });
    }
  }

  // Mode C: 📊 POC籌碼 (Volume at Price POC & 70% Value Area from 《我靠交易賺大錢》)
  const vpPlot = data.books && data.books.volume_profile;
  if (state.toggles.poc && vpPlot && vpPlot.available) {
    if (vpPlot.poc) {
      addLineUnique(vpPlot.poc, {
        color: "#eab308",
        lineWidth: 2,
        lineStyle: LightweightCharts.LineStyle.Solid,
        title: "POC籌碼核心",
      });
    }
    if (vpPlot.vah) {
      addLineUnique(vpPlot.vah, {
        color: "rgba(56, 189, 248, 0.7)",
        lineWidth: 1.1,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "價值區上緣",
      });
    }
    if (vpPlot.val) {
      addLineUnique(vpPlot.val, {
        color: "rgba(56, 189, 248, 0.7)",
        lineWidth: 1.1,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "價值區下緣",
      });
    }
  }

  // Mode D: 📦 達瓦斯箱 (Darvas Box Top & Bottom from 《我如何在股市賺到200萬美元》)
  const dvPlot = data.books && data.books.darvas;
  if (state.toggles.darvas && dvPlot && dvPlot.available) {
    if (dvPlot.box_top) {
      addLineUnique(dvPlot.box_top, {
        color: "#a855f7",
        lineWidth: 1.8,
        lineStyle: LightweightCharts.LineStyle.Solid,
        title: "達瓦斯箱頂",
      });
    }
    if (dvPlot.box_bottom) {
      addLineUnique(dvPlot.box_bottom, {
        color: "#ec4899",
        lineWidth: 1.6,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "達瓦斯箱底",
      });
    }
  }

  // Mode E: 🔮 纏論中樞 (Chan Theory Hub ZG / ZD from 《纏論解析》)
  const cgPlot = data.books && data.books.chan_ghost;
  if (state.toggles.chan && cgPlot && cgPlot.available) {
    if (cgPlot.zg) {
      addLineUnique(cgPlot.zg, {
        color: "#22d3ee",
        lineWidth: 1.6,
        lineStyle: LightweightCharts.LineStyle.Solid,
        title: "纏論ZG",
      });
    }
    if (cgPlot.zd) {
      addLineUnique(cgPlot.zd, {
        color: "#06b6d4",
        lineWidth: 1.6,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "纏論ZD",
      });
    }
  }

  // Mode F: 🏛️ SMC聰明錢 (Active FVG / Order Block / LVN Vacuum Zone)
  const smcPlot = data.books && data.books.smc_overext;
  if (state.toggles.smc) {
    if (smcPlot && smcPlot.fvg) {
      addLineUnique(smcPlot.fvg.high, {
        color: smcPlot.fvg.type === "bull" ? "#34d399" : "#fb7185",
        lineWidth: 1.3,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "FVG上緣",
      });
      addLineUnique(smcPlot.fvg.low, {
        color: smcPlot.fvg.type === "bull" ? "#34d399" : "#fb7185",
        lineWidth: 1.3,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "FVG下緣",
      });
    }
    if (smcPlot && smcPlot.order_block) {
      const obMid = (Number(smcPlot.order_block.high) + Number(smcPlot.order_block.low)) / 2;
      addLineUnique(obMid, {
        color: "#818cf8",
        lineWidth: 1.6,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        title: "機構OB",
      });
    }
    if (vpPlot && vpPlot.lvn) {
      addLineUnique(vpPlot.lvn, {
        color: "#f472b6",
        lineWidth: 1.4,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        title: "LVN真空",
      });
    }
  }

  // Combined Non-Overlapping Markers (去蕪存菁: merges Pattern pivots + Control signals without clashes)
  const mergedMarkers = [];
  const usedTimes = new Set();
  const markerColor = (kind) => {
    switch (kind) {
      case "golden_buy": return "#f59e0b";
      case "spring_buy":
      case "spring":
      case "breakout":
      case "pivot_bull":
      case "pullback_buy": return colors.up;
      case "fakeout_sell":
      case "fakeout":
      case "breakdown":
      case "pivot_bear":
      case "break_ma20": return colors.down;
      case "rebound_short": return "#c084fc";
      case "trim": return "#fb923c";
      case "short_cover": return "#22d3ee";
      default: return "#94a3b8";
    }
  };

  if (state.toggles.pattern && pattern && Array.isArray(pattern.pattern_markers)) {
    pattern.pattern_markers.forEach((m) => {
      usedTimes.add(String(m.time));
      mergedMarkers.push({
        time: m.time,
        position: m.position,
        shape: m.shape,
        text: m.text,
        color: markerColor(m.kind),
      });
    });
  }
  if (state.toggles.control && Array.isArray(markers)) {
    markers.forEach((m) => {
      if (usedTimes.has(String(m.time))) return;
      usedTimes.add(String(m.time));
      mergedMarkers.push({
        time: m.time,
        position: m.position,
        shape: m.shape,
        text: m.text,
        color: markerColor(m.kind),
      });
    });
  }
  if (mergedMarkers.length) {
    mergedMarkers.sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
    candleSeries.setMarkers(mergedMarkers);
  }

  // Optional Fibonacci Support (費波支撐) & Rebound (費波反彈)
  if (state.toggles.fibSup && pattern && pattern.fib_support) {
    pattern.fib_support.forEach((f) => {
      addLineUnique(f.price, {
        color: "rgba(56, 189, 248, 0.72)",
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.SparseDotted,
        title: `支撐 ${f.ratio}`,
      });
    });
  }
  if (state.toggles.fibReb && pattern && pattern.fib_rebound) {
    pattern.fib_rebound.forEach((f) => {
      addLineUnique(f.price, {
        color: "rgba(250, 204, 21, 0.72)",
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.SparseDotted,
        title: `反彈 ${f.ratio}`,
      });
    });
  }

  const charts = [mainChart];

  // 2. Volume Sub-Chart (shown when subchartCount >= 1)
  if (subCount >= 1) {
    volChart = LightweightCharts.createChart(volEl, makeChartOptions(volEl, 125, isIntraday));
    volChart._containerEl = volEl;
    const volSeries = volChart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceLineVisible: false,
    });
    volSeries.setData(
      series.volumes.map((v) => ({
        time: v.time,
        value: v.value,
        color: v.is_up ? colors.upSoft : colors.downSoft,
      }))
    );
    if (quote.choke_vol) {
      volSeries.createPriceLine({
        price: quote.choke_vol,
        color: "#22d3ee",
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        axisLabelVisible: true,
        title: "窒息量",
      });
    }
    if (quote.stop_drop_vol) {
      volSeries.createPriceLine({
        price: quote.stop_drop_vol,
        color: "#f59e0b",
        lineWidth: 1,
        lineStyle: LightweightCharts.LineStyle.Dotted,
        axisLabelVisible: true,
        title: "止跌量",
      });
    }
    charts.push(volChart);
  }

  // 3. 乾坤三線 Sub-Chart (shown when subchartCount >= 2)
  if (subCount >= 2) {
    qkChart = LightweightCharts.createChart(qkEl, makeChartOptions(qkEl, 125, isIntraday));
    qkChart._containerEl = qkEl;
    const sTrend = qkChart.addLineSeries({ color: "#facc15", lineWidth: 1.8, priceLineVisible: false, lastValueVisible: false });
    const sChip = qkChart.addLineSeries({ color: "#22d3ee", lineWidth: 1.6, priceLineVisible: false, lastValueVisible: false });
    const sMom = qkChart.addLineSeries({ color: "#c084fc", lineWidth: 1.6, priceLineVisible: false, lastValueVisible: false });
    sTrend.setData(series.trend);
    sChip.setData(series.chip);
    sMom.setData(series.momentum);
    sTrend.createPriceLine({
      price: 0,
      color: "rgba(255,255,255,0.45)",
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: "0軸",
    });
    charts.push(qkChart);
  }

  // 4. 《用兩個指標破解主力思維》多空趨勢線 vs 20日主力脈動線
  if (showMf && mfEl) {
    mfChart = LightweightCharts.createChart(mfEl, makeChartOptions(mfEl, 130, false));
    mfChart._containerEl = mfEl;
    const sSpread = mfChart.addLineSeries({ color: "#38bdf8", lineWidth: 2.0, priceLineVisible: false, lastValueVisible: true });
    const sPulse = mfChart.addLineSeries({ color: "#f59e0b", lineWidth: 1.8, priceLineVisible: false, lastValueVisible: true });
    sSpread.setData(mfData.spread_series);
    sPulse.setData(mfData.pulse_series);
    sSpread.createPriceLine({
      price: 0,
      color: "rgba(255,255,255,0.5)",
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: "0軸(大盤)",
    });
    charts.push(mfChart);
  }

  // Fit content & sync time scales across visible charts
  charts.forEach((c) => c.timeScale().fitContent());
  charts.forEach((src) => {
    src.timeScale().subscribeVisibleLogicalRangeChange((range) => {
      if (isSyncingRange || !range) return;
      isSyncingRange = true;
      charts.forEach((dst) => {
        if (dst !== src) dst.timeScale().setVisibleLogicalRange(range);
      });
      isSyncingRange = false;
    });
  });

  // Crosshair hover OHLCV readout
  const labelMap = new Map(series.candles.map((c) => [c.time, c.label || String(c.time)]));
  const volMap = new Map(series.volumes.map((v) => [v.time, v.value]));
  const ma5Map = new Map(series.ma5.map((x) => [x.time, x.value]));
  const ma20Map = new Map(series.ma20.map((x) => [x.time, x.value]));
  const ma45Map = new Map((series.ma45 || []).map((x) => [x.time, x.value]));
  const ma60Map = new Map(series.ma60.map((x) => [x.time, x.value]));
  mainChart.subscribeCrosshairMove((param) => {
    if (!param || !param.time) return;
    const bar = param.seriesData.get(candleSeries);
    if (!bar) return;
    updateOhlcStrip({
      date: labelMap.get(param.time) || String(param.time),
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
      volume: volMap.get(param.time),
      ma5: ma5Map.get(param.time),
      ma20: ma20Map.get(param.time),
      ma45: ma45Map.get(param.time),
      ma60: ma60Map.get(param.time),
    });
  });
}

// ---------------------------------------------------------------------------
// View Top5: Daily Top 5 Quality Stocks (北極星每日 5 檔精選)
// ---------------------------------------------------------------------------
async function loadDailyTop5(forceRefresh = false) {
  showBanner(
    "top5Status",
    forceRefresh
      ? "正在即時重新掃描加股、美股、台股共 45 檔標的並計算 100 分評比（約 4～8 秒）..."
      : "正在為您計算今日前 5 檔優質股評分..."
  );
  try {
    const qs = new URLSearchParams({
      market: state.top5Market,
      style: state.top5Style,
      asset_type: state.top5Asset,
      price_range: state.top5Price,
      force: forceRefresh ? "1" : "0",
    });
    const res = await fetch(`/api/daily-top5?${qs.toString()}`);
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    state.top5Data = data;
    showBanner("top5Status", "");
    renderDailyTop5(data);
  } catch (err) {
    showBanner("top5Status", "每日精選載入失敗：" + err.message, true);
  }
}

function renderDailyTop5(data) {
  const dateBadge = document.getElementById("top5DateBadge");
  if (dateBadge) dateBadge.textContent = `📅 ${data.as_of_date} 今日精選`;

  const sumEl = document.getElementById("top5Summary");
  if (sumEl) {
    sumEl.textContent = "🧭 " + (data.market_summary || "");
    sumEl.classList.remove("hidden");
  }

  const grid = document.getElementById("top5Grid");
  const picks = data.picks || [];
  if (!picks.length) {
    grid.innerHTML = `<div class="muted-text" style="padding:20px;">目前篩選條件下沒有符合的標的。</div>`;
    return;
  }

  const medals = ["🥇", "🥈", "🥉", "🏅", "🏅"];
  grid.innerHTML = picks
    .map((it) => {
      const flag = it.market === "CA" ? "🇨🇦" : it.market === "TW" ? "🇹🇼" : "🇺🇸";
      const isUp = (it.change_pct || 0) >= 0;
      const sign = isUp ? "+" : "";
      const ret20Up = (it.ret_20d_pct || 0) >= 0;
      const isFav = state.favorites.includes(it.symbol);
      const score = it.active_score || 0;
      const scoreCls = score >= 80 ? "score-hi" : score >= 65 ? "score-mid" : "score-low";
      const bd = it.breakdown || {};
      const dims = ["long_term", "qiankun", "volume_regime", "position", "pattern"]
        .map((k) => bd[k])
        .filter(Boolean);
      const plan = it.plan || {};

      return `
        <article class="top5-card rank-${it.rank}">
          <div class="t5-header">
            <div class="t5-title-group">
              <div class="t5-rank-row">
                <span class="t5-rank-badge">${medals[it.rank - 1] || "🏅"} TOP ${it.rank}</span>
                <span class="market-badge">${flag} ${it.market}</span>
                <span class="cat-badge">${it.is_etf ? "ETF" : "個股"}</span>
                <span class="date-badge">${it.date}</span>
              </div>
              <div class="t5-name-row">
                <h3>${it.name}</h3>
                <span class="symbol-tag">${it.symbol}</span>
              </div>
              <p class="t5-intro beginner-only">${it.beginner_note || ""}</p>
            </div>
            <div class="t5-score-box ${scoreCls}">
              <span class="t5-score-label">北極星總分</span>
              <strong class="t5-score-num">${score}</strong>
              <span class="t5-score-max">/ 100</span>
            </div>
          </div>

          <div class="t5-price-strip">
            <div>
              <span class="muted-text" style="font-size:12px;">最新收盤</span>
              <div class="t5-price-main">${it.currency} ${fmtNum(it.price)}
                <span class="${isUp ? "price-up" : "price-down"}" style="font-size:13px;font-weight:700;margin-left:6px;">
                  ${sign}${fmtNum(it.change_pct)}%
                </span>
              </div>
            </div>
            <div class="t5-mini-stats">
              <span>近20日 <b class="${ret20Up ? "price-up" : "price-down"}">${ret20Up ? "+" : ""}${fmtNum(it.ret_20d_pct, 1)}%</b></span>
              <span>乾坤力道 <b>${it.qk_score >= 0 ? "+" : ""}${it.qk_score}</b></span>
              <span>vs大盤 <b>${it.mainforce_spread !== null && it.mainforce_spread !== undefined ? (it.mainforce_spread >= 0 ? "+" : "") + fmtNum(it.mainforce_spread, 1) : "--"}</b></span>
              <span>顏值 <b>${it.beauty_score ?? "--"}/100</b></span>
              <span>型態 <b>${it.pattern_name}</b></span>
              <span>殖利率 <b>${it.dividend_yield_pct > 0 ? fmtNum(it.dividend_yield_pct) + "%" : "無配息"}</b></span>
            </div>
          </div>

          <div class="t5-bars">
            ${dims
              .map((d) => {
                const pct = Math.min(100, Math.round((d.score / Math.max(d.max, 1)) * 100));
                return `
                  <div class="t5-bar-item">
                    <div class="t5-bar-head">
                      <span>${d.label}</span>
                      <b>${d.score}/${d.max}</b>
                    </div>
                    <div class="t5-bar-track">
                      <div class="t5-bar-fill" style="width:${pct}%"></div>
                    </div>
                  </div>`;
              })
              .join("")}
          </div>

          <div class="t5-reasons">
            <div class="t5-reasons-title">💡 今日入選理由</div>
            <ul>
              ${(it.reasons || []).map((r) => `<li>${r}</li>`).join("")}
            </ul>
          </div>

          <div class="t5-plan-strip">
            <div><span>👀 觀察進場區</span><strong>${plan.entry_zone || "--"}</strong></div>
            <div><span>🚨 防守停損</span><strong class="text-danger">${plan.stop_loss ? fmtNum(plan.stop_loss) : "--"}</strong></div>
            <div><span>🎯 1倍目標</span><strong class="text-gold">${plan.target_1 ? fmtNum(plan.target_1) : "沿月線續抱"}</strong></div>
            <div><span>⚖️ 風險報酬比</span><strong>${plan.risk_reward ? "1 : " + plan.risk_reward : "依紀律操作"}</strong></div>
          </div>

          <div class="t5-footer">
            <span class="wl-verdict-pill">${it.verdict.title}</span>
            <div class="t5-actions">
              <button class="btn-ghost btn-xs t5-fav-btn" data-sym="${it.symbol}">${isFav ? "★ 已收藏" : "☆ 加入自選"}</button>
              <button class="btn-primary btn-xs t5-open-btn" data-sym="${it.symbol}">📊 查看 K 線詳情 →</button>
            </div>
          </div>
        </article>`;
    })
    .join("");

  grid.querySelectorAll(".t5-open-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchView("radar");
      loadAnalysis(btn.dataset.sym);
    });
  });

  grid.querySelectorAll(".t5-fav-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sym = btn.dataset.sym;
      if (state.favorites.includes(sym)) {
        state.favorites = state.favorites.filter((s) => s !== sym);
        btn.textContent = "☆ 加入自選";
      } else {
        state.favorites.push(sym);
        btn.textContent = "★ 已收藏";
      }
      localStorage.setItem("mt_favorites", JSON.stringify(state.favorites));
      renderSidebar();
      if (sym === state.activeSymbol) updateFavButton();
    });
  });
}

// ---------------------------------------------------------------------------
// View 2: Dual-Market Watchlist Radar
// ---------------------------------------------------------------------------
async function loadWatchlist(forceRefresh = false) {
  showBanner("watchlistStatus", "正在平行掃描加拿大股票/ETF 與台股的最新多空狀態（約 3～6 秒）...");
  try {
    const syms = allCatalogItems().map((x) => x.symbol).join(",");
    const res = await fetch(`/api/watchlist?symbols=${encodeURIComponent(syms)}${forceRefresh ? "&_=" + Date.now() : ""}`);
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    state.wlItems = data.items || [];
    state.wlItems.forEach((it) => {
      state.latestPrices[it.symbol] = {
        price: it.price,
        change_pct: it.change_pct,
        currency: it.currency,
        name: it.name,
      };
    });
    renderSidebar();
    showBanner("watchlistStatus", "");
    renderWatchlistGrid();
  } catch (err) {
    showBanner("watchlistStatus", "掃描失敗：" + err.message, true);
  }
}

function renderWatchlistGrid() {
  let items = [...state.wlItems];
  if (state.wlCat === "fav") {
    items = items.filter((x) => state.favorites.includes(x.symbol));
  } else if (state.wlCat === "liquid_trend") {
    items = items.filter((x) => x.is_liquid_trend);
  } else if (state.wlCat === "bull_only") {
    items = items.filter((x) => x.verdict.code === "strong_bull" || x.verdict.code === "bull");
  } else if (state.wlCat !== "all") {
    items = items.filter((x) => x.category === state.wlCat);
  }

  if (state.wlPrice === "1-10") {
    items = items.filter((x) => x.price !== null && x.price >= 1 && x.price <= 10);
  } else if (state.wlPrice === "20-50") {
    items = items.filter((x) => x.price !== null && x.price >= 20 && x.price <= 50);
  }

  if (state.wlSort === "qk_desc") items.sort((a, b) => b.qk_score - a.qk_score || (b.change_pct || 0) - (a.change_pct || 0));
  else if (state.wlSort === "yield_desc") items.sort((a, b) => (b.dividend_yield_pct || 0) - (a.dividend_yield_pct || 0));
  else if (state.wlSort === "qk_asc") items.sort((a, b) => a.qk_score - b.qk_score);
  else if (state.wlSort === "chg_desc") items.sort((a, b) => (b.change_pct || 0) - (a.change_pct || 0));
  else if (state.wlSort === "market") items.sort((a, b) => a.category.localeCompare(b.category));

  const grid = document.getElementById("watchlistGrid");
  if (!items.length) {
    grid.innerHTML = `<div class="muted-text" style="padding:20px;">目前篩選條件下沒有標的。</div>`;
    return;
  }

  grid.innerHTML = items
    .map((it) => {
      const flag = it.market === "CA" ? "🇨🇦" : it.market === "TW" ? "🇹🇼" : "🌐";
      const isUp = (it.change_pct || 0) >= 0;
      const sign = isUp ? "+" : "";
      const b = it.qk_badges;
      return `
        <div class="wl-card" data-sym="${it.symbol}">
          <div class="wl-card-top">
            <div>
              <div class="wl-name">${flag} ${it.short_name || it.name}</div>
              <div class="wl-sub">${it.symbol} ・ ${it.pattern_name}</div>
            </div>
            <div class="wl-price-col">
              <div class="wl-price">${it.currency} ${fmtNum(it.price)}</div>
              <div class="${isUp ? "price-up" : "price-down"}" style="font-size:12px;font-weight:700;">
                ${sign}${fmtNum(it.change_pct)}%
              </div>
            </div>
          </div>
          <div class="wl-yield-row">
            <span>💵 近12月殖利率：<b>${it.dividend_yield_pct > 0 ? fmtNum(it.dividend_yield_pct) + "%" : "無配息"}</b></span>
            <span>${it.payout_frequency || "--"}</span>
          </div>
          <div class="wl-pills">
            <span class="qk-pill ${b.trend.tone}">趨勢 ${b.trend.label}</span>
            <span class="qk-pill ${b.chip.tone}">籌碼 ${b.chip.label}</span>
            <span class="qk-pill ${b.momentum.tone}">動能 ${b.momentum.label}</span>
          </div>
          <div class="wl-bottom">
            <span class="wl-verdict-pill">${it.verdict.title}</span>
            <span class="wl-score-badge">力道 ${it.qk_score >= 0 ? "+" : ""}${it.qk_score}</span>
          </div>
        </div>`;
    })
    .join("");

  grid.querySelectorAll(".wl-card").forEach((el) => {
    el.addEventListener("click", () => {
      switchView("radar");
      loadAnalysis(el.dataset.sym);
    });
  });
}

// ---------------------------------------------------------------------------
// View 3: 1-Year / 3-Year Big-Data Backtest
// ---------------------------------------------------------------------------
async function loadBacktest() {
  const sym = document.getElementById("btSymbolSelect").value || state.activeSymbol;
  showBanner("btStatus", `正在回測 ${sym} 過去 ${state.btYears} 年真實歷史交易紀錄...`);
  document.getElementById("btTakeaway").classList.add("hidden");

  try {
    const res = await fetch(
      `/api/backtest?symbol=${encodeURIComponent(sym)}&years=${state.btYears}&filter_sideways=${state.btFilterSideways ? 1 : 0}`
    );
    const data = await res.json();
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    showBanner("btStatus", "");
    renderBacktest(data);
  } catch (err) {
    showBanner("btStatus", "回測失敗：" + err.message, true);
  }
}

function renderBacktest(data) {
  const s = data.summary;
  const take = document.getElementById("btTakeaway");
  take.textContent = "💡 回測結論（新手必讀）：" + data.beginner_takeaway;
  take.classList.remove("hidden");

  document.getElementById("btRangeLabel").textContent = `${data.meta.name} (${data.meta.symbol}) ｜ ${data.start_date} ～ ${data.end_date}`;

  const kpis = [
    {
      label: "乾坤策略總報酬",
      val: `${s.strategy_return_pct >= 0 ? "+" : ""}${fmtNum(s.strategy_return_pct)}%`,
      sub: `最大回撤 ${fmtNum(s.strategy_max_drawdown_pct)}%`,
      cls: s.strategy_return_pct >= 0 ? "price-up" : "price-down",
    },
    {
      label: "單純買進持有 (Buy & Hold)",
      val: `${s.buy_hold_return_pct >= 0 ? "+" : ""}${fmtNum(s.buy_hold_return_pct)}%`,
      sub: `最大回撤 ${fmtNum(s.buy_hold_max_drawdown_pct)}%`,
      cls: s.buy_hold_return_pct >= 0 ? "price-up" : "price-down",
    },
    {
      label: "策略整體勝率",
      val: `${fmtNum(s.win_rate_pct, 1)}%`,
      sub: `共完成 ${s.total_trades} 筆進出`,
      cls: "",
    },
    {
      label: "平均單筆報酬",
      val: `${s.avg_trade_return_pct >= 0 ? "+" : ""}${fmtNum(s.avg_trade_return_pct)}%`,
      sub: `均賺 ${fmtNum(s.avg_win_pct)}% / 均虧 ${fmtNum(s.avg_loss_pct)}%`,
      cls: s.avg_trade_return_pct >= 0 ? "price-up" : "price-down",
    },
    {
      label: "夏普比率 / 獲利因子",
      val: `${s.sharpe_ratio !== undefined ? fmtNum(s.sharpe_ratio, 2) : "--"} / ${s.profit_factor !== undefined ? fmtNum(s.profit_factor, 2) : "--"}`,
      sub: s.alpha_vs_benchmark_pct !== null && s.alpha_vs_benchmark_pct !== undefined
        ? `相對大盤 Alpha ${s.alpha_vs_benchmark_pct >= 0 ? "+" : ""}${fmtNum(s.alpha_vs_benchmark_pct, 1)}%`
        : "已扣除 0.3% 來回成本",
      cls: (s.sharpe_ratio || 0) >= 1 ? "price-up" : "text-accent",
    },
    {
      label: "趨勢盤 vs 橫盤勝率",
      val: `${s.trend_win_rate_pct !== null ? s.trend_win_rate_pct + "%" : "--"} vs ${s.sideways_win_rate_pct !== null ? s.sideways_win_rate_pct + "%" : "--"}`,
      sub: `趨勢 ${s.trend_trades} 筆 / 橫盤 ${s.sideways_trades} 筆`,
      cls: "text-accent",
    },
  ];

  document.getElementById("btKpiGrid").innerHTML = kpis
    .map(
      (k) => `
      <div class="kpi-card">
        <div class="kpi-label">${k.label}</div>
        <div class="kpi-val ${k.cls}">${k.val}</div>
        <div class="kpi-sub">${k.sub}</div>
      </div>`
    )
    .join("");

  // Equity Curve Chart
  const el = document.getElementById("btChart");
  if (btChart) btChart.remove();
  el.innerHTML = "";
  if (typeof LightweightCharts !== "undefined") {
    btChart = LightweightCharts.createChart(el, makeChartOptions(el, 300));
    btChart._containerEl = el;
    const stratLine = btChart.addLineSeries({ color: "#38bdf8", lineWidth: 2.2, title: "乾坤策略%" });
    const bhLine = btChart.addLineSeries({ color: "#94a3b8", lineWidth: 1.6, lineStyle: LightweightCharts.LineStyle.Dashed, title: "買進持有%" });
    stratLine.setData(data.equity_curve.map((p) => ({ time: p.time, value: p.strategy })));
    bhLine.setData(data.equity_curve.map((p) => ({ time: p.time, value: p.buy_hold })));
    btChart.timeScale().fitContent();
  }

  // Trade history table
  const tbody = document.getElementById("btTradesBody");
  if (!data.trades.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted-text">此期間內尚未觸發已平倉交易。</td></tr>`;
    return;
  }
  tbody.innerHTML = data.trades
    .map((t) => {
      const cls = t.return_pct >= 0 ? "price-up" : "price-down";
      return `
        <tr>
          <td>${t.entry_date}</td>
          <td>${t.exit_date}</td>
          <td>${fmtNum(t.entry_price)}</td>
          <td>${fmtNum(t.exit_price)}</td>
          <td class="${cls}" style="font-weight:700;">${t.return_pct >= 0 ? "+" : ""}${fmtNum(t.return_pct)}%</td>
          <td>${t.market_regime}</td>
          <td>${t.reason}</td>
        </tr>`;
    })
    .join("");
}

// ---------------------------------------------------------------------------
// View 4: Dual-Currency Paper Trading Ledger (CAD $100k / TWD $1M)
// ---------------------------------------------------------------------------
async function updatePaperTicketPrice() {
  const sym = document.getElementById("paperSymbolSelect").value;
  if (!sym) return;
  const cached = state.latestPrices[sym];
  if (cached) {
    document.getElementById("paperPriceInput").value = `${cached.currency} ${fmtNum(cached.price)}`;
    updatePaperEstCost();
    return;
  }
  document.getElementById("paperPriceInput").value = "取得報價中...";
  try {
    const res = await fetch(`/api/analyze?symbol=${encodeURIComponent(sym)}&interval=1d&bars=30`);
    const data = await res.json();
    if (res.ok && !data.error) {
      state.latestPrices[sym] = {
        price: data.quote.close,
        currency: data.meta.currency,
        name: data.meta.name,
      };
      document.getElementById("paperPriceInput").value = `${data.meta.currency} ${fmtNum(data.quote.close)}`;
      updatePaperEstCost();
    }
  } catch {
    document.getElementById("paperPriceInput").value = "報價失敗";
  }
}

function updatePaperEstCost() {
  const sym = document.getElementById("paperSymbolSelect").value;
  const qty = Number(document.getElementById("paperQtyInput").value || 0);
  const info = state.latestPrices[sym];
  if (!info || qty <= 0) {
    document.getElementById("paperEstCost").textContent = "預估金額：--";
    return;
  }
  document.getElementById("paperEstCost").textContent = `預估金額：${fmtMoney(qty * info.price, info.currency)} (${info.currency})`;
}

function executePaperTrade(action) {
  const sym = document.getElementById("paperSymbolSelect").value;
  const qty = Math.floor(Number(document.getElementById("paperQtyInput").value || 0));
  const noteRaw = document.getElementById("paperNoteInput").value.trim() || (action === "BUY" ? "依雷達訊號試單" : "依紀律獲利/停損出場");
  const exitRule = document.getElementById("paperExitRuleInput")?.value.trim() || "";
  const moodTag = document.getElementById("paperMoodSelect")?.value || "😌 冷靜依計畫";
  const note = `[${moodTag}] ${noteRaw}` + (exitRule ? `｜反轉條件：${exitRule}` : "");
  const info = state.latestPrices[sym];

  if (!info || !info.price) {
    showBanner("paperMsg", "尚未取得最新價格，請稍候再試。", true);
    return;
  }
  if (qty <= 0) {
    showBanner("paperMsg", "股數必須大於 0。", true);
    return;
  }

  const cur = info.currency === "TWD" ? "TWD" : info.currency === "USD" ? "USD" : "CAD";
  const amount = qty * info.price;

  if (action === "BUY") {
    if (state.paper.cash[cur] < amount) {
      showBanner("paperMsg", `${cur} 模擬現金不足！（需要 ${fmtMoney(amount, cur)}，可用 ${fmtMoney(state.paper.cash[cur], cur)}）`, true);
      return;
    }
    state.paper.cash[cur] -= amount;
    const prev = state.paper.holdings[sym] || { qty: 0, avgPrice: 0, currency: cur, name: info.name };
    const newQty = prev.qty + qty;
    const newAvg = (prev.qty * prev.avgPrice + amount) / newQty;
    state.paper.holdings[sym] = { qty: newQty, avgPrice: newAvg, currency: cur, name: info.name };
    showBanner("paperMsg", `✅ 模擬買進成功：${info.name} (${sym}) ${qty} 股 @ ${fmtMoney(info.price, cur)}`);
  } else {
    const prev = state.paper.holdings[sym];
    if (!prev || prev.qty < qty) {
      showBanner("paperMsg", `持股不足！目前僅持有 ${prev ? prev.qty : 0} 股。`, true);
      return;
    }
    const realizedPnl = (info.price - prev.avgPrice) * qty;
    state.paper.cash[cur] += amount;
    prev.qty -= qty;
    if (prev.qty <= 0) delete state.paper.holdings[sym];
    showBanner("paperMsg", `✅ 模擬賣出成功：${info.name} (${sym}) ${qty} 股 @ ${fmtMoney(info.price, cur)}`);
    state.paper._lastRealizedPnl = realizedPnl;
  }

  state.paper.history.unshift({
    time: new Date().toLocaleString("zh-TW", { hour12: false }),
    action,
    symbol: sym,
    name: info.name,
    qty,
    price: info.price,
    currency: cur,
    mood: moodTag,
    realizedPnl: action === "SELL" ? state.paper._lastRealizedPnl : null,
    note,
  });
  state.paper.history = state.paper.history.slice(0, 100);
  document.getElementById("paperNoteInput").value = "";
  const exitInp = document.getElementById("paperExitRuleInput");
  if (exitInp) exitInp.value = "";
  savePaperState();
  renderPaperView();
}

function updatePaperPsychAlert() {
  const alertEl = document.getElementById("paperPsychAlert");
  if (!alertEl) return;
  const moodVal = document.getElementById("paperMoodSelect")?.value || "";
  const recentSells = (state.paper.history || []).filter((h) => h.action === "SELL").slice(0, 2);
  const twoLosses =
    recentSells.length >= 2 &&
    recentSells.every((s) => typeof s.realizedPnl === "number" && s.realizedPnl < 0);

  const msgs = [];
  if (moodVal && !moodVal.startsWith("😌")) {
    msgs.push(`🧠 心態警報（${moodVal}）：交易心理專家提醒，情緒驅動下單是虧損主因，建議先深呼吸 5 分鐘再確認風險計算器！`);
  }
  if (twoLosses) {
    msgs.push("🛑 連虧 2 筆冷靜鎖提醒：最近連續兩筆賣出皆為虧損，請先暫停下單 10 分鐘複盤，絕不報復性加碼扳回一城！");
  }
  if (msgs.length) {
    alertEl.textContent = msgs.join(" ｜ ");
    alertEl.classList.remove("hidden");
  } else {
    alertEl.classList.add("hidden");
  }
}

function renderPaperView() {
  updatePaperPsychAlert();
  let cadHoldVal = 0;
  let twdHoldVal = 0;
  const holdingsEntries = Object.entries(state.paper.holdings);

  holdingsEntries.forEach(([sym, h]) => {
    const curPrice = (state.latestPrices[sym] && state.latestPrices[sym].price) || h.avgPrice;
    const val = h.qty * curPrice;
    if (h.currency === "TWD") twdHoldVal += val;
    else if (h.currency === "CAD") cadHoldVal += val;
  });

  const cadTotal = state.paper.cash.CAD + cadHoldVal;
  const twdTotal = state.paper.cash.TWD + twdHoldVal;
  const cadPnlPct = ((cadTotal - state.paper.initial.CAD) / state.paper.initial.CAD) * 100;
  const twdPnlPct = ((twdTotal - state.paper.initial.TWD) / state.paper.initial.TWD) * 100;

  document.getElementById("cadCash").textContent = fmtMoney(state.paper.cash.CAD, "CAD");
  document.getElementById("cadHoldings").textContent = fmtMoney(cadHoldVal, "CAD");
  document.getElementById("cadTotal").textContent = fmtMoney(cadTotal, "CAD");
  const cadPnlEl = document.getElementById("cadPnl");
  cadPnlEl.textContent = `${cadPnlPct >= 0 ? "+" : ""}${fmtNum(cadPnlPct)}%`;
  cadPnlEl.className = cadPnlPct >= 0 ? "price-up" : "price-down";

  document.getElementById("twdCash").textContent = fmtMoney(state.paper.cash.TWD, "TWD");
  document.getElementById("twdHoldings").textContent = fmtMoney(twdHoldVal, "TWD");
  document.getElementById("twdTotal").textContent = fmtMoney(twdTotal, "TWD");
  const twdPnlEl = document.getElementById("twdPnl");
  twdPnlEl.textContent = `${twdPnlPct >= 0 ? "+" : ""}${fmtNum(twdPnlPct)}%`;
  twdPnlEl.className = twdPnlPct >= 0 ? "price-up" : "price-down";

  // 《我靠交易賺大錢》6% 帳戶虧損熔斷冷靜保護機制
  const sixAlertEl = document.getElementById("paperSixPctAlert");
  if (sixAlertEl) {
    const tripped = [];
    if (cadPnlPct <= -6.0) tripped.push(`加幣帳戶 (${fmtNum(cadPnlPct)}%)`);
    if (twdPnlPct <= -6.0) tripped.push(`台幣帳戶 (${fmtNum(twdPnlPct)}%)`);
    if (tripped.length) {
      sixAlertEl.textContent = `🚨 6% 資金保命紅線觸發（《我靠交易賺大錢》熔斷規則）：${tripped.join("、")} 虧損已達 6%！請立即暫停開新倉，先複盤停損紀律與大盤趨勢再重新出發。`;
      sixAlertEl.classList.remove("hidden");
    } else {
      sixAlertEl.classList.add("hidden");
    }
  }

  const hb = document.getElementById("paperHoldingsBody");
  const concEl = document.getElementById("paperConcAlert");
  const concWarns = [];
  if (!holdingsEntries.length) {
    hb.innerHTML = `<tr><td colspan="6" class="muted-text">尚無模擬持股，試著挑選一檔加股 ETF 或台股練功吧！</td></tr>`;
  } else {
    hb.innerHTML = holdingsEntries
      .map(([sym, h]) => {
        const curPrice = (state.latestPrices[sym] && state.latestPrices[sym].price) || h.avgPrice;
        const val = curPrice * h.qty;
        const totalForCur = h.currency === "TWD" ? twdTotal : h.currency === "CAD" ? cadTotal : (state.paper.cash.USD + val);
        const weightPct = totalForCur > 0 ? (val / totalForCur) * 100 : 0;
        if (weightPct > 20.0) {
          concWarns.push(`${h.name}(${sym}) 佔比 ${weightPct.toFixed(1)}%`);
        }
        const pnl = (curPrice - h.avgPrice) * h.qty;
        const pnlPct = ((curPrice - h.avgPrice) / h.avgPrice) * 100;
        const cls = pnl >= 0 ? "price-up" : "price-down";
        return `
          <tr>
            <td><strong>${h.name}</strong> <span class="symbol-tag">${sym}</span> <small class="muted-text">(${weightPct.toFixed(1)}%)</small></td>
            <td>${h.qty.toLocaleString()}</td>
            <td>${fmtNum(h.avgPrice)}</td>
            <td>${fmtNum(curPrice)}</td>
            <td class="${cls}" style="font-weight:700;">${fmtMoney(pnl, h.currency)} (${pnlPct >= 0 ? "+" : ""}${fmtNum(pnlPct)}%)</td>
            <td><button class="btn-ghost btn-xs" data-jump="${sym}">看圖</button></td>
          </tr>`;
      })
      .join("");
    hb.querySelectorAll("button[data-jump]").forEach((b) => {
      b.addEventListener("click", () => {
        switchView("radar");
        loadAnalysis(b.dataset.jump);
      });
    });
  }
  if (concEl) {
    if (concWarns.length) {
      concEl.textContent = `⚠️ 組合集中度健檢（《AI量化投資》×《投資心智》）：以下單一持股超過 20% 上限 → ${concWarns.join("、")}，建議適度分散以控制單股風險！`;
      concEl.classList.remove("hidden");
    } else {
      concEl.classList.add("hidden");
    }
  }

  // 《投資金律》×《持續買進》資產配置再平衡助手
  const rebEl = document.getElementById("rebalanceAdvice");
  if (rebEl) {
    const targetEq = Number(document.getElementById("rebalanceTargetSelect")?.value || 70);
    const fmtAcctReb = (label, holdVal, totalVal, cur) => {
      const curEq = totalVal > 0 ? (holdVal / totalVal) * 100 : 0;
      const diffPct = curEq - targetEq;
      const diffAmt = Math.abs((diffPct / 100) * totalVal);
      let tip = "";
      if (Math.abs(diffPct) <= 5) {
        tip = `✅ 比例健康（持股 ${curEq.toFixed(1)}% vs 目標 ${targetEq}%），維持定期「持續買進」即可。`;
      } else if (diffPct > 5) {
        tip = `⚠️ 持股偏高（目前 ${curEq.toFixed(1)}% > 目標 ${targetEq}%，超配約 ${fmtMoney(diffAmt, cur)}）→ 依《持續買進》免稅再平衡法：先暫停加碼、將新存資金補回現金/債券防禦，或適度獲利調節過熱部位。`;
      } else {
        tip = `🟢 現金偏多（目前持股 ${curEq.toFixed(1)}% < 目標 ${targetEq}%，尚有 ${fmtMoney(diffAmt, cur)} 佈局空間）→ 可逢核心 ETF 或優質股回測支撐時分批買進！`;
      }
      return `<div class="reb-row"><strong>${label}</strong>：${tip}</div>`;
    };
    rebEl.innerHTML =
      fmtAcctReb("🇨🇦 加幣帳戶", cadHoldVal, cadTotal, "CAD") +
      fmtAcctReb("🇹🇼 台幣帳戶", twdHoldVal, twdTotal, "TWD");
  }

  const histEl = document.getElementById("paperHistoryBody");
  if (!state.paper.history.length) {
    histEl.innerHTML = `<tr><td colspan="6" class="muted-text">尚無模擬交易紀錄。</td></tr>`;
  } else {
    histEl.innerHTML = state.paper.history
      .map((r) => {
        const cls = r.action === "BUY" ? "price-up" : "price-down";
        return `
          <tr>
            <td>${r.time}</td>
            <td class="${cls}" style="font-weight:700;">${r.action === "BUY" ? "買進" : "賣出"}</td>
            <td>${r.name} (${r.symbol})</td>
            <td>${r.qty}</td>
            <td>${fmtMoney(r.price, r.currency)}</td>
            <td>${r.note}</td>
          </tr>`;
      })
      .join("");
  }
}

// ---------------------------------------------------------------------------
// View 5: Dividend Yield & Canada TFSA / Taiwan Compounding Calculator
// ---------------------------------------------------------------------------
function getCumulativeTfsaRoom(startYear) {
  let total = 0;
  for (let y = Number(startYear); y <= 2026; y++) {
    total += TFSA_ANNUAL_LIMITS[y] || 0;
  }
  return total;
}

function initTfsaControls() {
  const yearSel = document.getElementById("tfsaStartYear");
  if (!yearSel) return;
  const years = Object.keys(TFSA_ANNUAL_LIMITS).map(Number).sort((a, b) => a - b);
  yearSel.innerHTML = years
    .map((y) => `<option value="${y}">${y} 年起（當年度額度 $${TFSA_ANNUAL_LIMITS[y].toLocaleString()}）</option>`)
    .join("");
  yearSel.value = "2019";

  const updateRoomDisplay = () => {
    const room = getCumulativeTfsaRoom(yearSel.value);
    document.getElementById("tfsaMaxRoom").textContent = fmtMoney(room, "CAD");
    recalcTfsa();
  };
  yearSel.addEventListener("change", updateRoomDisplay);
  document.getElementById("tfsaUseRoomBtn").addEventListener("click", () => {
    const room = getCumulativeTfsaRoom(yearSel.value);
    document.getElementById("tfsaInitial").value = room;
    recalcTfsa();
  });

  // Mode toggle: CA TFSA vs TW 存股
  const setMode = (mode) => {
    state.tfsaMode = mode;
    const isCa = mode === "CA";
    document.getElementById("tfsaModeCaBtn").classList.toggle("active", isCa);
    document.getElementById("tfsaModeTwBtn").classList.toggle("active", !isCa);
    document.getElementById("tfsaRoomBox").classList.toggle("hidden", !isCa);
    document.getElementById("tfsaTaxRateField").classList.toggle("hidden", !isCa);
    document.getElementById("tfsaUsWithholdWrap").classList.toggle("hidden", !isCa);

    document.getElementById("lblTfsaInitial").textContent = isCa ? "初始投入本金 (CAD $)" : "初始投入本金 (台幣 NT$)";
    document.getElementById("lblTfsaMonthly").textContent = isCa ? "每月定期投入 (CAD $)" : "每月定期定額 (台幣 NT$)";
    document.getElementById("lblCurveMain").textContent = isCa ? "TFSA 免稅複利總資產" : "複利再投入總資產 (DRIP)";
    document.getElementById("lblCurveAlt").textContent = isCa ? "一般應稅帳戶（稅後對比）" : "領息不投入（僅計價差+現金息）";
    document.getElementById("thEndAssets").textContent = isCa ? "TFSA 期末總資產" : "期末總資產";
    document.getElementById("thTaxDiff").textContent = isCa ? "對比應稅帳戶累積省稅" : "複利總獲利";

    if (isCa) {
      document.getElementById("tfsaInitial").value = 15000;
      document.getElementById("tfsaMonthly").value = 580; // ~$7,000/yr TFSA annual room
      document.getElementById("tfsaYield").value = 3.0;
      document.getElementById("tfsaGrowth").value = 4.5;
      const fireLbl = document.getElementById("lblFireExpense");
      if (fireLbl) fireLbl.textContent = "🚀 每月目標生活費 (CAD $・FIRE 試算)";
      const fireInp = document.getElementById("tfsaFireExpense");
      if (fireInp) fireInp.value = 4000;
    } else {
      document.getElementById("tfsaInitial").value = 300000;
      document.getElementById("tfsaMonthly").value = 15000;
      document.getElementById("tfsaYield").value = 6.0;
      document.getElementById("tfsaGrowth").value = 3.0;
      const fireLbl = document.getElementById("lblFireExpense");
      if (fireLbl) fireLbl.textContent = "🚀 每月目標生活費 (TWD NT$・FIRE 試算)";
      const fireInp = document.getElementById("tfsaFireExpense");
      if (fireInp) fireInp.value = 50000;
    }
    recalcTfsa();
  };

  document.getElementById("tfsaModeCaBtn").addEventListener("click", () => setMode("CA"));
  document.getElementById("tfsaModeTwBtn").addEventListener("click", () => setMode("TW"));

  document.getElementById("tfsaApplySymBtn").addEventListener("click", () => {
    const sym = document.getElementById("tfsaSymbolSelect").value;
    if (sym) applySymbolToTfsa(sym);
  });

  ["tfsaInitial", "tfsaMonthly", "tfsaYield", "tfsaGrowth", "tfsaYears", "tfsaTaxRate", "tfsaFireExpense", "tfsaDrip", "tfsaUsWithhold"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("input", recalcTfsa);
    if (el) el.addEventListener("change", recalcTfsa);
  });

  updateRoomDisplay();
}

async function applySymbolToTfsa(symbol) {
  const statusEl = document.getElementById("tfsaPresetStatus");
  statusEl.textContent = `正在抓取 ${symbol} 真實近 12 個月配息殖利率...`;

  try {
    let div = state.latestDividends[symbol];
    let meta = allCatalogItems().find((x) => x.symbol === symbol);
    if (!div) {
      const res = await fetch(`/api/analyze?symbol=${encodeURIComponent(symbol)}&interval=1d&bars=60`);
      const data = await res.json();
      if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
      div = data.dividends || {};
      meta = data.meta;
      state.latestDividends[symbol] = div;
      state.latestPrices[symbol] = { price: data.quote.close, currency: data.meta.currency, name: data.meta.name };
    }

    const isTw = (meta && meta.market === "TW") || symbol.endsWith(".TW") || symbol.endsWith(".TWO");
    const targetMode = isTw ? "TW" : "CA";
    if (state.tfsaMode !== targetMode) {
      document.getElementById(isTw ? "tfsaModeTwBtn" : "tfsaModeCaBtn").click();
    }

    const yPct = Number(div.yield_pct || 0);
    document.getElementById("tfsaYield").value = yPct.toFixed(2);
    // Sensible beginner growth assumption based on dividend profile
    document.getElementById("tfsaGrowth").value = yPct >= 6 ? 2.5 : yPct >= 3 ? 4.5 : 6.5;
    document.getElementById("tfsaUsWithhold").checked = Boolean(div.has_us_withholding);

    statusEl.textContent = `✅ 已套用 ${meta ? meta.name : symbol}（近 12 月殖利率 ${yPct.toFixed(2)}%・${div.frequency || "無配息"}）`;
    document.getElementById("tfsaTaxTipBox").textContent = div.tax_note || "";
    recalcTfsa();
  } catch (err) {
    statusEl.textContent = `套用失敗：${err.message}`;
  }
}

function recalcTfsa() {
  const isCa = state.tfsaMode === "CA";
  const cur = isCa ? "CAD" : "TWD";
  const initial = Math.max(0, Number(document.getElementById("tfsaInitial").value || 0));
  const monthly = Math.max(0, Number(document.getElementById("tfsaMonthly").value || 0));
  const yieldPct = Math.max(0, Number(document.getElementById("tfsaYield").value || 0));
  const growthPct = Number(document.getElementById("tfsaGrowth").value || 0);
  const years = Math.max(1, Math.min(35, Number(document.getElementById("tfsaYears").value || 15)));
  const taxRate = Math.max(0, Math.min(55, Number(document.getElementById("tfsaTaxRate").value || 30))) / 100;
  const drip = document.getElementById("tfsaDrip").checked;
  const usWithhold = isCa && document.getElementById("tfsaUsWithhold").checked;

  document.getElementById("tfsaYearsLabel").textContent = `${years} 年`;

  // TFSA contribution room check (CAD mode)
  const warnEl = document.getElementById("tfsaRoomWarning");
  if (isCa) {
    const startYr = Number(document.getElementById("tfsaStartYear").value || 2019);
    const maxRoom = getCumulativeTfsaRoom(startYr);
    const annualNew = monthly * 12;
    const msgs = [];
    if (initial > maxRoom) {
      msgs.push(`初始本金 ${fmtMoney(initial, "CAD")} 超過推估累積額度 ${fmtMoney(maxRoom, "CAD")}（超額將被 CRA 每月罰款 1%！）`);
    }
    if (annualNew > 7000 && initial >= maxRoom) {
      msgs.push(`每年定投 ${fmtMoney(annualNew, "CAD")} 超過 2026 年度新增額度 $7,000，超額部分建議放 RRSP 或一般帳戶。`);
    }
    if (msgs.length) {
      warnEl.textContent = "⚠️ TFSA 額度提醒：" + msgs.join(" ");
      warnEl.classList.remove("hidden");
    } else {
      warnEl.classList.add("hidden");
    }
  }

  // Monthly compounding simulation
  const effYield = usWithhold ? (yieldPct / 100) * 0.85 : yieldPct / 100;
  const mGrowth = growthPct / 100 / 12;
  const mDivMain = effYield / 12;
  const mDivRaw = yieldPct / 100 / 12;
  // In Canada Non-Registered: eligible dividends taxed at roughly ~60% of marginal rate (due to Dividend Tax Credit)
  const divTaxEff = usWithhold ? taxRate : taxRate * 0.6;

  let tfsaPortfolio = initial;
  let tfsaCashDiv = 0; // accumulated if DRIP is off
  let dripRefPortfolio = initial; // always DRIP to measure DRIP bonus
  let noDripPortfolio = initial;
  let noDripCash = 0;

  let taxablePortfolio = initial;
  let taxableCostBase = initial;
  let taxableCashDiv = 0;

  let totalContrib = initial;
  const startYearCal = 2026;
  const rows = [];
  const curveMain = [];
  const curveAlt = [];
  const curveContrib = [];

  for (let y = 1; y <= years; y++) {
    let yearDivMain = 0;
    for (let m = 1; m <= 12; m++) {
      // Monthly contribution
      tfsaPortfolio += monthly;
      dripRefPortfolio += monthly;
      noDripPortfolio += monthly;
      taxablePortfolio += monthly;
      taxableCostBase += monthly;
      totalContrib += monthly;

      // Price appreciation
      tfsaPortfolio *= 1 + mGrowth;
      dripRefPortfolio *= 1 + mGrowth;
      noDripPortfolio *= 1 + mGrowth;
      taxablePortfolio *= 1 + mGrowth;

      // Dividends
      const dMain = tfsaPortfolio * mDivMain;
      yearDivMain += dMain;
      if (drip) tfsaPortfolio += dMain;
      else tfsaCashDiv += dMain;

      dripRefPortfolio += dripRefPortfolio * mDivMain;
      noDripCash += noDripPortfolio * mDivMain;

      const dTaxGross = taxablePortfolio * mDivRaw;
      const dTaxNet = dTaxGross * (1 - divTaxEff);
      if (drip) {
        taxablePortfolio += dTaxNet;
        taxableCostBase += dTaxNet;
      } else {
        taxableCashDiv += dTaxNet;
      }
    }

    const mainTotal = tfsaPortfolio + tfsaCashDiv;
    // After-tax value of Non-Registered taxable account (50% capital gains inclusion in Canada)
    const capGain = Math.max(0, taxablePortfolio - taxableCostBase);
    const capGainTax = capGain * 0.5 * taxRate;
    const taxableAfterTax = taxablePortfolio - capGainTax + taxableCashDiv;
    const altTotal = isCa ? taxableAfterTax : (noDripPortfolio + noDripCash);
    const taxSaved = Math.max(0, mainTotal - taxableAfterTax);

    const calDate = `${startYearCal + y}-12-31`;
    curveMain.push({ time: calDate, value: Math.round(mainTotal) });
    curveAlt.push({ time: calDate, value: Math.round(altTotal) });
    curveContrib.push({ time: calDate, value: Math.round(totalContrib) });

    rows.push({
      yearIdx: y,
      calYear: startYearCal + y,
      contrib: totalContrib,
      mainTotal,
      yearDiv: yearDivMain,
      monthlyDiv: yearDivMain / 12,
      diffCol: isCa ? taxSaved : (mainTotal - totalContrib),
    });
  }

  const last = rows[rows.length - 1];
  const netProfit = last.mainTotal - last.contrib;
  const totalRetPct = last.contrib > 0 ? (netProfit / last.contrib) * 100 : 0;
  const dripBonus = Math.max(0, dripRefPortfolio - (noDripPortfolio + noDripCash));

  // Default helpful tax tip if none set from preset
  const tipBox = document.getElementById("tfsaTaxTipBox");
  if (!tipBox.textContent.trim()) {
    tipBox.textContent = isCa
      ? "🇨🇦 TFSA 新手重點：放進 TFSA 的加拿大股息與資本利得「完全免稅」，領錢也不計入個人所得、不影響老人金 (OAS) 資格。務必留意 CRA 個人剩餘額度避免超額罰款。"
      : "🇹🇼 台股存股提醒：若年度總股利在 NT$94 萬以內，選「合併計稅 8.5% 抵減」常能退稅！另請注意單筆股利若達 NT$20,000 會扣 2.11% 二代健保補充保費。";
  }

  // Render 5 KPI cards
  const kpis = [
    {
      label: isCa ? `🏆 第 ${years} 年 TFSA 總資產` : `🏆 第 ${years} 年存股總資產`,
      val: fmtMoney(last.mainTotal, cur),
      sub: `累積本金 ${fmtMoney(last.contrib, cur)}`,
      cls: "text-accent",
    },
    {
      label: `💵 第 ${years} 年預估每月領息`,
      val: fmtMoney(last.monthlyDiv, cur) + " / 月",
      sub: `當年度領息約 ${fmtMoney(last.yearDiv, cur)}`,
      cls: "text-gold",
    },
    {
      label: isCa ? "🛡️ TFSA 預估幫您省下稅金" : "📈 累積淨獲利（含股息）",
      val: fmtMoney(last.diffCol, cur),
      sub: isCa ? `對比邊際稅率 ${Math.round(taxRate * 100)}% 應稅帳戶` : `總報酬率 +${fmtNum(totalRetPct, 1)}%`,
      cls: "price-up",
    },
    {
      label: "📊 累積總報酬率",
      val: `${totalRetPct >= 0 ? "+" : ""}${fmtNum(totalRetPct, 1)}%`,
      sub: `資產放大 ${(last.contrib > 0 ? last.mainTotal / last.contrib : 1).toFixed(2)} 倍`,
      cls: totalRetPct >= 0 ? "price-up" : "price-down",
    },
    {
      label: "🔁 DRIP 配息再投入威力",
      val: "+" + fmtMoney(dripBonus, cur),
      sub: drip ? "已開啟：比領息花掉多賺這麼多！" : "目前關閉：開啟再投入可多滾出此金額",
      cls: "text-gold",
    },
  ];

  // 《財務自由加速計畫》FIRE 4% Rule Countdown & Coverage Calculation
  const fireBox = document.getElementById("tfsaFireBox");
  if (fireBox) {
    const fireExp = Math.max(100, Number(document.getElementById("tfsaFireExpense")?.value || (isCa ? 4000 : 50000)));
    const fireTarget = fireExp * 12 * 25; // Classic 4% Rule = 25x annual expenses
    const assetPct = Math.min(100, (last.mainTotal / fireTarget) * 100);
    const divCoverPct = Math.min(200, (last.monthlyDiv / fireExp) * 100);
    // Project years to reach FIRE target (up to 45 years)
    let simBal = initial;
    const effYieldR = (yieldPct / 100.0) * (isCa && usWithhold ? 0.85 : 1.0);
    const growR = growthPct / 100.0;
    let fireYear = null;
    for (let yr = 1; yr <= 45; yr++) {
      simBal += monthly * 12;
      const dAmt = simBal * effYieldR;
      simBal = simBal * (1 + growR) + (drip ? dAmt : 0);
      if (simBal >= fireTarget) {
        fireYear = yr;
        break;
      }
    }
    fireBox.innerHTML = `
      <div class="fire-head">
        <strong>🚀 《財務自由加速計畫》FIRE 4% 法則倒數計時</strong>
        <span class="pill-gold">${fireYear ? `按目前進度約第 ${fireYear} 年達成財務自由！` : "45 年內尚未達標（可提高每月投入或殖利率試算）"}</span>
      </div>
      <div class="fire-stats">
        <span>🎯 財務自由目標資產（25倍年支出）：<b>${fmtMoney(fireTarget, cur)}</b></span>
        <span>📊 第 ${years} 年資產達成率：<b>${assetPct.toFixed(1)}%</b></span>
        <span>💵 第 ${years} 年被動配息覆蓋生活費：<b>${divCoverPct.toFixed(1)}%</b></span>
      </div>
      <div class="t5-bar-track" style="margin-top:6px;height:8px;">
        <div class="t5-bar-fill" style="width:${assetPct.toFixed(1)}%"></div>
      </div>`;
  }

  // 《大分散》72法則資產翻倍 ＋ 《槓桿ETF投資法》50正2 / 2x ETF 曝險配置換算
  const levBox = document.getElementById("tfsaLevBox");
  if (levBox) {
    const totalAnnualPct = Math.max(0.1, yieldPct * (isCa && usWithhold ? 0.85 : 1.0) + growthPct);
    const doubleYrs = 72.0 / totalAnnualPct;
    const refCap = Math.max(initial, isCa ? 10000 : 100000);
    const halfLev = refCap * 0.5;
    const halfCash = refCap * 0.5;
    levBox.innerHTML = `
      <div class="book-box-top">
        <span>📐 《大分散》72 法則翻倍 ＋ ⚡ 《槓桿ETF投資法》50正2 曝險配置換算</span>
        <strong class="pill-muted">年化 ${totalAnnualPct.toFixed(1)}% → 約 ${doubleYrs.toFixed(1)} 年本金翻倍</strong>
      </div>
      <p class="book-box-text">
        依 50正2 / 2x ETF 曝險公式：若本金 <b>${fmtMoney(refCap, cur)}</b> 目標 <b>100% 股市曝險</b>，除全買 1x 原型 ETF 外，進階方案可用 <b>50%（${fmtMoney(halfLev, cur)}）配置 2x 槓桿 ETF</b>（如 ${isCa ? "SSO / QLD" : "00631L 台灣50正2"}）＋保留 <b>50%（${fmtMoney(halfCash, cur)}）現金／債券安全墊</b>！⚠️ 提醒：槓桿 ETF 具波動耗損，新手務必先看懂每日平衡機制並嚴守 200MA 防禦，切勿 100% 滿倉正2。
      </p>`;
  }

  document.getElementById("tfsaKpiGrid").innerHTML = kpis
    .map(
      (k) => `
      <div class="kpi-card">
        <div class="kpi-label">${k.label}</div>
        <div class="kpi-val ${k.cls}">${k.val}</div>
        <div class="kpi-sub">${k.sub}</div>
      </div>`
    )
    .join("");

  // Render Growth Curve Chart
  const chartEl = document.getElementById("tfsaChart");
  if (tfsaChart) tfsaChart.remove();
  chartEl.innerHTML = "";
  if (typeof LightweightCharts !== "undefined" && chartEl.clientWidth > 0) {
    tfsaChart = LightweightCharts.createChart(chartEl, makeChartOptions(chartEl, 300));
    tfsaChart._containerEl = chartEl;
    const sMain = tfsaChart.addLineSeries({ color: "#38bdf8", lineWidth: 2.5, title: isCa ? "TFSA總資產" : "複利總資產" });
    const sAlt = tfsaChart.addLineSeries({ color: "#f59e0b", lineWidth: 1.8, lineStyle: LightweightCharts.LineStyle.Dashed, title: isCa ? "應稅帳戶" : "不複利" });
    const sBase = tfsaChart.addLineSeries({ color: "#94a3b8", lineWidth: 1.5, lineStyle: LightweightCharts.LineStyle.Dotted, title: "累積本金" });
    sMain.setData(curveMain);
    sAlt.setData(curveAlt);
    sBase.setData(curveContrib);
    tfsaChart.timeScale().fitContent();
  }

  // Render Year-by-Year Table
  document.getElementById("tfsaTableBody").innerHTML = rows
    .map(
      (r) => `
      <tr>
        <td>第 ${r.yearIdx} 年 (${r.calYear})</td>
        <td>${fmtMoney(r.contrib, cur)}</td>
        <td class="text-accent" style="font-weight:800;">${fmtMoney(r.mainTotal, cur)}</td>
        <td class="text-gold" style="font-weight:700;">${fmtMoney(r.yearDiv, cur)}</td>
        <td>${fmtMoney(r.monthlyDiv, cur)} / 月</td>
        <td class="price-up" style="font-weight:700;">+${fmtMoney(r.diffCol, cur)}</td>
      </tr>`
    )
    .join("");
}

document.addEventListener("DOMContentLoaded", init);
