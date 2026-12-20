import { useCallback, useEffect, useRef, useState } from 'react'
import * as api from '../api'
import type { Message } from '../api'
import type { ComposeData } from '../ComposeDialog'
import { forwardBody, forwardSubject, quoteBody, replyRecipients, replySubject, usableMessageId } from '../util'
import type { Toast } from './Toast'

/** The message being written, if any, and the ways to start one: new, reply,
 *  reply all and forward. */
export function useCompose(aid: string, email: string, notify: (t: Toast) => void) {
  const [compose, setCompose] = useState<ComposeData | null>(null)

  // One message is written at a time. Opening a reply or forward over an open
  // one used to hand it the new data (mixing the two), and replacing it
  // instead raced with a send in flight and with its draft (round-5
  // reviews). The open one stays; the user sends or closes it first, and
  // closing keeps its draft.
  const composeOpen = useRef(false)
  useEffect(() => { composeOpen.current = compose !== null }, [compose])
  // Each opening gets a number: a reply still loading its References is
  // dropped when anything else was opened meanwhile.
  const composeSeq = useRef(0)
  const composeBusy = useCallback(() => {
    if (!composeOpen.current) return false
    notify({ text: 'Send or close the message you are writing first (closing keeps its draft)' })
    return true
  }, [notify])
  const showCompose = useCallback((data: ComposeData, seq: number) => {
    composeOpen.current = true
    setCompose({ ...data, seq })
  }, [])
  const openCompose = useCallback((data: ComposeData) => {
    if (composeBusy()) return
    showCompose(data, ++composeSeq.current)
  }, [composeBusy, showCompose])
  const closeCompose = useCallback(() => {
    composeOpen.current = false
    setCompose(null)
  }, [])

  const reply = useCallback(async (msg: Message, all: boolean) => {
    if (composeBusy()) return
    const ticket = ++composeSeq.current
    const { to, cc } = replyRecipients(msg, email, all)
    // Messages without a usable Message-ID get notmuch's synthetic id, which
    // is not an RFC 5322 msg-id and cannot go into In-Reply-To; nor can one
    // with nothing on a side of its "@" (sending refused the reply).
    const threading = usableMessageId(msg.id)
    // The parent's own References and its id, so every client threads the
    // reply; the id alone if the server cannot say.
    const references = threading
      ? await api.replyReferences(aid, msg.id).catch(() => '') || `<${msg.id}>`
      : undefined
    if (composeSeq.current !== ticket || composeBusy()) return
    showCompose({
      mode: all ? 'reply-all' : 'reply',
      to: to.join(', '),
      cc: cc.join(', '),
      subject: replySubject(msg.subject),
      body: quoteBody(msg.from, msg.date, msg.body_text),
      in_reply_to: threading ? `<${msg.id}>` : undefined,
      references,
      original: msg.id,
    }, ticket)
  }, [aid, email, composeBusy, showCompose])

  const forward = useCallback((msg: Message) => {
    openCompose({
      mode: 'forward',
      subject: forwardSubject(msg.subject),
      body: forwardBody(msg.from, msg.date, msg.subject, msg.to, msg.body_text),
      forwardFrom: msg.has_attachment ? msg.id : undefined,
      original: msg.id,
    })
  }, [openCompose])

  return { compose, openCompose, closeCompose, reply, forward }
}
