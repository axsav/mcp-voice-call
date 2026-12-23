import test from "node:test";
import assert from "node:assert/strict";
import { initialTheme, nextTheme } from "../server/src/mvc_server/page/theme.js";

test("a remembered theme wins over the system setting", () => {
  assert.equal(initialTheme("light", true), "light");
  assert.equal(initialTheme("dark", false), "dark");
});

test("without a remembered theme the system setting decides", () => {
  assert.equal(initialTheme(null, true), "dark");
  assert.equal(initialTheme(null, false), "light");
  assert.equal(initialTheme("blue", true), "dark");
  assert.equal(initialTheme(undefined, false), "light");
});

test("the toggle switches between the two", () => {
  assert.equal(nextTheme("light"), "dark");
  assert.equal(nextTheme("dark"), "light");
});
