// The Profile tab's hierarchy (Cytoscape.js) and the Finances tab's charts (Chart.js), drawn from
// the JSON each element carries; the server has already worked out what to draw. Every graph and
// chart has a table beside it with the same data, so a library that fails to load leaves the
// tables, and the page, as they are. htmx.onLoad runs on the first page and on every tab htmx loads.
"use strict";

const NODE_COLOURS = { customer: "#0d6efd", company: "#6c757d", person: "#198754", parent: "#fd7e14" };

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
    style: [
      {
        selector: "node",
        style: {
          label: "data(label)",
          "background-color": "data(colour)",
          "font-size": 10,
          "text-wrap": "wrap",
          "text-max-width": 120,
          "text-valign": "bottom",
        },
      },
      {
        selector: "edge",
        style: { label: "data(label)", "font-size": 8, width: 1.5, "curve-style": "bezier", "target-arrow-shape": "triangle" },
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
  const chart = JSON.parse(canvas.dataset.chart);
  const figures = ["figures", "spend", "counts"].includes(canvas.dataset.kind); // bars on one axis: filed figures, the admin's spend by day, or counts
  const datasets = chart.datasets.map((series) => ({
    label: series.label,
    data: series.data, // null stays null: Chart.js leaves a gap, never a zero
    yAxisID: figures ? "y" : series.axis,
    spanGaps: false,
  }));
  const scales = figures
    ? { y: { beginAtZero: true, title: { display: true, text: chart.currency || chart.unit } } }
    : {
        times: { position: "left", title: { display: true, text: "times" } },
        percent: { position: "right", title: { display: true, text: "%" }, grid: { drawOnChartArea: false } },
      };
  new Chart(canvas, {
    type: figures ? "bar" : "line",
    data: { labels: chart.labels, datasets },
    options: { responsive: true, scales, plugins: { legend: { position: "bottom" } } },
  });
}
