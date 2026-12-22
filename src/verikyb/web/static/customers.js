// The Profile tab's hierarchy (Cytoscape.js) and the Finances tab's charts (Chart.js), drawn from
// the JSON each element carries; the server has already worked out what to draw. Every graph and
// chart has a table beside it with the same data, so a library that fails to load leaves the
// tables, and the page, as they are. htmx.onLoad runs on the first page and on every tab htmx loads.
"use strict";

// The series colours, in a fixed order checked for colour-blind readers; every chart also has a legend
// and a table of the same numbers.
const SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const NODE_COLOURS = { customer: "#257de0", company: "#5b6b82", person: "#00b894", parent: "#f47230" };
const FONT = '"Inter", "Segoe UI", system-ui, sans-serif';

htmx.onLoad((root) => {
  if (typeof cytoscape !== "undefined") {
    root.querySelectorAll("[data-hierarchy]").forEach(drawHierarchy);
  }
  if (typeof Chart !== "undefined") {
    root.querySelectorAll("canvas[data-chart]").forEach(drawChart);
  }
});

function drawHierarchy(element) {
  const profile = JSON.parse(element.dataset.hierarchy);
  const detail = document.getElementById(element.dataset.detail);
  const graph = cytoscape({
    container: element,
    elements: [
      ...profile.nodes.map((node) => ({ data: { ...node, colour: NODE_COLOURS[node.kind] } })),
      ...profile.links.map((link, index) => ({
        data: { id: `link-${index}`, source: link.owner, target: link.owned, label: link.label },
      })),
    ],
    // Owners and parents above what they own; a circular holding still draws, as a loop back up.
    layout: { name: "breadthfirst", directed: true, padding: 16, spacingFactor: 1.1 },
    maxZoom: 1.25, // two companies alone would otherwise be drawn as large as the box
    style: [
      {
        selector: "node",
        style: {
          label: "data(label)",
          "background-color": "data(colour)",
          "font-family": FONT,
          "font-size": 12,
          color: "#1f2937",
          "text-wrap": "wrap",
          "text-max-width": 120,
          "text-valign": "bottom",
          "text-margin-y": 4,
          "text-background-color": "#fff",
          "text-background-opacity": 0.85,
        },
      },
      {
        selector: "edge",
        style: { label: "data(label)", "font-family": FONT, "font-size": 10, color: "#4b5868", "line-color": "#c3ccda", "target-arrow-color": "#c3ccda", "text-background-color": "#fff", "text-background-opacity": 0.85, width: 1.5, "curve-style": "bezier", "target-arrow-shape": "triangle" },
      },
    ],
  });
  // textContent, never innerHTML: names come from registries, and are shown as text.
  graph.on("tap", "node", (event) => {
    const node = event.target.data();
    const where = node.country ? `, ${node.country}` : "";
    const sources = node.evidence_ids.length ? node.evidence_ids.join(", ") : "no evidence ID";
    detail.textContent = `${node.label} (${node.kind}${where}). Source: ${sources}`;
  });
}

function drawChart(canvas) {
  Chart.defaults.font.family = FONT;
  Chart.defaults.font.size = 13;
  Chart.defaults.color = "#4b5868";
  Chart.defaults.borderColor = "#e8edf4";
  Chart.defaults.locale = "en-GB"; // 4,815,200 on the axis, as in the table beside it, wherever the reader's browser is from
  Chart.defaults.animation.duration = 300;
  const chart = JSON.parse(canvas.dataset.chart);
  const bars = canvas.dataset.kind !== "ratios"; // amounts and counts are bars, from zero; ratios are lines
  const spend = canvas.dataset.kind === "spend"; // small parts of a cent: written in full, not as 0 or 5E-5
  const datasets = chart.datasets.map((series, index) => {
    const colour = SERIES[(series.colour ?? index) % SERIES.length];
    return {
      backgroundColor: colour,
      borderColor: bars ? "#fff" : colour,
      borderWidth: bars ? 1 : 2,
      borderRadius: bars ? 4 : 0,
      pointRadius: 4,
      maxBarThickness: 34,
      label: series.label,
      data: series.data, // null stays null: Chart.js leaves a gap, never a zero
      spanGaps: false,
    };
  });
  new Chart(canvas, {
    type: bars ? "bar" : "line",
    data: { labels: chart.labels, datasets },
    options: {
      maintainAspectRatio: false, // it fills its box, whose height is in verikyb.css
      interaction: { mode: "index", intersect: false },
      scales: {
        x: { grid: { display: false }, ticks: { maxRotation: chart.labels.length > 10 ? 0 : 50 } }, // of many days, only some are named, level
        y: { beginAtZero: bars, title: { display: true, text: chart.currency || chart.unit }, ticks: spend ? { format: { notation: "standard", maximumSignificantDigits: 6 } } : {} },
      },
      // Also for a single series: a line alone does not say which ratio it is. The spend chart's heading does.
      plugins: { legend: { display: !spend, position: "bottom", labels: { usePointStyle: true, boxHeight: 7 } } },
    },
  });
}
