import { optionSnapshot } from "/static/oems_market.js?v=0.3.2";

const $ = (id) => document.getElementById(id);
const time = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" });
const signed = new Intl.NumberFormat(undefined, {
  minimumFractionDigits: 2, maximumFractionDigits: 7, signDisplay: "exceptZero",
});
const venues = { manual: "Manual", mock_exchange: "Mock exchange", paper_hedge: "Paper stock hedge" };
export const venueLabel = (value) => venues[value] ?? value;

function contractText(contract) {
  const underlying = `${contract.market} · ${contract.symbol}`;
  if (!contract.expiry) return underlying;
  return `${underlying} · ${contract.expiry} · ${contract.strike} ${contract.option_type === "call" ? "C" : "P"}`;
}

function writeMessage(text, error = false) {
  const message = $("exchangeMessage");
  message.textContent = text;
  message.hidden = !text;
  message.classList.toggle("error", error);
}

function emptyRow(table, columns, text) {
  const cell = table.insertRow().insertCell();
  cell.colSpan = columns;
  cell.className = "blotter-empty";
  cell.textContent = text;
}

function tableRow(table, values) {
  const row = table.insertRow();
  for (const value of values) row.insertCell().textContent = value;
  return row;
}

function slippageCell(cell, value, suffix = "") {
  if (value === null) {
    cell.textContent = "—";
    cell.title = "No arrival midpoint was recorded for this fill.";
    return;
  }
  const result = Number(value);
  cell.textContent = signed.format(result) + suffix;
  cell.classList.toggle("slippage-positive", result > 0);
  cell.classList.toggle("slippage-negative", result < 0);
}

