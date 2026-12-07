const $ = (id) => document.getElementById(id);
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 7 });
const signed = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2, signDisplay: "exceptZero" });
const money = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: "exceptZero" });
const time = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "short" });
const policies = ["immediate", "band"];

function pnlText(value) {
  return value === null ? "—" : money.format(Number(value));
}

function markText(value) {
  return value === null ? "—" : number.format(Number(value));
}

function pnlColor(element, value) {
  element.classList.toggle("pnl-positive", Number(value) > 0);
  element.classList.toggle("pnl-negative", Number(value) < 0);
}

function cells(table, values) {
  const row = table.insertRow();
  for (const value of values) row.insertCell().textContent = value;
  return row;
}

function empty(table, columns, text) {
  const cell = cells(table, [text]).cells[0];
  cell.className = "blotter-empty";
  cell.colSpan = columns;
}

function label(policy, replay) {
  return policy === "immediate" ? "Immediate" : `${replay.strategies.band.band}-share band`;
}

function showReport(report) {
  const rows = $("positionRows");
  const summary = $("positionSummary");
  rows.replaceChildren();
  summary.replaceChildren();
  if (!report.positions.length) {
    empty(rows, 9, "Fill a paper order or record a stock hedge to open a position.");
    return;
  }
  for (const total of report.summary) {
    const p = document.createElement("p");
    const realized = document.createElement("strong");
    const unrealized = document.createElement("strong");
    realized.textContent = pnlText(total.realized_pnl);
    unrealized.textContent = pnlText(total.unrealized_pnl);
    pnlColor(realized, total.realized_pnl);
    pnlColor(unrealized, total.unrealized_pnl);
    p.append(
      `${total.currency} · Realized `, realized, " · Unrealized ", unrealized,
      ` · ${total.mark_coverage.join("/")} open positions marked`,
      ` · ${total.realized_coverage.join("/")} realized P&L available`,
    );
    summary.append(p);
  }
  for (const position of report.positions) {
    const instrument = position.expiry
      ? `${position.market} · ${position.symbol} · ${position.expiry} · ${position.strike} ${position.option_type === "call" ? "C" : "P"}`
      : `${position.market} · ${position.symbol} · Stock`;
    const origin = position.mark_source ? `${position.mark_source} · ${position.mark_basis}` : "—";
    const row = cells(rows, [
      instrument, signed.format(position.quantity), position.multiplier ?? "—", markText(position.average_cost),
      markText(position.mark), origin, pnlText(position.realized_pnl), pnlText(position.unrealized_pnl),
      position.issue ?? (position.quantity ? "Open" : "Flat"),
    ]);
    if (position.mark_as_of) {
      const timestamp = document.createElement("span");
      timestamp.className = "contract-detail";
      timestamp.textContent = time.format(new Date(position.mark_as_of));
      row.cells[5].append(timestamp);
    }
    pnlColor(row.cells[6], position.realized_pnl);
    pnlColor(row.cells[7], position.unrealized_pnl);
    row.cells[8].classList.toggle("position-pending", Boolean(position.issue));
  }
}

function showReplayChart(replay) {
  if (!window.Plotly || $("riskPane").hidden) return;
  const chart = $("replayChart");
  const data = policies.map((policy, index) => ({
    type: "scatter",
    mode: "lines+markers",
    name: label(policy, replay),
    x: replay.path.map((mark) => mark.time),
    y: replay.strategies[policy].steps.map((step) => step.pnl),
    marker: { color: index ? "#63a8ff" : "#e2a13b" },
    hovertemplate: "%{x} · %{y:,.2f} USD<extra>%{fullData.name}</extra>",
  }));
  Plotly.react(chart, data, {
    margin: { l: 62, r: 23, t: 30, b: 30 },
    paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)",
    font: { color: "#8e98a5" },
    legend: { orientation: "h", y: 1.17 },
    xaxis: { type: "category", gridcolor: "#2b3440" },
    yaxis: { title: { text: "P&L (USD)" }, gridcolor: "#2b3440", zerolinecolor: "#65707e" },
  }, { displayModeBar: false, responsive: true });
}

