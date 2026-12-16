/* ============================================================
   app.js — Moniteur de stress énergétique (l0g.fr)
   Lit snapshot.json (pré-calculé par builder.py sur zen) et complète
   avec deux flux live sans clé (EUR/USD via Frankfurter, intensité
   carbone UK). Zéro dépendance, zéro inline (CSP stricte).
   ============================================================ */
(function () {
  "use strict";

  const english = new URLSearchParams(location.search).get("lang") === "en";
  const labels = {
    "Aller aux indicateurs": "Skip to indicators",
    "l0g, accueil": "l0g home",
    "Lire les mécanismes": "Understand the forces",
    "avant qu’ils deviennent l’événement": "behind the headlines",
    "Retour à l0g.fr": "Back to l0g.fr",
    "Sections du moniteur": "Monitor sections",
    "Stress énergétique": "Energy stress",
    "Pétrole": "Oil",
    "Gaz": "Gas",
    "Électricité": "Electricity",
    "l0g · observatoire de l’énergie": "l0g · energy monitor",
    "Pétrole, gaz, électricité et positionnement : une lecture des tensions de marché, à partir de sources primaires.": "Track pressure on oil, gas and electricity markets and see how traders are positioned, using primary sources.",
    "Lecture du snapshot…": "Loading snapshot…",
    "Méthode & sources": "Method and sources",
    "Indicateurs de stress énergétique": "Energy stress indicators",
    "Sources primaires, méthodes publiques, limites visibles.": "Primary sources, published methods and explicit limitations.",
    "Retrouver les analyses sur l0g.fr": "Read our analysis on l0g.fr",
    "Un outil de surveillance, pas un conseil en investissement.": "For monitoring only. No investment advice.",
    "Donnée périmée · hors du score": "Stale reading · excluded from score",
    "Indice composite de stress": "Composite stress index",
    "Sous-indices": "Subindices",
    "Contexte FX": "FX conditions",
    "Positionnement": "Positioning",
    "Positionnement (CFTC)": "Positioning (CFTC)",
    "Live · sans clé": "Live data · no API key",
    "Sources primaires": "Primary sources",
    "Méthodologie": "Methodology",
    "détendu": "low",
    "normal": "normal",
    "tendu": "elevated",
    "crise": "crisis",
    "n/d": "n/a",
    "contrats": "contracts",
    "% plein": "% full",
    "Stocks brut US (hors SPR)": "US crude stocks (excl. SPR)",
    "Spread Brent-WTI": "Brent–WTI spread",
    "Stockage gaz Europe": "European gas storage",
    "Day-ahead France": "France day-ahead",
    "Day-ahead Allemagne (DE-LU)": "Germany day-ahead (DE-LU)",
    "Net spéculatif WTI": "Net speculative WTI position",
    "Net spéculatif NatGas": "Net speculative gas position",
    "Part fossile mix France": "Fossil share of French power",
    "Intensité CO2 France": "French carbon intensity",
    "Intensité carbone UK": "UK carbon intensity",
    "Brent, WTI, Henry Hub, stocks brut US": "Brent, WTI, Henry Hub, US crude stocks",
    "stockage gaz Europe": "European gas storage",
    "prix day-ahead FR/DE": "French and German day-ahead prices",
    "positionnement WTI/NatGas": "WTI and natural gas positioning",
    "mix + CO2 France": "French power mix and CO2",
    "Frankfurter (BCE)": "Frankfurter (ECB)",
    "EUR/USD (live front)": "EUR/USD (live)",
    "gCO2/kWh (live front)": "gCO2/kWh (live)",
    "score série = 70% niveau (z) + 30% momentum (z), mappés en 0-100 (logistique)": "The score combines 70% level and 30% momentum z-scores on a logistic scale from 0 to 100.",
    "En attente de données.": "Waiting for data.",
    "hors-ligne": "offline",
    "snapshot d'exemple (données synthétiques) — remplacé par builder.py sur zen": "Sample snapshot with synthetic data. The production builder replaces it."
  };
  function tr(value) {
    return english && typeof value === "string" && Object.hasOwn(labels, value) ? labels[value] : value;
  }
  function notice(value) {
    if (!english || typeof value !== "string") return value;
    return tr(value)
      .replace(/source EIA quotidienne officielle différée, dernier point (.+) \((\d+) j\)/, "delayed official EIA daily price, latest reading $1 ($2 days old)")
      .replace(/donnee figee, dernier point (.+) \((\d+) j, > (\d+) j\)/, "stale reading from $1 ($2 days old, limit $3 days)")
      .replace("dernière observation commune absente, future ou périmée", "latest common observation missing, in the future or stale")
      .replace("les fenêtres EIA divergent", "EIA observation windows disagree")
      .replace("l’historique EIA a reculé", "EIA history ends earlier than before")
      .replace("historique EIA indisponible", "EIA history unavailable")
      .replace("ancien snapshot EIA filtré non réutilisable, nouvelle collecte requise", "previous data cannot be reused, fresh EIA data required")
      .replace(/observation EIA hors délai \((\d+) j, seuil (\d+) j\)/, "EIA observation too old ($1 days old, limit $2 days)")
      .replace(/dernier point (.+) réutilisé comme encore courant \((\d+) j, seuil (\d+) j\)/, "last valid reading from $1 retained ($2 days old, limit $3 days)")
      .replace("reprise d’un historique pétrole vérifié", "last verified oil history retained")
      .replace("collecte non validée", "data collection failed validation")
      .replace(" indisponible:", " unavailable:");
  }
  if (english) {
    document.documentElement.lang = "en";
    document.title = "Energy market stress | l0g";
    document.querySelector('meta[name="description"]').content = "Oil, gas, power and positioning indicators from the EIA, ENTSO-E, GIE, CFTC and ODRE.";
    const shell = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (shell.nextNode()) {
      const node = shell.currentNode;
      const key = node.data.trim();
      if (Object.hasOwn(labels, key)) node.data = node.data.replace(key, labels[key]);
    }
    document.querySelectorAll("[aria-label]").forEach(node => node.setAttribute("aria-label", tr(node.getAttribute("aria-label"))));
    document.querySelectorAll('a[href="https://l0g.fr/"]').forEach(node => node.href = "https://l0g.fr/en/");
    const toggle = document.querySelector("[data-language]");
    toggle.href = "?lang=fr";
    toggle.hreflang = toggle.lang = "fr";
    toggle.textContent = "Français";
  }

  var REGIME_COLOR = {
    "détendu": "var(--cool)", "normal": "var(--warm)",
    "tendu": "var(--hot)", "crise": "var(--crit)",
    "info": "var(--info)", "n/d": "var(--faint)"
  };

  // -- helpers ---------------------------------------------------------------
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function el(tag, cls, txt) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt != null) e.textContent = tr(txt);
    return e;
  }
  function fmt(v, dp) {
    if (v == null || isNaN(v)) return "—";
    var n = Number(v);
    if (Math.abs(n) >= 100000) return (n / 1000).toFixed(0) + "k";
    if (Math.abs(n) >= 1000) return n.toLocaleString(english ? "en-GB" : "fr-FR", { maximumFractionDigits: 0 });
    return n.toFixed(dp == null ? (Math.abs(n) >= 10 ? 1 : 2) : dp);
  }
  function regimeColor(r) { return REGIME_COLOR[r] || "var(--faint)"; }

  // sparkline SVG path depuis un tableau de valeurs
  function sparkPath(vals) {
    var v = (vals || []).filter(function (x) { return x != null && !isNaN(x); });
    if (v.length < 2) return "";
    var min = Math.min.apply(null, v), max = Math.max.apply(null, v);
    var span = (max - min) || 1, n = v.length;
    var pts = v.map(function (y, i) {
      var x = (i / (n - 1)) * 100;
      var yy = 28 - ((y - min) / span) * 26;
      return x.toFixed(2) + "," + yy.toFixed(2);
    });
    return "M" + pts.join(" L");
  }

  // -- rendu d'une carte série ----------------------------------------------
  function readingState(s) {
    if (s.quality_status === "unavailable" || s.quality_status === "invalidated")
      return english ? "Unavailable · excluded from score" : "Indisponible · hors du score";
    if (s.stale || s.quality_status === "stale") return tr("Donnée périmée · hors du score");
    if (s.fallback_used || s.quality_status === "cached-current")
      return english ? "Last valid reading retained" : "Dernière observation valide conservée";
    if (s.quality_status === "official-delayed")
      return english ? "Delayed EIA release" : "Publication EIA différée";
    return "";
  }

  function coverage(panel, snap, names) {
    var rows = [], used = 0, expected = 0;
    for (var key of ["petrole", "gaz", "electricite", "positionnement"]) {
      var group = (snap.subindices || {})[key];
      if (!group || !Array.isArray(group.expected) || !Array.isArray(group.included)) return;
      var keys = new Set(group.expected), included = new Set(group.included);
      if (!keys.size || keys.size !== group.expected.length || included.size !== group.included.length
          || group.included.some(function (name) { return !keys.has(name); })) return;
      expected += keys.size;
      used += included.size;
      var excluded = group.expected.filter(function (name) { return !included.has(name); });
      var row = el("div", excluded.length ? "partial" : "");
      row.appendChild(el("span", null, names[key]));
      row.appendChild(el("b", null, included.size + "/" + keys.size));
      if (excluded.length) {
        row.appendChild(el("small", null, (english ? "Excluded · " : "Hors calcul · ")
          + excluded.map(function (name) {
            var s = (snap.series || {})[name];
            return (s && tr(s.label)) || name;
          }).join(", ")));
      }
      rows.push(row);
    }
    var box = el("details", "coverage");
    if (used < expected) box.open = true;
    box.appendChild(el("summary", null, english
      ? used + " of " + expected + " series in the score"
      : used + " séries sur " + expected + " dans le score"));
    rows.forEach(function (row) { box.appendChild(row); });
    panel.appendChild(box);
  }

  function renderCard(s, opts) {
    opts = opts || {};
    var tpl = document.getElementById("tpl-card");
    var node = tpl.content.firstElementChild.cloneNode(true);
    if (s.stale) node.classList.add("stale");
    if (opts.live) node.classList.add("live");

    node.querySelector(".lbl").textContent = tr(s.label);
    var badge = node.querySelector(".badge");
    badge.textContent = tr(s.regime) || "info";
    badge.style.color = regimeColor(s.regime);

    node.querySelector(".value").textContent = fmt(s.value, opts.dp);
    node.querySelector(".unit").textContent = s.unit ? " " + tr(s.unit) : "";

    // sparkline colorée par régime
    var svg = node.querySelector(".spark");
    var d = sparkPath(s.spark);
    if (d) {
      var p = document.createElementNS("http://www.w3.org/2000/svg", "path");
      p.setAttribute("d", d);
      p.setAttribute("fill", "none");
      p.setAttribute("stroke", regimeColor(s.regime));
      p.setAttribute("stroke-width", "1.4");
      p.setAttribute("vector-effect", "non-scaling-stroke");
      svg.appendChild(p);
    } else { svg.style.display = "none"; }

    // delta coloré selon qu'il accroît ou réduit le stress
    var chg = node.querySelector(".chg");
    var c = s.chg_1d;
    if (c == null) c = s.chg_20d;
    if (c != null && !isNaN(c)) {
      var dir = s.direction || 1;
      var stressUp = (c * dir) > 0;
      chg.classList.add(stressUp ? "up" : "down");
      var suffix = (s.chg_mode === "abs") ? (" " + (tr(s.unit) || "")) : "%";
      chg.textContent = (c > 0 ? "▲ +" : "▼ ") + Math.abs(c).toFixed(2) + suffix;
    } else { chg.textContent = ""; }

    var z = node.querySelector(".z");
    z.textContent = (s.z != null) ? ("z " + (s.z > 0 ? "+" : "") + s.z) : (s.score != null ? "idx " + s.score : "");

    // date de la donnée (rend tout lag visible et assumé)
    if (s.date) {
      var dnode = el("span", "dt");
      var dd = String(s.date).slice(0, 10);
      dnode.textContent = dd.split("-").reverse().join("/");
      node.querySelector(".meta").appendChild(dnode);
    }

    var state = readingState(s);
    if (state) node.appendChild(el("span", "stale-tag", state));
    return node;
  }

  function section(title, ids, snap, anchor) {
    var frag = el("section", "series-section");
    if (anchor) frag.id = anchor;
    var h = el("div", "section-h");
    h.appendChild(el("h2", null, title));
    h.appendChild(el("div", "hr"));
    frag.appendChild(h);
    var grid = el("div", "grid");
    ids.forEach(function (id) {
      var s = snap.series[id];
      if (s) grid.appendChild(renderCard(s));
    });
    frag.appendChild(grid);
    return frag;
  }

  // -- hero : jauge composite + rails sous-indices --------------------------
  function renderHero(snap) {
    var comp = snap.composite || {};
    var sub = snap.subindices || {};
    var score = comp.score;

    var hero = el("div", "hero");

    // carte jauge
    var g = el("div", "gaugecard");
    g.appendChild(el("h2", "eyebrow", "Indice composite de stress"));
    var num = el("div", "composite-num");
    var sc = el("span", "score", score == null ? "—" : score);
    var rg = el("span", "regime", (comp.regime || "n/d"));
    rg.style.color = regimeColor(comp.regime);
    num.appendChild(sc);
    num.appendChild(el("span", "score-unit", "/ 100"));
    num.appendChild(rg);
    g.appendChild(num);

    g.appendChild(el("div", "driver", buildDriver(sub)));

    var th = el("div", "thermal");
    var ticks = el("div", "ticks");
    for (var i = 0; i < 11; i++) ticks.appendChild(el("i"));
    th.appendChild(ticks);
    var needle = el("div", "needle");
    needle.style.left = (score == null ? 50 : Math.max(1, Math.min(99, score))) + "%";
    th.appendChild(needle);
    g.appendChild(th);
    var labels = el("div", "thermal-labels");
    ["détendu", "normal", "tendu", "crise"].forEach(function (t) { labels.appendChild(el("span", null, t)); });
    g.appendChild(labels);
    hero.appendChild(g);

    // carte rails
    var d = el("div", "drivers");
    d.appendChild(el("h2", null, "Sous-indices"));
    var order = ["petrole", "gaz", "electricite", "positionnement"];
    var names = { petrole: "Pétrole", gaz: "Gaz", electricite: "Électricité", positionnement: "Positionnement" };
    order.forEach(function (k) {
      var v = sub[k] || {};
      var rail = el("div", "rail");
      rail.appendChild(el("div", "name", names[k]));
      var track = el("div", "track");
      var fill = el("div", "fill");
      var sv = v.score;
      fill.style.width = (sv == null ? 0 : Math.max(2, Math.min(100, sv))) + "%";
      fill.style.background = regimeColor(v.regime);
      track.appendChild(fill);
      rail.appendChild(track);
      rail.appendChild(el("div", "val", sv == null ? "—" : sv));
      d.appendChild(rail);
    });
    coverage(d, snap, names);
    hero.appendChild(d);
    return hero;
  }

  function buildDriver(sub) {
    var entries = Object.keys(sub).map(function (k) {
      return { k: k, s: sub[k] && sub[k].score, r: sub[k] && sub[k].regime };
    }).filter(function (e) { return e.s != null; });
    if (!entries.length) return tr("En attente de données.");
    entries.sort(function (a, b) { return b.s - a.s; });
    var names = { petrole: "le pétrole", gaz: "le gaz", electricite: "l'électricité", positionnement: "le positionnement", contexte: "le change" };
    var top = entries[0], low = entries[entries.length - 1];
    if (english) {
      const namesEn = { petrole: "oil", gaz: "gas", electricite: "electricity", positionnement: "positioning", contexte: "FX" };
      const explain = entry => namesEn[entry.k] + " (" + tr(entry.r) + ", " + entry.s + ")";
      return "Most pressure from " + explain(top) + (low.k === top.k ? "." : ". Least from " + explain(low) + ".");
    }
    var s = "Tension menée par " + names[top.k] + " (" + top.r + ", " + top.s + ")";
    if (low.k !== top.k) s += " ; " + names[low.k] + " " + low.r + " (" + low.s + ").";
    return s;
  }

  // -- flux live (sans clé) --------------------------------------------------
  function fetchLive(snap) {
    // EUR/USD via Frankfurter (BCE)
    fetch("https://api.frankfurter.dev/v1/latest?base=USD&symbols=EUR")
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var eur = j && j.rates && j.rates.EUR;
        if (!eur) return;
        var usdEur = 1 / eur; // EUR/USD
        snap.series.eur_usd = {
          label: "EUR / USD", unit: "", value: usdEur, regime: "info",
          spark: [], direction: 1, _live: true
        };
        addLiveCard(snap.series.eur_usd);
      })
      .catch(function () {});

    // intensité carbone UK (gCO2/kWh)
    fetch("https://api.carbonintensity.org.uk/intensity")
      .then(function (r) { return r.json(); })
      .then(function (j) {
        var d = j && j.data && j.data[0] && j.data[0].intensity;
        if (!d) return;
        snap.series.carbon_uk = {
          label: "Intensité carbone UK", unit: "gCO2/kWh",
          value: d.actual != null ? d.actual : d.forecast,
          regime: "info", spark: [], _live: true
        };
        addLiveCard(snap.series.carbon_uk);
      })
      .catch(function () {});
  }

  function addLiveCard(s) {
    var grid = document.getElementById("livegrid");
    if (!grid) return;
    grid.appendChild(renderCard(s, { live: true, dp: s.label.indexOf("EUR") === 0 ? 4 : 0 }));
  }

  // -- assemblage ------------------------------------------------------------
  function render(snap) {
    var root = document.getElementById("root");
    root.replaceChildren();
    root.appendChild(renderHero(snap));

    root.appendChild(section("Pétrole", ["brent", "wti", "brent_wti_spread", "crude_stocks_us"], snap, "petrole"));
    root.appendChild(section("Gaz", ["henry_hub", "gas_storage_eu"], snap, "gaz"));
    root.appendChild(section("Électricité", ["elec_fr", "elec_de", "fossil_share_fr", "co2_fr"], snap, "electricite"));
    root.appendChild(section("Positionnement (CFTC)", ["cftc_wti_net", "cftc_natgas_net"], snap));

    // section live
    var live = el("section", "series-section");
    var h = el("div", "section-h");
    h.appendChild(el("h2", null, "Live · sans clé"));
    h.appendChild(el("div", "hr"));
    live.appendChild(h);
    var lg = el("div", "grid"); lg.id = "livegrid";
    live.appendChild(lg);
    root.appendChild(live);

    root.appendChild(renderFooter(snap));

    // horodatage
    var t = document.getElementById("snaptime");
    if (snap.generated) {
      var dt = new Date(snap.generated);
      t.textContent = "snapshot " + dt.toLocaleString(english ? "en-GB" : "fr-FR", { dateStyle: "short", timeStyle: "short" }) + (snap.sample ? (english ? " · sample" : " · exemple") : "");
    }

    fetchLive(snap);
  }

  function renderFooter(snap) {
    var f = el("section", "foot");
    f.id = "methodologie";
    var left = el("div");
    left.appendChild(el("h2", null, "Méthodologie"));
    var m = snap.methodology || {};
    var p1 = el("p");
    p1.textContent = english
      ? "Each series uses a rolling z-score over about " + (m.zscore_window || 252)
        + " readings and momentum over " + (m.momentum_lag || 20) + " readings. "
        + tr(m.blend || "") + " Storage and inventory scores are inverted because lower stocks imply more stress."
      : "Chaque série est normalisée en z-score sur une fenêtre glissante d'environ "
      + (m.zscore_window || 252) + " points, combinée à un momentum (variation sur "
      + (m.momentum_lag || 20) + " points). " + (m.blend || "")
      + " Les séries de stockage et de stocks sont inversées (un niveau bas accroît le stress).";
    left.appendChild(p1);
    var p2 = el("p");
    p2.appendChild(document.createTextNode(english ? "Levels · " : "Régimes : "));
    [["détendu", "var(--cool)", " <30 · "], ["normal", "var(--warm)", " 30–55 · "],
     ["tendu", "var(--hot)", " 55–75 · "], ["crise", "var(--crit)", " >75."]]
      .forEach(function (r) {
        var b = el("b", null, r[0]); b.style.color = r[1];
        p2.appendChild(b); p2.appendChild(document.createTextNode(r[2]));
      });
    p2.appendChild(document.createTextNode(
      english ? " The score uses relative weights of 30 for oil, 25 for gas, 20 for power and 15 for positioning. Only groups with a score count. The exchange rate is shown for context." :
      " Le calcul attribue un poids de 30 au pétrole, de 25 au gaz, de 20 à l’électricité et de 15 au positionnement. Seules les familles disposant d’un score entrent dans la moyenne. Le change reste indicatif."));
    left.appendChild(p2);
    if (snap.notes && snap.notes.length) {
      var n = el("p", "note");
      n.textContent = "⚠ " + snap.notes.map(notice).join(" · ");
      left.appendChild(n);
    }
    f.appendChild(left);

    var right = el("div");
    right.appendChild(el("h2", null, "Sources primaires"));
    var ul = el("ul");
    (snap.sources || []).forEach(function (s) {
      var li = el("li");
      var a = el("a", null, s.name);
      a.href = s.url; a.target = "_blank"; a.rel = "noopener noreferrer";
      li.appendChild(a);
      li.appendChild(el("span", null, s.series));
      ul.appendChild(li);
    });
    right.appendChild(ul);
    f.appendChild(right);
    return f;
  }

  // -- bootstrap -------------------------------------------------------------
  fetch("snapshot.json", { cache: "no-store" })
    .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
    .then(render)
    .catch(function (e) {
      var root = document.getElementById("root");
      root.replaceChildren();
      var d = el("div", "err");
      d.textContent = english ? "Snapshot unavailable. Check that the data file has been published." : "Données indisponibles. La dernière publication n’a pas pu être lue.";
      root.appendChild(d);
      document.getElementById("snaptime").textContent = tr("hors-ligne");
      document.getElementById("livedot").classList.remove("live");
    });
})();
