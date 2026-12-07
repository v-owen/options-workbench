import { initMarket, optionSnapshot, priceFor, quoteLine } from "/static/oems_market.js?v=0.3.2";
import { initExecution, venueLabel } from "/static/oems_execution.js?v=0.3.2";

const $ = (id) => document.getElementById(id);
const statuses = {
  working: "Working",
  partially_filled: "Part filled",
  filled: "Filled",
  cancelled: "Cancelled",
  expired: "Expired",
};
const actionLabels = { fill: "Record fill", amend: "Amend", cancel: "Cancel order", route: "Route to mock exchange" };
const timeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" });

function quoteNumber(value, digits = 4) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "N/A";
  return Number(value).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: digits });
}

function quoteTime(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : timeFormat.format(date);
}

function quoteMetric(label, value, className = "") {
  const item = document.createElement("div");
  item.className = `quote-metric ${className}`.trim();
  const term = document.createElement("dt");
  term.textContent = label;
  const description = document.createElement("dd");
  description.textContent = value;
  item.append(term, description);
  return item;
}

function renderTicketQuote(container, snapshot, option, limitBasis) {
  container.replaceChildren();
  container.classList.remove("error");

  const head = document.createElement("div");
  head.className = "quote-card-head";
  const source = document.createElement("span");
  source.className = "quote-source";
  source.textContent = snapshot.source || "Option quote";
  const currency = document.createElement("span");
  currency.className = "quote-currency";
  currency.textContent = snapshot.currency || "";
  head.append(source, currency);

  const prices = document.createElement("dl");
  prices.className = "quote-prices";
  prices.append(
    quoteMetric("Bid", quoteNumber(option.bid), "quote-bid"),
    quoteMetric("Ask", quoteNumber(option.ask), "quote-ask"),
    quoteMetric("Last", quoteNumber(option.last)),
  );

  const details = document.createElement("dl");
  details.className = "quote-details";
  details.append(
    quoteMetric("Delta", quoteNumber(option.delta)),
    quoteMetric("Delta from", option.delta_basis ?? "N/A"),
    quoteMetric("Shares / contract", option.multiplier ?? "N/A"),
  );

  const foot = document.createElement("div");
  foot.className = "quote-card-foot";
  const observed = quoteTime(option.as_of);
  const fetched = quoteTime(snapshot.fetched_at);
  const timing = document.createElement("span");
  timing.textContent = observed
    ? `${option.time_label || "Quote"}: ${observed}`
    : fetched ? `Fetched: ${fetched}` : "Time unavailable";
  foot.append(timing);
  if (limitBasis) {
    const note = document.createElement("span");
    note.className = "quote-limit-note";
    note.textContent = `Limit set from ${limitBasis}`;
    foot.append(note);
  }

  container.append(head, prices, details, foot);
  container.hidden = false;
}

function renderTicketQuoteError(container, text) {
  container.replaceChildren();
  container.classList.add("error");
  container.textContent = text;
  container.hidden = false;
}

export async function request(path, method = "GET", data) {
  const response = await fetch(`/api/oems${path}`, data ? {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  } : {});
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(body.detail)
      ? body.detail.map((field) => `${field.loc.at(-1)}: ${field.msg}`).join(" · ")
      : body.detail;
    const explanation = response.status === 404 && detail === "Not Found"
      ? "The running app does not have this feature yet. Restart Options Workbench, then refresh this page."
      : detail || `HTTP ${response.status}`;
    throw new Error(explanation, { cause: response.status });
  }
  return body;
}

function newOrderId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
}

function message(element, text, error = false) {
  element.textContent = text;
  element.hidden = !text;
  element.classList.toggle("error", error);
}

function contractText(order) {
  return `${order.expiry} · ${order.strike} ${order.option_type === "call" ? "C" : "P"}`;
}

function premium(value, currency) {
  return value === null ? "—" : `${value} ${currency}`;
}

function contractCell(row, order) {
  const cell = row.insertCell();
  cell.className = "order-contract";
  cell.textContent = `${order.market} · ${order.symbol}`;
  const detail = document.createElement("span");
  detail.className = "contract-detail";
  detail.textContent = contractText(order);
  cell.append(detail);
}

