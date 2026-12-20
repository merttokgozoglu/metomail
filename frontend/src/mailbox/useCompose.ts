import { useCallback, useEffect, useRef, useState } from 'react'
import * as api from '../api'
import type { Message } from '../api'
import { joinRecipients } from '../AddressInput'
import type { ComposeData } from '../ComposeDialog'
import { forwardBody, forwardSubject, quoteBody, replyRecipients, replySubject, usableMessageId } from '../util'
import type { Toast } from './Toast'

/** The message being written, if any, and the ways to start one: new, reply,
 *  reply all, forward, and continuing a draft saved in Drafts. */
export function useCompose(aid: string, email: string, notify: (t: Toast) => void) {
  const [compose, setCompose] = useState<ComposeData | null>(null)
  // Drafts being opened, and drafts sent from here: Edit draft is off for
  // them. A sent draft keeps its draft tag in Trash, and if moving it failed
  // it is still in Drafts; offered again, it went out twice.
  const [opening, setOpening] = useState<ReadonlySet<string>>(new Set())
  const [sentDrafts, setSentDrafts] = useState<ReadonlySet<string>>(new Set())
  const draftBusy = useCallback((id: string) =>
    opening.has(id) || sentDrafts.has(id) ||
    (compose?.mode === 'draft' && (compose.original === id || compose.draftId === id)),
  [opening, sentDrafts, compose])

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

  // A draft in the Drafts folder (an agent's, or another mail program's),
  // continued here and sent from here.
  const openingRef = useRef(new Set<string>())
  const editDraft = useCallback(async (msg: Message) => {
    if (openingRef.current.has(msg.id) || composeBusy()) return
    const ticket = ++composeSeq.current
    const mark = (on: boolean) => {
      if (on) openingRef.current.add(msg.id)
      else openingRef.current.delete(msg.id)
      setOpening(new Set(openingRef.current))
    }
    mark(true)
    let draft: api.ServerDraft
    try {
      draft = await api.getDraft(aid, msg.id)
    } catch (e) {
      if (composeSeq.current === ticket) notify({ text: e instanceof Error ? e.message : 'Could not open the draft' })
      return
    } finally { mark(false) }
    if (composeSeq.current !== ticket || composeBusy()) return
    showCompose({
      mode: 'draft',
      to: joinRecipients(draft.to),
      cc: joinRecipients(draft.cc),
      bcc: joinRecipients(draft.bcc),
      subject: draft.subject,
      body: draft.body,
      in_reply_to: draft.in_reply_to ?? undefined,
      references: draft.references ?? undefined,
      // Its files, fetched again; Send waits for them as it does for a forward's.
      forwardFrom: draft.has_attachment ? draft.id : undefined,
      original: msg.id,
      draftId: draft.id,
      draftSource: draft.source,
    }, ticket)
  }, [aid, composeBusy, showCompose, notify])

  /** After a send: the toast, and a continued draft goes from Drafts to
   *  Trash, where it no longer looks unsent. The message went out either
   *  way, so a draft left behind is reported after "sent", never as an
   *  error. True when a draft was moved. */
  const sent = useCallback(async (data: ComposeData, refused: string[]): Promise<boolean> => {
    closeCompose()
    const text = refused.length ? `Sent, but the server refused ${refused.join(', ')}` : 'Message sent'
    notify({ text })
    if (!data.draftId) return false
    const done = [data.draftId, data.original].filter((x): x is string => !!x)
    setSentDrafts(s => new Set([...s, ...done]))
    try {
      const outcome = await api.act(aid, 'trash', { thread_ids: [], message_ids: [data.draftId] }, undefined,
                                    data.draftSource ?? 'drafts')
      if (outcome.messages) return true
      notify({ text: `${text}. Its draft could not be moved to Trash.` })
    } catch (e) {
      notify({ text: `${text}. Its draft could not be moved to Trash: ${e instanceof Error ? e.message : String(e)}` })
    }
    return false
  }, [aid, closeCompose, notify])

  return { compose, openCompose, closeCompose, reply, forward, editDraft, draftBusy, sent }
}
