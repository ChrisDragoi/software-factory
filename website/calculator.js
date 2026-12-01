"use strict";

const display = document.querySelector(".calculator-display");
const keypad = document.querySelector(".calculator-keys");
const operatorButtons = keypad.querySelectorAll("[data-operator]");
const maxSafeInteger = BigInt(Number.MAX_SAFE_INTEGER);
const operations = {
  add: (left, right) => add(left, right, 1n),
  subtract: (left, right) => add(left, right, -1n),
  multiply: (left, right) => fraction(left.numerator * right.numerator, left.denominator * right.denominator),
  divide: (left, right) => fraction(left.numerator * right.denominator, left.denominator * right.numerator),
};

let entry;
let entryValue;
let stored;
let storedDisplay;
let pending;
let replaceEntry;
let error;
clear();

function render() {
  display.textContent = error || (entry ?? storedDisplay);
  for (const button of operatorButtons) {
    button.setAttribute("aria-pressed", String(button.dataset.operator === pending));
  }
}

function clear() {
  entry = "0";
  entryValue = null;
  stored = null;
  storedDisplay = "0";
  pending = null;
  replaceEntry = false;
  error = "";
}

function currentValue() {
  return entryValue ?? parseDecimal(entry);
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

  if (exceedsSupportedRange(currentValue())) {
    error = "Input exceeds the supported number range";
    pending = null;
  }
}

function fraction(numerator, denominator) {
  if (denominator < 0n) {
    numerator = -numerator;
    denominator = -denominator;
  }
  let divisor = numerator < 0n ? -numerator : numerator;
  let remainder = denominator;
  while (remainder !== 0n) {
    [divisor, remainder] = [remainder, divisor % remainder];
  }
  return { numerator: numerator / divisor, denominator: denominator / divisor };
}

function parseDecimal(text) {
  const [whole, fractionDigits = ""] = text.split(".");
  return fraction(BigInt(whole + fractionDigits), 10n ** BigInt(fractionDigits.length));
}

function add(left, right, rightSign) {
  return fraction(
    left.numerator * right.denominator + rightSign * right.numerator * left.denominator,
    left.denominator * right.denominator,
  );
}

function exceedsSupportedRange({ numerator, denominator }) {
  const limit = maxSafeInteger * denominator;
  return numerator > limit || numerator < -limit;
}

function terminatingScale(denominator) {
  let twos = 0;
  let fives = 0;
  while (denominator % 2n === 0n) {
    denominator /= 2n;
    twos += 1;
  }
  while (denominator % 5n === 0n) {
    denominator /= 5n;
    fives += 1;
  }
  return denominator === 1n ? Math.max(twos, fives) : null;
}

function repeatingScale(numerator, denominator) {
  const whole = numerator / denominator;
  if (whole > 0n) return Math.max(12, 15 - String(whole).length);

  let scale = 14;
  while (numerator < denominator) {
    numerator *= 10n;
    scale += 1;
  }
  return scale;
}

function decimalDisplay({ numerator, denominator }) {
  const sign = numerator < 0n ? "-" : "";
  const magnitude = numerator < 0n ? -numerator : numerator;
  const exactScale = terminatingScale(denominator);
  const scale = exactScale ?? repeatingScale(magnitude, denominator);
  const scaled = magnitude * 10n ** BigInt(scale);
  let digits = scaled / denominator;
  // Round repeating quotients to 15 significant digits with at least 12
  // fractional places. Round ties away from zero and keep the exact value for chaining.
  if (exactScale === null && (scaled % denominator) * 2n >= denominator) digits += 1n;
  if (scale === 0) return sign + String(digits);
  const text = String(digits).padStart(scale + 1, "0");
  return sign + text.slice(0, -scale) + "." + text.slice(-scale).replace(/0+$/, "");
}

function compactSmallDecimal(text) {
  const match = /^(-?)0\.(0{6,})([1-9])(\d*)$/.exec(text);
  if (!match) return text;
  const [, sign, zeros, first, rest] = match;
  const coefficient = rest ? `${first}.${rest}` : first;
  return `${sign}${coefficient}e-${zeros.length + 1}`;
}

function editableDecimal(text) {
  const [coefficient, exponent] = text.split("e-");
  if (exponent === undefined) return text;
  const sign = coefficient.startsWith("-") ? "-" : "";
  const digits = coefficient.slice(sign.length).replace(".", "");
  return sign + "0." + "0".repeat(Number(exponent) - 1) + digits;
}

function setResult(value, editable = false, compact = false) {
  if (exceedsSupportedRange(value)) {
    error = "Number out of range";
    return;
  }

  const text = decimalDisplay(value).replace(/\.$/, "");
  entry = compact && !editable ? compactSmallDecimal(text) : text;
  entryValue = value;
  replaceEntry = !editable;
}

function evaluate() {
  if (pending === null || entry === null) return;

  const right = currentValue();
  if (pending === "divide" && right.numerator === 0n) {
    error = "Cannot divide by zero";
  } else {
    setResult(operations[pending](stored, right), false, pending === "divide");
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
    if (action === "percent") {
      const { numerator, denominator } = currentValue();
      setResult(fraction(numerator, denominator * 100n), pending !== null, true);
    }
    if (action === "sign" && currentValue().numerator !== 0n) {
      entry = toggleSign(entry);
      if (entryValue !== null) {
        entryValue = { numerator: -entryValue.numerator, denominator: entryValue.denominator };
      }
    }
  }
  render();
});
