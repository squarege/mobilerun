/** Enough for the step on stage and the few after it. A decoded screen takes about 10 MB. */
const HELD_SCREENS = 12;
const held = new Map<string, HTMLImageElement>();

/** Resolves once a screen can be shown without a wait. One that cannot be read resolves too, so nothing hangs on it. */
export function loadScreen(url: string): Promise<void> {
  let image = held.get(url);
  if (!image) {
    image = new Image();
    image.src = url;
    held.set(url, image);
    if (held.size > HELD_SCREENS) held.delete(held.keys().next().value!);
  }
  return image.decode().catch(() => void held.delete(url));
}

/** Seconds each step stays on the phone while playing. */
export const PACE = { min: 0.1, max: 60, step: 0.1 };
const PACE_KEY = "mobilerun_studio_playback_seconds";

export function savedPace(): number {
  try {
    const saved = Number(window.localStorage.getItem(PACE_KEY));
    return saved >= PACE.min && saved <= PACE.max ? saved : 0.7;
  } catch {
    return 0.7;
  }
}

export function savePace(seconds: number) {
  try {
    window.localStorage.setItem(PACE_KEY, String(seconds));
  } catch {
    // Private windows may refuse storage; the choice then lasts until the page is closed.
  }
}

/** The next step the run went through, or -1. Steps on the branch not taken are passed over. */
export const nextPlayed = (tones: string[], at: number) => tones.findIndex((tone, i) => i > at && tone !== "none" && tone !== "skipped");