function sideCell(row, order) {
  const cell = row.insertCell();
  cell.className = `order-${order.side}`;
  cell.textContent = order.side === "buy" ? "Buy" : "Sell";
}

function referenceCell(row, orderId) {
  const cell = row.insertCell();
  cell.textContent = orderId.slice(0, 8);
  cell.title = orderId;
}

function emptyRow(table, columns, caption) {
  const cell = table.insertRow().insertCell();
  cell.colSpan = columns;
  cell.className = "blotter-empty";
  cell.textContent = caption;
}

export function initOems() {
  const ticket = $("orderTicket");
  const notice = $("oemsMessage");
  const dialog = $("orderDialog");
  const actionForm = $("orderAction");
  const actionNotice = $("actionMessage");
  let action;
  let attemptedTicket;
  let loadCount = 0;
  let choiceRequest = 0;
  const market = initMarket(request, () => execution.reloadTca());
  const execution = initExecution({
    request, newOrderId, ticketContract,
    onBookPublished: () => {
      market.invalidatePreview();
      return reload();
    },
  });

  function ticketContract() {
    return {
      market: $("orderMarket").value,
      symbol: $("orderSymbol").value,
      expiry: $("orderExpiry").value,
      strike: $("orderStrike").value,
      option_type: $("orderRight").value,
    };
  }

  function marketChanged() {
    const hk = $("orderMarket").value === "HK";
    $("orderSymbol").placeholder = hk ? "00700" : "SPY";
    $("contractFinderHint").textContent =
      `Browse real expiries and strikes. Leave the symbol blank to start with ${hk ? "00700" : "SPY"}.`;
    invalidateContractChoices();
  }

  function updateTicketReview() {
    const symbol = $("orderSymbol").value.trim().toUpperCase();
    const expiry = $("orderExpiry").value;
    const strike = $("orderStrike").value;
    const quantity = $("orderQty").value || "0";
    if (!symbol || !expiry || !strike) {
      $("ticketReview").textContent = "Complete the contract details to request a quote.";
      return;
    }
    const right = $("orderRight").value === "call" ? "Call" : "Put";
    const side = $("orderSide").value === "buy" ? "Buy" : "Sell";
    const order = $("orderType").value === "market"
      ? "Market"
      : $("orderLimit").value ? `Limit ${$("orderLimit").value}` : "Limit price needed";
    $("ticketReview").textContent =
      `${$("orderMarket").value} · ${symbol} · ${expiry} · ${strike} ${right} · ${side} ${quantity} · ${order}`;
  }

  function updateLimitControl() {
    const limit = $("orderType").value === "limit";
    $("orderLimitField").hidden = !limit;
    $("orderLimit").disabled = !limit;
    $("orderLimit").required = limit;
  }

  function invalidateContractChoices() {
    choiceRequest += 1;
    $("contractChoices").hidden = true;
    $("contractChoiceNote").classList.remove("error");
    $("browseContracts").disabled = false;
    $("browseContracts").textContent = "Find contracts";
  }

  function fillChoiceSelect(select, values, selected) {
    select.replaceChildren();
    for (const value of values) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value;
      option.selected = value === selected;
      select.append(option);
    }
  }

  function applyContractChoice(expiry, strike) {
    $("orderExpiry").value = expiry;
    $("orderStrike").value = strike;
    $("orderLimit").value = "";
    $("ticketQuote").hidden = true;
    updateTicketReview();
  }

  async function loadContractChoices(expiry = null) {
    const button = $("browseContracts");
    const panel = $("contractChoices");
    const note = $("contractChoiceNote");
    const marketCode = $("orderMarket").value;
    const fallback = marketCode === "HK" ? "00700" : "SPY";
    const symbol = $("orderSymbol").value.trim().toUpperCase() || fallback;
    $("orderSymbol").value = symbol;
    const optionType = $("orderRight").value;
    const current = ++choiceRequest;
    button.disabled = true;
    button.textContent = "Loading contracts...";
    panel.hidden = false;
    $("availableExpiry").disabled = true;
    $("availableStrike").disabled = true;
    note.classList.remove("error");
    note.textContent = `Looking up ${symbol} ${optionType}s...`;
    try {
      const data = await request("/market/options", "POST", {
        market: marketCode, symbol, option_type: optionType, expiry,
      });
      if (current !== choiceRequest) return;
      fillChoiceSelect($("availableExpiry"), data.expiries, data.selected_expiry);
      fillChoiceSelect($("availableStrike"), data.strikes, data.suggested_strike);
      applyContractChoice(data.selected_expiry, data.suggested_strike);
      const spot = data.underlying_price === null ? "" : ` · Spot ${quoteNumber(data.underlying_price)}`;
      const strikeCount = data.total_strikes > data.strikes.length
        ? `${data.strikes.length} nearby strikes`
        : `${data.strikes.length} strikes`;
      note.textContent = `${data.source}${spot} · ${strikeCount}`;
    } catch (error) {
      if (current !== choiceRequest) return;
      note.textContent = error.message;
      note.classList.add("error");
    } finally {
      if (current === choiceRequest) {
        button.disabled = false;
        button.textContent = "Refresh contracts";
        $("availableExpiry").disabled = false;
        $("availableStrike").disabled = false;
      }
    }
  }

  function prefill(contract) {
    $("orderMarket").value = contract.market;
    $("orderSymbol").value = contract.symbol;
    $("orderExpiry").value = contract.expiry;
    $("orderStrike").value = contract.strike;
    $("orderRight").value = contract.option_type;
    $("orderSide").value = "buy";
    $("orderType").value = "limit";
    $("orderQty").value = 1;
    $("orderLimit").value = contract.ask > 0 ? contract.ask : contract.mid > 0 ? contract.mid : "";
    const quote = $("ticketQuote");
    const quoteValue = (value) => value > 0 ? value : "—";
    quote.textContent = `Surface snapshot · Bid ${quoteValue(contract.bid)} · Ask ${quoteValue(contract.ask)}`;
    quote.hidden = false;
    marketChanged();
    updateLimitControl();
    updateTicketReview();
    market.setInstrument(contract.market, contract.symbol);
    $("orderSide").focus();
  }

  function openAction(kind, order) {
    action = { kind, order };
    actionForm.reset();
    message(actionNotice, "");
    $("actionQuote").hidden = true;
    $("orderActionTitle").textContent = actionLabels[kind];
    $("orderActionContract").textContent =
      `${order.market} · ${order.symbol} · ${contractText(order)}${kind === "cancel" ? ` · ${order.remaining_quantity} remaining` : ""}`;
    const amend = kind === "amend";
    const fill = kind === "fill";
    const hasPrice = fill || (amend && order.order_type === "limit");
    $("actionQtyField").hidden = !(fill || amend);
    $("actionQty").disabled = !(fill || amend);
    $("actionQty").required = fill || amend;
    $("actionQty").min = amend ? order.filled_quantity + 1 : 1;
    $("actionQty").max = amend ? 100_000 : order.remaining_quantity;
    $("actionQty").value = amend ? order.quantity : order.remaining_quantity;
    $("actionQtyLabel").textContent = amend ? "Total contracts" : "Contracts to fill";
    $("actionPriceField").hidden = !hasPrice;
    $("actionPrice").disabled = !hasPrice;
    $("actionPrice").required = hasPrice;
    $("actionPrice").value = order.limit_price ?? "";
    $("actionPriceLabel").textContent = amend ? "Limit premium per unit" : "Fill premium per unit";
    $("actionMarketPrice").hidden = !fill;
    $("actionSubmit").textContent = amend ? "Save amendment" : actionLabels[kind];
    $("actionSubmit").disabled = false;
    dialog.showModal();
  }

  function render({ orders, executions }) {
    const ordersBody = $("ordersBody");
    const executionsBody = $("executionsBody");
    ordersBody.replaceChildren();
    executionsBody.replaceChildren();
    const working = orders.filter((order) => order.remaining_quantity > 0).length;
    $("orderSummary").textContent = `${working} working · ${orders.length} total`;
    if (!orders.length) emptyRow(ordersBody, 9, "No paper orders yet.");
    if (!executions.length) emptyRow(executionsBody, 7, "Recorded fills appear here.");

    for (const order of orders) {
      const row = ordersBody.insertRow();
      contractCell(row, order);
      referenceCell(row, order.id);
      sideCell(row, order);
      row.insertCell().textContent = order.limit_price === null ? "Market" : premium(order.limit_price, order.currency);
      row.insertCell().textContent = `${order.filled_quantity} / ${order.quantity}`;
      row.insertCell().textContent = premium(order.average_fill_price, order.currency);
      row.insertCell().textContent = venueLabel(order.venue);
      const status = row.insertCell();
      status.className = `order-status order-state-${order.status}`;
      status.textContent = statuses[order.status];
      const actions = row.insertCell();
      if (order.remaining_quantity === 0) continue;
      const group = document.createElement("div");
      group.className = "order-actions";
      const commands = [["book", "Book"], ["amend", "Amend"], ["cancel", "Cancel"]];
      if (order.venue === "manual") commands.unshift(["fill", "Fill"], ["route", "Route"]);
      for (const [kind, label] of commands) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "chip";
        button.textContent = label;
        button.addEventListener("click", () => {
          if (kind === "book") {
            execution.setContract(order, true);
          } else {
            openAction(kind, order);
          }
        });
        group.append(button);
      }
      actions.append(group);
    }

    for (const fill of executions) {
      const row = executionsBody.insertRow();
      contractCell(row, fill);
      referenceCell(row, fill.order_id);
      sideCell(row, fill);
      row.insertCell().textContent = fill.quantity;
      row.insertCell().textContent = premium(fill.price, fill.currency);
      row.insertCell().textContent = venueLabel(fill.venue);
      row.insertCell().textContent = timeFormat.format(new Date(fill.executed_at));
    }
  }

  async function reload() {
    const load = ++loadCount;
    try {
      const snapshot = await request("/blotter");
      if (load === loadCount) render(snapshot);
    } catch (error) {
      if (load === loadCount) message(notice, `Could not load the blotter. ${error.message}`, true);
    }
  }

  ticket.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.submitter;
    const data = Object.fromEntries(new FormData(ticket));
    data.quantity = Number(data.quantity);
    data.limit_price ??= null;
    const key = JSON.stringify(data);
    if (!attemptedTicket || attemptedTicket.key !== key) attemptedTicket = { key, id: newOrderId() };
    button.disabled = true;
    message(notice, "");
    try {
      await request("/orders", "POST", { ...data, id: attemptedTicket.id });
      attemptedTicket = null;
      message(notice, "Paper order submitted.");
      await reload();
    } catch (error) {
      message(notice, error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  actionForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const { kind, order } = action;
    const submit = $("actionSubmit");
    const base = `/orders/${order.id}`;
    const data = { revision: order.revision };
    submit.disabled = true;
    $("actionClose").disabled = true;
    message(actionNotice, "");
    try {
      if (kind === "fill") {
        await request(`${base}/executions`, "POST", {
          ...data, quantity: $("actionQty").valueAsNumber, price: $("actionPrice").value,
        });
        market.invalidatePreview();
      } else if (kind === "amend") {
        await request(base, "PATCH", {
          ...data, quantity: $("actionQty").valueAsNumber, limit_price: $("actionPrice").value || null,
        });
        if (order.venue === "mock_exchange") market.invalidatePreview();
      } else if (kind === "route") {
        await request(`${base}/route/mock`, "POST", data);
        market.invalidatePreview();
      } else {
        await request(`${base}/cancel`, "POST", data);
      }
      dialog.close();
      message(notice, {
        fill: "Paper fill recorded.", amend: "Paper order amended.", cancel: "Paper order cancelled.",
        route: "Paper order routed to the mock exchange.",
      }[kind]);
      await Promise.all([reload(), execution.reload()]);
    } catch (error) {
      message(actionNotice, error.message, true);
      if (error.cause === 409) await reload();
    } finally {
      $("actionClose").disabled = false;
      submit.disabled = false;
    }
  });

  dialog.addEventListener("cancel", (event) => {
    if ($("actionClose").disabled) event.preventDefault();
  });
  $("actionClose").addEventListener("click", () => dialog.close());
  $("refreshBlotter").addEventListener("click", () => {
    message(notice, "");
    reload();
  });
  $("orderMarket").addEventListener("change", marketChanged);
  $("orderSymbol").addEventListener("input", invalidateContractChoices);
  $("orderRight").addEventListener("change", invalidateContractChoices);
  $("orderType").addEventListener("change", updateLimitControl);
  $("browseContracts").addEventListener("click", () => loadContractChoices());
  $("availableExpiry").addEventListener("change", () => loadContractChoices($("availableExpiry").value));
  $("availableStrike").addEventListener("change", () => {
    applyContractChoice($("availableExpiry").value, $("availableStrike").value);
  });
  for (const id of [
    "orderMarket", "orderSymbol", "orderExpiry", "orderStrike", "orderRight",
    "orderSide", "orderType", "orderQty", "orderLimit",
  ]) {
    $(id).addEventListener("input", updateTicketReview);
    $(id).addEventListener("change", updateTicketReview);
  }
  for (const link of document.querySelectorAll("#oemsPane .oems-jump a")) {
    link.addEventListener("click", () => {
      const target = document.querySelector(link.getAttribute("href"));
      const tool = target?.closest("details.oems-tool");
      if (tool) tool.open = true;
    });
  }
  $("fetchTicketQuote").addEventListener("click", async () => {
    const fields = ["orderSymbol", "orderExpiry", "orderStrike"];
    if (!fields.every((id) => $(id).reportValidity())) return;
    updateTicketReview();
    const contract = ticketContract();
    const button = $("fetchTicketQuote");
    const quote = $("ticketQuote");
    button.disabled = true;
    quote.hidden = true;
    try {
      const snapshot = await optionSnapshot(request, contract);
      if (JSON.stringify(contract) !== JSON.stringify(ticketContract())) return;
      const { option } = snapshot;
      let limitBasis = null;
      if ($("orderType").value === "limit" && !$("orderLimit").value) {
        const { price, basis } = priceFor(option, $("orderSide").value);
        if (price !== null) {
          $("orderLimit").value = Number(price.toFixed(6));
          limitBasis = basis;
          updateTicketReview();
        }
      }
      renderTicketQuote(quote, snapshot, option, limitBasis);
    } catch (error) {
      if (JSON.stringify(contract) !== JSON.stringify(ticketContract())) return;
      renderTicketQuoteError(quote, error.message);
    } finally {
      button.disabled = false;
    }
  });
  $("actionMarketPrice").addEventListener("click", async () => {
    const current = action;
    const input = $("actionPrice");
    const original = input.value;
    const button = $("actionMarketPrice");
    button.disabled = true;
    try {
      const snapshot = await optionSnapshot(request, current.order);
      const { price, basis } = priceFor(snapshot.option, current.order.side);
      if (action !== current || !dialog.open || input.value !== original) return;
      if (price === null) throw new Error("The provider returned no usable price.");
      input.value = Number(price.toFixed(6));
      const summary = `Using ${basis} · ${quoteLine(snapshot, snapshot.option)}`;
      $("actionQuote").textContent = summary;
      $("actionQuote").hidden = false;
    } catch (error) {
      if (action === current && dialog.open) message(actionNotice, error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  $("actionPrice").addEventListener("input", () => { $("actionQuote").hidden = true; });
  for (const id of ["orderMarket", "orderSymbol", "orderExpiry", "orderStrike", "orderRight"]) {
    $(id).addEventListener("input", () => { $("ticketQuote").hidden = true; });
  }
  updateLimitControl();
  updateTicketReview();
  return { reload: () => Promise.all([reload(), market.reloadLedger(), execution.reload()]), prefill };
}
