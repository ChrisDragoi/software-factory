"use strict";

const display = document.querySelector(".calculator-display");
const keypad = document.querySelector(".calculator-keys");
const operatorButtons = keypad.querySelectorAll("[data-operator]");
const operations = {
  add: (left, right) => addDecimals(left, right),
  subtract: (left, right) => addDecimals(left, -right),
  multiply: multiplyDecimals,
  divide: (left, right) => left / right,
};

let entry = "0";
let entryValue = null;
let stored = 0;
let storedDisplay = "0";
let pending = null;
let replaceEntry = false;
let error = "";

function render() {
  display.textContent = error || (entry ?? storedDisplay);
  for (const button of operatorButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.operator === pending));
  }
}

function clear() {
  entry = "0";
  entryValue = null;
  stored = 0;
  storedDisplay = "0";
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

  if (Math.abs(Number(entry)) > Number.MAX_SAFE_INTEGER) {
    error = "Input exceeds the supported number range";
    pending = null;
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

function decimalParts(value) {
  const [whole, fraction = ""] = editableDecimal(String(value)).split(".");
  return { integer: BigInt(whole + fraction), scale: fraction.length };
}

function addDecimals(left, right) {
  if (!Number.isFinite(left) || !Number.isFinite(right)) return left + right;

  // Align the decimal places and add exactly before converting back to Number.
  const first = decimalParts(left);
  const second = decimalParts(right);
  const scale = Math.max(first.scale, second.scale);
  const leftInteger = first.integer * 10n ** BigInt(scale - first.scale);
  const rightInteger = second.integer * 10n ** BigInt(scale - second.scale);
  return Number(`${leftInteger + rightInteger}e-${scale}`);
}

function multiplyDecimals(left, right) {
  if (!Number.isFinite(left) || !Number.isFinite(right)) return left * right;

  const first = decimalParts(left);
  const second = decimalParts(right);
  const product = first.integer * second.integer;
  return Number(`${product}e-${first.scale + second.scale}`);
}

function setResult(value, editable = false) {
  if (!Number.isFinite(value)) {
    error = "Number out of range";
    return;
  }
  // Allow at least 12 decimal places when rounding the display of large values.
  const magnitude = Math.abs(value);
  let precision = 15;
  if (magnitude >= 1000) {
    precision = Math.floor(Math.log10(magnitude)) + 13;
  }
  const rounded = Number.isInteger(value) ? value : Number(value.toPrecision(precision));
  const text = String(rounded);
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
    storedDisplay = entry;
    entryValue = null;
  }
  entry = null;
  pending = operator;
}

function deleteDigit() {
  const decimal = editableDecimal(entry);
  entry = decimal.slice(0, decimal.endsWith(".") ? -2 : -1);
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
