import type { ThreadPage } from './api'

/** How far the reading of attached documents is, in a sentence. */
export function Unsearched({ left, total, stopped }: NonNullable<ThreadPage['unsearched']>) {
  const some = left > 0 && `${left.toLocaleString()} of ${total.toLocaleString()} messages with documents`
  if (stopped) return <>reading them has stopped{some && `, with ${some} to go`}: {stopped}.</>
  return some ? <>{some} are still to be read, the newest first.</> : <>they have not all been read yet.</>
}
