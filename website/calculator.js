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
let entryValue = null;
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
  entryValue = null;
  stored = 0;
  pending = null;
  replaceEntry = false;
  error = "";
}

function currentValue() {
  return entryValue ?? Number(entry);
}

function input(digit) {
  if (entry === null || replaceEntry) {
    entry = "0";
    replaceEntry = false;
  }
  if (digit === "." && entry.includes(".")) return;

  entryValue = null;
  if (digit === ".") {
    entry += ".";
  } else {
    entry = entry === "0" ? digit : entry + digit;
  }
}

function editableDecimal(text) {
  const [coefficient, exponent] = text.split("e");
  if (exponent === undefined) return text;

  const sign = coefficient.startsWith("-") ? "-" : "";
  const [whole, fraction = ""] = coefficient.slice(sign.length).split(".");
  const digits = whole + fraction;
  const point = whole.length + Number(exponent);
  if (point <= 0) return sign + "0." + "0".repeat(-point) + digits;
  if (point >= digits.length) return sign + digits.padEnd(point, "0");
  return sign + digits.slice(0, point) + "." + digits.slice(point);
}

function setResult(value, editable = false) {
  if (!Number.isFinite(value)) {
    error = "Number out of range";
    return;
  }
  // Round the display to suppress common floating-point artifacts while keeping the operand precise.
  const rounded = Number.isSafeInteger(value) ? value : Number(value.toPrecision(15));
  const text = String(Number.isFinite(rounded) ? rounded : value);
  entry = editable ? editableDecimal(text) : text;
  entryValue = value;
  replaceEntry = !editable;
}

function evaluate() {
  if (pending === null || entry === null) return;

  const right = currentValue();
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
  if (entry !== null) {
    stored = currentValue();
    // Keep the displayed left operand stable while waiting for the right operand.
    entryValue = null;
  }
  entry = null;
  pending = operator;
}

function deleteDigit() {
  // Exponential results are displayed as a unit and a new digit starts an entry.
  if (entry.includes("e")) return;
  entry = entry.slice(0, -1);
  if (entry === "" || entry === "-") entry = "0";
  entryValue = null;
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
    if (action === "percent") setResult(currentValue() / 100, pending !== null);
    if (action === "sign" && currentValue() !== 0) {
      entry = entry.startsWith("-") ? entry.slice(1) : "-" + entry;
      if (entryValue !== null) entryValue = -entryValue;
    }
  }
  render();
});
