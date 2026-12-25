export function priceStepFor(priceNum: number): number {
  if (priceNum >= 10000) return 50;
  if (priceNum >= 1000) return 5;
  if (priceNum >= 100) return 0.5;
  if (priceNum >= 10) return 0.1;
  return 0.01;
}

export function priceDecimalsFor(raw: string): number {
  const parts = raw.split('.');
  return parts[1] ? parts[1].length : 2;
}

export function qtyDecimalsFor(raw: string): number {
  const parts = raw.split('.');
  return parts[1] ? parts[1].length : 3;
}