export function initExecution({ request, newOrderId, ticketContract, onBookPublished }) {
  const form = $("mockBookForm");
  const contractFields = ["bookMarket", "bookSymbol", "bookExpiry", "bookStrike", "bookRight"];
  const contract = () => Object.fromEntries(contractFields.map((id) => [$(id).name, $(id).value]));
  let attemptedBook;
  let bookVersion = 0;
  let reportVersion = 0;

  function clearPrices() {
    $("bookBid").value = "";
    $("bookAsk").value = "";
    $("bookMultiplier").value = $("bookMarket").value === "US" ? 100 : "";
    writeMessage("");
  }

  function setContract(value, jump = false) {
    const before = JSON.stringify(contract());
    $("bookMarket").value = value.market;
    $("bookSymbol").value = value.symbol;
    $("bookExpiry").value = value.expiry;
    $("bookStrike").value = value.strike;
    $("bookRight").value = value.option_type;
    if (JSON.stringify(contract()) !== before) clearPrices();
    if (jump) {
      $("exchangeTool").open = true;
      $("exchangeTitle").scrollIntoView({ block: "start" });
      $("bookBid").focus({ preventScroll: true });
    }
  }

  function loadBook(book) {
    setContract(book);
    $("bookBid").value = book.bid;
    $("bookAsk").value = book.ask;
    $("bookBidSize").value = book.bid_size;
    $("bookAskSize").value = book.ask_size;
    $("bookMultiplier").value = book.multiplier;
    writeMessage("");
    $("bookBid").focus();
  }

  async function reloadBooks() {
    const version = ++bookVersion;
    const table = $("mockBooks");
    try {
      const books = await request("/exchange/books");
      if (version !== bookVersion) return;
      table.replaceChildren();
      if (!books.length) emptyRow(table, 6, "No mock books published.");
      for (const book of books) {
        const row = tableRow(table, [
          contractText(book), `${book.bid} × ${book.bid_remaining}`, `${book.ask} × ${book.ask_remaining}`,
          book.multiplier, time.format(new Date(book.published_at)),
        ]);
        const button = document.createElement("button");
        button.type = "button";
        button.className = "chip";
        button.textContent = "Load book";
        button.addEventListener("click", () => loadBook(book));
        row.insertCell().append(button);
      }
    } catch (error) {
      if (version !== bookVersion) return;
      table.replaceChildren();
      emptyRow(table, 6, error.message);
    }
  }

  async function reloadTca() {
    const version = ++reportVersion;
    const params = new URLSearchParams();
    for (const [key, selected] of [["market", $("tcaMarket").value], ["venue", $("tcaVenue").value]]) {
      if (selected) params.set(key, selected);
    }
    const table = $("tcaFills");
    const totals = $("tcaSummary");
    totals.replaceChildren();
    try {
      const report = await request(`/tca?${params}`);
      if (version !== reportVersion) return;
      table.replaceChildren();
      if (!report.fills.length) emptyRow(table, 9, "No executions for these filters.");
      for (const total of report.summary) {
        const paragraph = document.createElement("p");
        const cost = document.createElement("strong");
        slippageCell(cost, total.slippage_cost, ` ${total.currency}`);
        const bps = total.weighted_slippage_bps === null ? "" : ` · ${signed.format(Number(total.weighted_slippage_bps))} bps`;
        paragraph.append(
          `${total.currency} · `, cost,
          `${bps} · ${total.benchmarked_fills}/${total.total_fills} fills benchmarked`,
        );
        totals.append(paragraph);
      }
      for (const fill of report.fills) {
        const row = tableRow(table, [
          contractText(fill), venueLabel(fill.venue), fill.side === "buy" ? "Buy" : "Sell",
          fill.quantity, `${fill.price} ${fill.currency}`, fill.arrival_mid ?? "—", "", "",
          time.format(new Date(fill.executed_at)),
        ]);
        if (fill.benchmark_at) row.cells[5].title = `Benchmark at ${time.format(new Date(fill.benchmark_at))}`;
        slippageCell(row.cells[6], fill.slippage_bps);
        slippageCell(row.cells[7], fill.slippage_cost, ` ${fill.currency}`);
      }
    } catch (error) {
      if (version !== reportVersion) return;
      table.replaceChildren();
      emptyRow(table, 9, error.message);
    }
  }

  $("copyTicketContract").addEventListener("click", () => setContract(ticketContract()));
  for (const id of contractFields) $(id).addEventListener("input", clearPrices);
  $("seedMockBook").addEventListener("click", async (event) => {
    if (!contractFields.every((id) => $(id).reportValidity())) return;
    const selection = contract();
    const button = event.currentTarget;
    button.disabled = true;
    writeMessage("");
    try {
      const snapshot = await optionSnapshot(request, selection);
      if (JSON.stringify(selection) !== JSON.stringify(contract())) return;
      const { bid, ask, multiplier } = snapshot.option;
      if (bid === null || ask === null || bid > ask) {
        throw new Error("The feed has no usable two-sided quote. Enter a simulated bid and ask.");
      }
      $("bookBid").value = Number(bid.toFixed(6));
      $("bookAsk").value = Number(ask.toFixed(6));
      if (multiplier !== null) $("bookMultiplier").value = multiplier;
      writeMessage(`Prices from ${snapshot.source} · Snapshot fetched ${time.format(new Date(snapshot.fetched_at))} · Set simulated depth before publishing.`);
    } catch (error) {
      if (JSON.stringify(selection) === JSON.stringify(contract())) writeMessage(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.submitter;
    const fields = Object.fromEntries(new FormData(form));
    for (const name of ["bid_size", "ask_size", "multiplier"]) fields[name] = Number(fields[name]);
    const key = JSON.stringify(fields);
    if (key !== attemptedBook?.key) attemptedBook = { key, id: newOrderId() };
    button.disabled = true;
    writeMessage("");
    try {
      const book = await request("/exchange/books", "POST", { ...fields, id: attemptedBook.id });
      attemptedBook = undefined;
      writeMessage(`Book published · ${book.bid_remaining} bid and ${book.ask_remaining} ask contracts remaining after matching.`);
      await Promise.all([reloadBooks(), reloadTca(), onBookPublished()]);
    } catch (error) {
      writeMessage(error.message, true);
    } finally {
      button.disabled = false;
    }
  });

  $("refreshTca").addEventListener("click", reloadTca);
  $("tcaMarket").addEventListener("change", reloadTca);
  $("tcaVenue").addEventListener("change", reloadTca);
  return { reload: () => Promise.all([reloadBooks(), reloadTca()]), reloadTca, setContract };
}
