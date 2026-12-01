"use strict";

const display = document.querySelector(".calculator-display");
const keypad = document.querySelector(".calculator-keys");
const operatorButtons = keypad.querySelectorAll("[data-operator]");
const maxSafeInteger = BigInt(Number.MAX_SAFE_INTEGER);
const operations = {
  add: (left, right) => addDecimals(left, right, 1n),
  subtract: (left, right) => addDecimals(left, right, -1n),
  multiply: multiplyDecimals,
  divide: (left, right) => Number(left) / Number(right),
};

let entry = "0";
let entryValue = null;
let stored = "0";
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
  stored = "0";
  storedDisplay = "0";
  pending = null;
  replaceEntry = false;
  error = "";
}

function currentValue() {
  return entryValue ?? entry;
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

  if (exceedsSupportedRange(entry)) {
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

function exceedsSupportedRange(value) {
  if (typeof value === "number") {
    return Math.abs(value) > Number.MAX_SAFE_INTEGER;
  }

  const { integer, scale } = decimalParts(value);
  const limit = maxSafeInteger * 10n ** BigInt(scale);
  return integer > limit || integer < -limit;
}

function decimalResult(integer, scale, left, right) {
  const scaled = `${integer}e-${scale}`;
  if (typeof left === "number" || typeof right === "number") {
    return Number(scaled);
  }
  if (integer === 0n) return "0";

  const text = editableDecimal(scaled);
  return text.includes(".") ? text.replace(/0+$/, "").replace(/\.$/, "") : text;
}

function addDecimals(left, right, rightSign) {
  const first = decimalParts(left);
  const second = decimalParts(right);
  const scale = Math.max(first.scale, second.scale);
  const leftInteger = first.integer * 10n ** BigInt(scale - first.scale);
  const rightInteger = second.integer * 10n ** BigInt(scale - second.scale);
  return decimalResult(leftInteger + rightSign * rightInteger, scale, left, right);
}

function multiplyDecimals(left, right) {
  const first = decimalParts(left);
  const second = decimalParts(right);
  return decimalResult(first.integer * second.integer, first.scale + second.scale, left, right);
}

function roundedDisplay(value) {
  if (Number.isInteger(value)) return String(value);

  // Allow at least 12 decimal places when rounding the display of large values.
  const magnitude = Math.abs(value);
  const precision = magnitude >= 1000 ? Math.floor(Math.log10(magnitude)) + 13 : 15;
  return String(Number(value.toPrecision(precision)));
}

function setResult(value, editable = false) {
  if ((typeof value === "number" && !Number.isFinite(value)) || exceedsSupportedRange(value)) {
    error = "Number out of range";
    return;
  }

  const text = typeof value === "number" ? roundedDisplay(value) : value;
  entry = editable ? editableDecimal(text) : text;
  entryValue = value;
  replaceEntry = !editable;
}

function evaluate() {
  if (pending === null || entry === null) return;

  const right = currentValue();
  const rightIsZero = typeof right === "number" ? right === 0 : decimalParts(right).integer === 0n;
  if (pending === "divide" && rightIsZero) {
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

function toggleSign(text) {
  return text.startsWith("-") ? text.slice(1) : "-" + text;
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
    if (action === "percent") setResult(Number(currentValue()) / 100, pending !== null);
    if (action === "sign" && decimalParts(currentValue()).integer !== 0n) {
      entry = toggleSign(entry);
      if (typeof entryValue === "number") entryValue = -entryValue;
      if (typeof entryValue === "string") entryValue = toggleSign(entryValue);
    }
  }
  render();
});
