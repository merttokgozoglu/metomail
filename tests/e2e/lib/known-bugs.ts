/** Product bugs this suite found that are not fixed yet.
 *
 *  A test listed here is marked `test.fail()`: it passes while the bug is
 *  there and fails ("expected to fail") once it is gone, which is the signal
 *  to delete its line. Keys are "<project>:<test key>" or "*:<test key>"
 *  for every project. */
import type { TestInfo } from '@playwright/test'

export const KNOWN_BUGS: Record<string, string> = {
  // None open. BUG-1..4 (frame growth, 100vh cut-off, dark-mode frame and
  // plain-text links) were fixed in the reading pane before 1.3.0.
}

/** Intermittent bugs: the test tolerates them (and says so in the report)
 *  instead of failing at random. Delete the line once fixed and the check
 *  is strict again. */
export const INTERMITTENT: Record<string, string> = {
  // None open. BUG-5 (an empty attachment list on the first open of an
  // unread message, while marking it read renamed the file) was fixed before 1.3.0.
}

/** Mark the running test as an expected failure if a known bug covers it. */
export function knownBug(testInfo: TestInfo, key: string): void {
  const reason = KNOWN_BUGS[`${testInfo.project.name}:${key}`] ?? KNOWN_BUGS[`*:${key}`]
  if (reason) testInfo.fail(true, reason)
}
