// Light or dark. Until the person picks one, the stylesheet follows the system setting (prefers-color-scheme); the toggle's
// pick is kept in localStorage and set as data-theme on the root element.

export const THEME_KEY = "mvc.theme";

/** The theme in use: the remembered pick, else the system's. */
export function initialTheme(stored, prefersDark) {
  if (stored === "light" || stored === "dark") return stored;
  return prefersDark ? "dark" : "light";
}

export function nextTheme(t) {
  return t === "dark" ? "light" : "dark";
}
