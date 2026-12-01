// The backend runs a simulated clock (reset to demo day 14:00, advanced by /demo/clock). Timestamps such as a
// cooldown card's `until` are on that clock, so countdowns must compare against simulated "now", not Date.now().

let skewMs = 0;

/** Record the simulated time the server reported at `receivedAt` (real ms). */
export function syncClock(serverNowIso: string, receivedAt = Date.now()): void {
  const t = Date.parse(serverNowIso);
  if (Number.isFinite(t)) skewMs = t - receivedAt;
}

/** Simulated "now" in ms. Zero skew until a server time is known. */
export function simNow(): number {
  return Date.now() + skewMs;
}
