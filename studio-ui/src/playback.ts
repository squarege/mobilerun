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

/** The next step the run went through, or -1. Steps on the branch not taken are passed over. */
export const nextPlayed = (tones: string[], at: number) => tones.findIndex((tone, i) => i > at && tone !== "none" && tone !== "skipped");
