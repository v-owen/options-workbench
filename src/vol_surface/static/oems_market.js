const $ = (id) => document.getElementById(id);
const time = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" });
const number = new Intl.NumberFormat(undefined, { maximumFractionDigits: 6 });
const signed = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2, signDisplay: "exceptZero" });

function display(value) {
  return value === null ? "—" : number.format(value);
}

function stamp(value) {
  return value ? time.format(new Date(value)) : "unavailable";
}

function message(text, error = false) {
  const element = $("hedgeMessage");
  element.textContent = text;
  element.hidden = !text;
  element.classList.toggle("error", error);
}

export function quoteLine(snapshot, quote) {
  return `${snapshot.source} · Bid ${display(quote.bid)} · Ask ${display(quote.ask)} · Last ${display(quote.last)} ${snapshot.currency} · ${quote.time_label} ${stamp(quote.as_of)} · Fetched ${stamp(snapshot.fetched_at)}`;
}

export function optionSnapshot(request, contract) {
  const { market, symbol, expiry, strike, option_type } = contract;
  return request("/market/option", "POST", { market, symbol, expiry, strike, option_type });
}

export function priceFor(quote, side) {
  const twoSided = quote.bid > 0 && quote.ask > 0 && quote.bid <= quote.ask;
  const basis = side === "buy" ? "ask" : "bid";
  if (twoSided) return { price: quote[basis], basis };
  return { price: quote.last, basis: "last" };
}

function tableRow(table, values) {
  const row = table.insertRow();
  for (const value of values) row.insertCell().textContent = value;
}

function emptyRow(table, columns, text) {
  const cell = table.insertRow().insertCell();
  cell.colSpan = columns;
  cell.className = "blotter-empty";
  cell.textContent = text;
}

export function initMarket(request, onHedgeRecorded) {
  let preview;
  let previewTimer;
  let previewVersion = 0;
  const form = $("marketControls");
  const quote = $("marketQuote");
  const record = $("recordHedge");

  function instrument() {
    return { market: $("hedgeMarket").value, symbol: $("hedgeSymbol").value.trim() };
  }

  function showQuote(snapshot) {
    quote.textContent = `${snapshot.symbol} · ${quoteLine(snapshot, snapshot.underlying)}`;
  }

  function invalidatePreview() {
    previewVersion += 1;
    preview = undefined;
    clearTimeout(previewTimer);
    $("hedgePreview").hidden = true;
    record.hidden = true;
  }

  function instrumentChanged() {
    invalidatePreview();
    message("");
    quote.textContent = "Refresh for the latest stock snapshot.";
  }

  function setInstrument(market, symbol) {
    $("hedgeMarket").value = market;
    $("hedgeSymbol").value = symbol;
    instrumentChanged();
  }

  async function refreshQuote() {
    const selection = instrument();
    const key = JSON.stringify(selection);
    const button = $("refreshMarket");
    if (!selection.symbol || button.disabled) return;
    button.disabled = true;
    try {
      const snapshot = await request("/market", "POST", selection);
      if (key === JSON.stringify(instrument())) showQuote(snapshot);
    } catch (error) {
      if (key === JSON.stringify(instrument())) quote.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  function renderPreview(snapshot) {
    const table = $("hedgePositions");
    table.replaceChildren();
    if (!snapshot.positions.length) emptyRow(table, 5, "No open option positions for this underlying.");
    for (const position of snapshot.positions) {
      tableRow(table, [
        `${position.expiry} · ${position.strike} ${position.option_type === "call" ? "C" : "P"}`,
        signed.format(position.contracts), display(position.multiplier),
        position.delta === null ? "—" : `${display(position.delta)} · ${position.delta_basis ?? "source N/A"}`,
        position.stock_delta === null ? "—" : signed.format(position.stock_delta),
      ]);
    }
    const net = snapshot.net_delta === null ? "unavailable" : signed.format(snapshot.net_delta);
    $("hedgeExposure").textContent = `Stock ${signed.format(snapshot.stock_shares)} shares · Net delta ${net}`;
    const suggestion = snapshot.suggestion;
    $("hedgeSuggestion").textContent = snapshot.note ?? (
      `${suggestion.shares > 0 ? "Buy" : "Sell"} ${number.format(Math.abs(suggestion.shares))} shares at ${suggestion.price} ${snapshot.currency} (${suggestion.price_basis}) · Estimated residual ${signed.format(suggestion.residual_delta)} · Snapshot fetched ${stamp(snapshot.fetched_at)}`
    );
    $("hedgePreview").hidden = false;
    if (!suggestion) return;
    preview = suggestion.id;
    record.hidden = false;
    previewTimer = setTimeout(() => {
      record.hidden = true;
      preview = undefined;
      message("Preview expired. Calculate the hedge again.");
    }, suggestion.valid_seconds * 1000);
  }

  async function calculate() {
    if (!form.reportValidity()) return;
    const button = $("previewHedge");
    invalidatePreview();
    const version = previewVersion;
    const selection = instrument();
    message("");
    button.disabled = true;
    try {
      const snapshot = await request("/hedges/preview", "POST", selection);
      if (version !== previewVersion) return;
      showQuote(snapshot);
      renderPreview(snapshot);
    } catch (error) {
      if (version === previewVersion) message(error.message, true);
    } finally {
      button.disabled = false;
    }
  }

  async function reloadLedger() {
    try {
      const fills = await request("/hedges");
      const table = $("hedgeLedger");
      table.replaceChildren();
      if (!fills.length) emptyRow(table, 6, "Paper hedge fills appear here.");
      for (const fill of fills) {
        tableRow(table, [
          `${fill.market} · ${fill.symbol}`, signed.format(fill.shares),
          `${fill.price} ${fill.currency}`, fill.price_basis, fill.source, stamp(fill.executed_at),
        ]);
      }
    } catch (error) {
      message(error.message, true);
    }
  }

  record.addEventListener("click", async () => {
    if (!preview) return;
    const version = previewVersion;
    record.disabled = true;
    try {
      const fill = await request("/hedges", "POST", { id: preview });
      if (version === previewVersion) {
        invalidatePreview();
        $("hedgeLedger").closest("details").open = true;
        message(`Recorded ${signed.format(fill.shares)} shares of ${fill.symbol} at ${fill.price} ${fill.currency}.`);
      }
      await Promise.all([reloadLedger(), onHedgeRecorded()]);
    } catch (error) {
      if (version !== previewVersion) return;
      if (error.cause === 409) invalidatePreview();
      message(error.message, true);
    } finally {
      record.disabled = false;
    }
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    refreshQuote();
  });
  $("previewHedge").addEventListener("click", calculate);
  $("hedgeSymbol").addEventListener("input", instrumentChanged);
  $("hedgeMarket").addEventListener("change", instrumentChanged);
  $("watchMarket").addEventListener("change", () => {
    if ($("watchMarket").checked) refreshQuote();
  });
  setInterval(() => {
    if ($("watchMarket").checked && !document.hidden && !$("oemsPane").hidden) refreshQuote();
  }, 30_000);
  return { invalidatePreview, reloadLedger, setInstrument };
}
