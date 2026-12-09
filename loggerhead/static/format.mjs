const numbers = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1});
const decimal = new Intl.NumberFormat(undefined, {minimumFractionDigits: 1, maximumFractionDigits: 1});
const storageUnits = ["B", "kB", "MB", "GB", "TB", "PB"];
const unitLabels = {F: "°F", C: "°C", "%": "%", us: "µs"};

export function formatCapacity(bytes, {minimumUnit = "B"} = {}) {
  if (!Number.isFinite(bytes)) return "—";
  let index = storageUnits.indexOf(minimumUnit);
  let scaled = bytes / 1000 ** index;
  while (Math.abs(scaled) >= 1000 && index < storageUnits.length - 1) {
    scaled /= 1000;
    index += 1;
  }
  return `${decimal.format(scaled)} ${storageUnits[index]}`;
}

export function measurementUnit(key, unit = "") {
  if (unit) return unit;
  if (key.endsWith("_bytes") || /(?:^|[._])memory_(?:total|active|available)$/.test(key)) return "B";
  if (key.endsWith("_percent")) return "%";
  if (key.endsWith("_seconds")) return "s";
  if (key.endsWith("_hz")) return "Hz";
  if (key.endsWith("_us")) return "us";
  if (key.endsWith("_voltage")) return "V";
  if (key === "celsius") return "C";
  if (key === "fahrenheit") return "F";
  return "";
}

export function formatValue(value, {key = "", unit = ""} = {}) {
  if (value == null || value === "") return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value !== "number") return String(value);
  if (!Number.isFinite(value)) return "—";
  if (key.endsWith("_ts") || key === "sampled_at") {
    return value > 0 ? new Date(value * 1000).toLocaleString() : "—";
  }
  if (key.endsWith("_monotonic")) return `${numbers.format(value)} s`;
  const measuredUnit = measurementUnit(key, unit);
  if (measuredUnit === "B") return formatCapacity(value);
  if (key.endsWith("uptime_seconds") && value >= 60) {
    const minutes = Math.floor(value / 60);
    const hours = Math.floor(minutes / 60);
    const days = Math.floor(hours / 24);
    return [days ? `${days}d` : "", hours ? `${hours % 24}h` : "", `${minutes % 60}m`].filter(Boolean).join(" ");
  }
  const label = unitLabels[measuredUnit] || measuredUnit;
  const number = measuredUnit === "pH" || measuredUnit === "ml"
    ? value.toLocaleString(undefined, {maximumFractionDigits: 3})
    : numbers.format(value);
  return label ? `${number}${label === "%" ? "" : " "}${label}` : number;
}
