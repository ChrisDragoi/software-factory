"use strict";

const display = document.querySelector(".calculator-display");
const keypad = document.querySelector(".calculator-keys");
const operatorButtons = keypad.querySelectorAll("[data-operator]");
const operations = {
  add: (left, right) => left + right,
  subtract: (left, right) => left - right,
  multiply: (left, right) => left * right,
  divide: (left, right) => left / right,
};

let entry = "0";
let stored = 0;
let pending = null;
let replaceEntry = false;
let error = "";

function render() {
  display.textContent = error || entry || String(stored);
  for (const button of operatorButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.operator === pending));
  }
}

function clear() {
  entry = "0";
  stored = 0;
  pending = null;
  replaceEntry = false;
  error = "";
}

function input(digit) {
  if (entry === null || replaceEntry) {
    entry = "0";
    replaceEntry = false;
  }
  if (digit === ".") {
    if (!entry.includes(".")) entry += ".";
  } else {
    entry = entry === "0" ? digit : entry + digit;
  }
}

function setResult(value) {
  if (!Number.isFinite(value)) {
    error = "Number out of range";
    return;
  }
  // Round away common floating-point artifacts before showing the result.
  entry = String(Number(value.toPrecision(15)));
  replaceEntry = true;
}

function evaluate() {
  if (pending === null || entry === null) return;

  const right = Number(entry);
  if (pending === "divide" && right === 0) {
    error = "Cannot divide by zero";
  } else {
    setResult(operations[pending](stored, right));
  }
  pending = null;
}

function selectOperator(operator) {
  evaluate();
  if (error) return;
  if (entry !== null) stored = Number(entry);
  entry = null;
  pending = operator;
}

function deleteDigit() {
  // Exponential results are displayed as a unit and a new digit starts an entry.
  if (entry.includes("e")) return;
  entry = entry.slice(0, -1);
  if (entry === "" || entry === "-") entry = "0";
  replaceEntry = false;
}

keypad.addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) return;

  const { action, digit, operator } = button.dataset;
  if (action === "clear") {
    clear();
  } else if (error) {
    return;
  } else if (digit !== undefined) {
    input(digit);
  } else if (operator) {
    selectOperator(operator);
  } else if (action === "equals") {
    evaluate();
  } else if (entry !== null) {
    if (action === "delete") deleteDigit();
    if (action === "percent") setResult(Number(entry) / 100);
    if (action === "sign" && Number(entry) !== 0) {
      entry = entry.startsWith("-") ? entry.slice(1) : "-" + entry;
    }
  }
  render();
});
