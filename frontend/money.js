/**
 * money.js — show a price in the currency the stock trades in.
 * Company sizes are always in US dollars. Prices are not.
 */

// Yahoo quotes some prices in a smaller unit: 575.7 GBp is £5.76.
const MINOR_UNITS = {
  GBp: ['GBP', 100], GBX: ['GBP', 100], ZAc: ['ZAR', 100], ILA: ['ILS', 100], KWF: ['KWD', 1000],
};

function fmtPrice(price, currency) {
  if (price == null || !Number.isFinite(Number(price))) return '—';
  const [code, units] = MINOR_UNITS[currency] || [currency, 1];
  const value = Number(price) / units;
  if (!code) return value.toFixed(2);
  try {
    return new Intl.NumberFormat('en-US', { style: 'currency', currency: code }).format(value);
  } catch {
    return `${value.toFixed(2)} ${code}`;
  }
}