function showExplain(replay, policy) {
  const index = Number($("replayStep").value);
  const steps = replay.strategies[policy].steps;
  const step = steps[index];
  const prior = index ? steps[index - 1].pnl : 0;
  const parent = $("replayExplain");
  parent.replaceChildren();
  const components = [
    ["P&L change", step.pnl - prior],
    ["Delta", step.explain.delta],
    ["Gamma", step.explain.gamma],
    ["Vega", step.explain.vega],
    ["Theta", step.explain.theta],
    ["Residual", step.explain.residual],
    ["Client spread", step.explain.entry_edge],
    ["Execution costs", -step.explain.execution_cost],
  ];
  for (const [name, value] of components) {
    const item = document.createElement("p");
    const amount = document.createElement("strong");
    amount.textContent = ` ${pnlText(value)} USD`;
    pnlColor(amount, value);
    item.append(name, amount);
    parent.append(item);
  }
}

export function initRisk(request) {
  let result;
  let positionVersion = 0;

  async function refreshPositions() {
    const version = ++positionVersion;
    const button = $("refreshPositions");
    const marks = $("positionMarks").value;
    button.disabled = true;
    try {
      const report = await request(`/portfolio?marks=${marks}`);
      if (version === positionVersion) showReport(report);
    } catch (error) {
      if (version !== positionVersion) return;
      $("positionRows").replaceChildren();
      $("positionSummary").replaceChildren();
      empty($("positionRows"), 9, error.message);
    } finally {
      if (version === positionVersion) button.disabled = false;
    }
  }

  function showPolicy() {
    if (!result) return;
    const policy = $("replayPolicy").value;
    const steps = result.strategies[policy].steps;
    const table = $("replayRows");
    table.replaceChildren();
    result.path.forEach((mark, index) => {
      const step = steps[index];
      const row = cells(table, [
        mark.time, mark.event, markText(mark.spot), `${(mark.iv * 100).toFixed(1)}%`,
        mark.delta.toFixed(4), signed.format(step.delta_before), signed.format(step.hedge_shares),
        signed.format(step.delta_after), pnlText(step.pnl),
      ]);
      pnlColor(row.cells[8], step.pnl);
    });
    showExplain(result, policy);
  }

  function renderReplay(replay) {
    const scenario = replay.scenario;
    $("replayAssumptions").textContent =
      `Synthetic session · Sell ${scenario.contracts} ${scenario.symbol} ${scenario.strike} calls at ${scenario.client_price.toFixed(2)} USD · ${scenario.starting_days} days at entry · Stock hedge cost ${scenario.stock_half_spread + scenario.stock_fee} USD/share`;
    const table = $("replaySummary");
    table.replaceChildren();
    for (const policy of policies) {
      const summary = replay.strategies[policy].summary;
      const row = cells(table, [
        label(policy, replay), `${pnlText(summary.pnl)} USD`, `${summary.max_drawdown.toFixed(2)} USD`,
        summary.hedge_trades, number.format(summary.turnover), `${summary.execution_cost.toFixed(2)} USD`,
        signed.format(summary.closing_delta),
      ]);
      pnlColor(row.cells[1], summary.pnl);
    }
    const step = $("replayStep");
    const selected = step.value || "1";
    step.replaceChildren(...replay.path.map((mark, index) => new Option(`${mark.time} · ${mark.event}`, index)));
    step.value = selected;
    $("replayResults").hidden = false;
    showPolicy();
    showReplayChart(replay);
  }

  async function run() {
    const button = $("runReplay");
    if (button.disabled) return;
    const notice = $("replayMessage");
    button.disabled = true;
    notice.hidden = true;
    try {
      result = await request(`/replay?band=${$("replayBand").value}`);
      renderReplay(result);
    } catch (error) {
      notice.textContent = error.message;
      notice.classList.add("error");
      notice.hidden = false;
    } finally {
      button.disabled = false;
    }
  }

  $("positionControls").addEventListener("submit", (event) => {
    event.preventDefault();
    refreshPositions();
  });
  $("positionMarks").addEventListener("change", refreshPositions);
  $("replayControls").addEventListener("submit", (event) => {
    event.preventDefault();
    run();
  });
  $("replayPolicy").addEventListener("change", showPolicy);
  $("replayStep").addEventListener("change", () => showExplain(result, $("replayPolicy").value));
  return {
    open() {
      refreshPositions();
      if (result) showReplayChart(result);
      else run();
    },
  };
}
