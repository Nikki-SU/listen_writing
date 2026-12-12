import { useMemo, useState } from 'react'
import type { CSSProperties, ReactNode } from 'react'
import type { PolishSuggestion, Sentence } from './types'
import { CheckIcon, CrossIcon, EditIcon, PlayIcon, StopIcon } from './icons'
import SpeakerTag from './SpeakerTag'
import { diffText, isFillerSentence } from './textDiff'

/**
 * AI 纠错左右对照面板：个人录音与协作材料共用同一份实现。
 *
 * 布局要点（用户明确要求，别改回去）：
 *   1. 左右两栏严格对齐——左栏原文一句，右栏 AI 结果一句，同一行。
 *      上下堆叠看不出对应关系，人得来回找。
 *   2. 所有 ✓ ✕ ✎ 固定在右栏最右端，竖向排成一条线，方便一眼扫过去批量点。
 *   3. 批量：全选 / 取消全选 / 反选 / 批量接受 / 批量拒绝，不让人一条条点。
 *   4. 差异：字符级对比，改动的字标黄；整段几乎全不同的，左右两边都标红。
 *   5. 冗余碎片（「嗯」「啊」）建议整句删除：左边红底，右边写「删除此句」。
 *   6. 不区分「同音字 / 语气词 / 用词」这些类别——用户说不需要，标出来就行。
 *
 * 差异只通过回调注入：采纳写到哪（个人存储 / 协作本地草稿）、怎么播放、发言人怎么改。
 */
export default function PolishCompare({
  sentences,
  suggestions,
  order,
  polishing,
  stage,
  onSeek,
  onSpeakerClick,
  onAccept,
  onDismiss,
  onEditSentence,
  renderText,
  onClose,
  onStop,
  onDelete,
}: {
  sentences: Sentence[]
  suggestions: PolishSuggestion[]
  order: string[]
  polishing: boolean
  stage: string
  onSeek: (s: Sentence, onlyThis: boolean) => void
  onSpeakerClick?: (s: Sentence, batch: boolean) => void
  onAccept: (sug: PolishSuggestion, override?: string) => void
  onDismiss: (sug: PolishSuggestion) => void
  /**
   * 直接改左栏原文并立刻保存。
   *
   * 为什么要有这个：AI 纠错只挑它认为错的句子，但人一眼扫过去常常发现
   * 别的错——这时候不该被迫「先拒绝 AI 建议再找地方改」。左栏就是原文，
   * 点进去改完即时落盘，AI 那边还能顺便减轻负担。
   */
  onEditSentence?: (s: Sentence, text: string) => void | Promise<void>
  renderText: (s: Sentence) => ReactNode
  onClose: () => void
  onStop?: () => void
  /** 同意删除整句（冗余碎片）。不给就不显示删除按钮。 */
  onDelete?: (s: Sentence) => void
}) {
  const [editId, setEditId] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  // 左栏原文的就地编辑：和右栏 AI 结果编辑分开，两边可以同时改。
  const [srcEditId, setSrcEditId] = useState<string | null>(null)
  const [srcDraft, setSrcDraft] = useState('')
  // 正在保存的句子 id，用于显示保存中状态，避免连点重复提交。
  const [savingId, setSavingId] = useState<string | null>(null)
  const [edited, setEdited] = useState<Record<string, string>>({})
  const [picked, setPicked] = useState<Set<string>>(new Set())

  const bySentence = useMemo(
    () => new Map(suggestions.map((s) => [s.sentence_id, s])),
    [suggestions],
  )

  /** 只标黄、不给改法的存疑句。AI 读不懂，硬改会毁数据，只能让人自己看。 */
  const isFlag = (sug: PolishSuggestion | undefined): boolean => sug?.kind === 'flag'

  // 可操作的行：有 AI 建议的句子 + 判定为冗余碎片的句子
  const actionable = useMemo(() => {
    return sentences.filter((s) => bySentence.has(s.id) || isFillerSentence(s.text))
  }, [sentences, bySentence])

  function togglePick(id: string) {
    setPicked((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  function selectAll() {
    setPicked(new Set(actionable.map((s) => s.id)))
  }
  function clearAll() {
    setPicked(new Set())
  }
  function invertAll() {
    setPicked((prev) => {
      const next = new Set<string>()
      actionable.forEach((s) => {
        if (!prev.has(s.id)) next.add(s.id)
      })
      return next
    })
  }

  /** 批量接受：选中的行里，有建议的采纳建议，碎片的删除。 */
  function acceptPicked() {
    const chosen = actionable.filter((s) => picked.has(s.id))
    chosen.forEach((s) => {
      const sug = bySentence.get(s.id)
      if (sug) onAccept(sug, edited[s.id])
      else if (onDelete && isFillerSentence(s.text)) onDelete(s)
    })
    setPicked(new Set())
  }

  /** 批量拒绝：选中的行里，有建议的忽略建议；碎片保留不动。 */
  function rejectPicked() {
    const chosen = actionable.filter((s) => picked.has(s.id))
    chosen.forEach((s) => {
      const sug = bySentence.get(s.id)
      if (sug) onDismiss(sug)
    })
    setPicked(new Set())
  }

  function toggleEdit(sid: string, current: string) {
    if (editId === sid) {
      const text = draft.trim()
      if (text) setEdited((prev) => ({ ...prev, [sid]: text }))
      setEditId(null)
      setDraft('')
      return
    }
    setEditId(sid)
    setDraft(edited[sid] ?? current)
  }

  /**
   * 保存左栏原文的修改。失焦即保存——不让人改完还得再找一个「保存」按钮。
   * 内容没变就什么都不做，避免每次点击都产生一个版本。
   */
  async function commitSourceEdit(s: Sentence) {
    const next = srcDraft.trim()
    setSrcEditId(null)
    setSrcDraft('')
    if (!next || next === s.text) return
    if (!onEditSentence) return
    setSavingId(s.id)
    try {
      await onEditSentence(s, next)
    } finally {
      setSavingId(null)
    }
  }


  function fmtMs(ms: number) {
    const sec = Math.floor(ms / 1000)
    return `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`
  }

  const totalSuggestions = suggestions.length
  const fillerCount = sentences.filter((s) => !bySentence.has(s.id) && isFillerSentence(s.text)).length

  return (
    <div style={{ flex: 1, minWidth: 0, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
      {/* ---- 顶部：标题 + 批量操作 ---- */}
      <div
        style={{
          flexShrink: 0,
          display: 'flex',
          alignItems: 'center',
          gap: 10,
          padding: '8px 12px',
          background: 'var(--surface-sunken)',
          border: '1px solid var(--line)',
          borderBottom: 'none',
          borderRadius: '8px 8px 0 0',
          fontSize: 12,
          flexWrap: 'wrap',
        }}
      >
        <span style={{ color: 'var(--text)', fontWeight: 600 }}>
          原文 {sentences.length} 句
        </span>
        <span style={{ color: 'var(--text-muted)' }}>·</span>
        <span style={{ color: 'var(--primary)' }}>
          AI 建议 {polishing ? `${stage || '处理中…'}` : `${totalSuggestions} 条`}
        </span>
        {fillerCount > 0 && (
          <>
            <span style={{ color: 'var(--text-muted)' }}>·</span>
            <span style={{ color: 'var(--danger)' }}>冗余碎片 {fillerCount} 句</span>
          </>
        )}
        {picked.size > 0 && (
          <span style={{ color: 'var(--text)', fontWeight: 600 }}>已选 {picked.size}</span>
        )}

        <div style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 6 }}>
          <button type="button" onClick={selectAll} disabled={actionable.length === 0}
            style={linkBtn}>全选</button>
          <button type="button" onClick={clearAll} disabled={picked.size === 0}
            style={linkBtn}>取消全选</button>
          <button type="button" onClick={invertAll} disabled={actionable.length === 0}
            style={linkBtn}>反选</button>
          <span style={{ width: 1, height: 12, background: 'var(--line)' }} />
          <button type="button" onClick={acceptPicked} disabled={picked.size === 0}
            style={picked.size === 0 ? { ...smallBtn, opacity: 0.45, cursor: 'not-allowed' } : { ...smallBtn, borderColor: 'var(--success-line)', background: 'var(--success-soft)', color: 'var(--success)' }}>
            批量接受{picked.size > 0 ? ` ${picked.size}` : ''}
          </button>
          <button type="button" onClick={rejectPicked} disabled={picked.size === 0}
            style={picked.size === 0 ? { ...smallBtn, opacity: 0.45, cursor: 'not-allowed' } : { ...smallBtn, borderColor: 'var(--danger-line)', background: 'var(--danger-soft)', color: 'var(--danger)' }}>
            批量拒绝
          </button>
          {polishing && onStop && (
            <button type="button" onClick={onStop} title="停止纠错" aria-label="停止纠错"
              style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 24, border: '1px solid var(--danger-line)', color: 'var(--danger)', background: 'var(--surface)', borderRadius: 4, cursor: 'pointer' }}>
              <StopIcon size={11} />
            </button>
          )}
          <button type="button" onClick={onClose} title="关闭纠错对照" aria-label="关闭纠错对照"
            style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 24, border: '1px solid var(--info-line)', color: 'var(--text-secondary)', background: 'var(--surface)', borderRadius: 4, cursor: 'pointer' }}>
            <CrossIcon />
          </button>
        </div>
      </div>

      {/* ---- 两列表头 ---- */}
      <div
        style={{
          flexShrink: 0,
          display: 'grid',
          gridTemplateColumns: '1fr 1fr',
          background: 'var(--surface-sunken)',
          borderLeft: '1px solid var(--line)',
          borderRight: '1px solid var(--line)',
          borderBottom: '1px solid var(--line)',
          padding: '5px 10px',
          fontSize: 11,
          color: 'var(--text-secondary)',
        }}
      >
        <div>原文（点 ▶ 听这一句）</div>
        <div>AI 修改（黄色＝改动，红色＝差异大）</div>
      </div>

      {/* ---- 对照列表 ---- */}
      <div
        className="scroll-hidden"
        style={{
          flex: 1,
          minWidth: 0,
          minHeight: 0,
          overflowY: 'auto',
          border: '1px solid var(--line)',
          borderTop: 'none',
          borderRadius: '0 0 8px 8px',
        }}
      >
        {sentences.map((s) => {
          const sug = bySentence.get(s.id)
          const filler = !sug && isFillerSentence(s.text)
          const isActionable = Boolean(sug) || filler
          const isPicked = picked.has(s.id)
          const diff = sug ? diffText(sug.before, edited[s.id] ?? sug.after) : null
          const heavy = diff?.heavy ?? false

          // 行背景：有建议 = 淡黄；碎片 = 淡红；选中 = 加一层主色描边
          const rowBg = sug ? 'var(--warning-soft)' : filler ? 'var(--danger-soft)' : 'var(--surface)'

          return (
            <div
              key={s.id}
              style={{
                display: 'grid',
                gridTemplateColumns: '1fr 1fr',
                borderBottom: '1px solid var(--surface-sunken)',
                background: rowBg,
                boxShadow: isPicked ? 'inset 3px 0 0 var(--primary)' : 'none',
              }}
            >
              {/* ---------- 左栏：原文 ---------- */}
              <div
                style={{
                  display: 'flex',
                  alignItems: 'flex-start',
                  gap: 8,
                  padding: '8px 10px',
                  borderRight: '1px solid var(--surface-sunken)',
                  minWidth: 0,
                }}
              >
                {isActionable && (
                  <button
                    type="button"
                    onClick={() => togglePick(s.id)}
                    title={isPicked ? '取消选择' : '选择这一条'}
                    aria-pressed={isPicked}
                    style={isPicked ? { ...chkBtn, background: 'var(--primary)', borderColor: 'var(--primary)', color: 'var(--surface)' } : chkBtn}
                  >
                    {isPicked ? '✓' : ''}
                  </button>
                )}
                <button
                  type="button"
                  onClick={(e) => { e.stopPropagation(); onSeek(s, true) }}
                  title="只播这一句"
                  style={{
                    display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                    width: 24, height: 24, flexShrink: 0, color: 'var(--info)',
                    background: 'var(--info-soft)', border: '1px solid var(--info-line)',
                    borderRadius: 4, cursor: 'pointer', marginTop: 1,
                  }}
                >
                  <PlayIcon size={11} />
                </button>
                <span style={{ fontSize: 12, color: 'var(--text-muted)', flexShrink: 0, paddingTop: 3, fontVariantNumeric: 'tabular-nums' }}>
                  {fmtMs(s.start_ms)}
                </span>
                {onSpeakerClick ? (
                  <SpeakerTag speaker={s.speaker} order={order} onClick={(e) => { e.stopPropagation(); onSpeakerClick(s, e.shiftKey) }} title="点一下换下一位发言人；Shift + 点击把这一整段同标签的句子一起换" />
                ) : (
                  <SpeakerTag speaker={s.speaker} order={order} />
                )}
                {srcEditId === s.id ? (
                  /* 左栏就地编辑原文：改完失焦即保存，不用另找保存按钮。 */
                  <textarea
                    autoFocus
                    value={srcDraft}
                    onChange={(e) => setSrcDraft(e.target.value)}
                    onBlur={() => { void commitSourceEdit(s) }}
                    onKeyDown={(e) => {
                      if (e.key === 'Escape') {
                        setSrcEditId(null)
                        setSrcDraft('')
                      }
                      // 回车保存（Shift+回车换行）：一句话通常不需要换行。
                      if (e.key === 'Enter' && !e.shiftKey) {
                        e.preventDefault()
                        void commitSourceEdit(s)
                      }
                    }}
                    title="直接改这句原文；回车或点到别处即保存，Esc 取消"
                    style={{
                      flex: 1, minWidth: 0, fontSize: 15, lineHeight: 1.7,
                      padding: '3px 7px', borderRadius: 5,
                      border: '1px solid var(--primary)',
                      background: 'var(--surface)', color: 'var(--text)',
                      fontFamily: 'inherit', resize: 'vertical', minHeight: 34,
                    }}
                  />
                ) : (
                  <div
                    onClick={() => onSeek(s, false)}
                    onDoubleClick={
                      onEditSentence
                        ? (e) => {
                            e.stopPropagation()
                            setSrcEditId(s.id)
                            setSrcDraft(s.text)
                          }
                        : undefined
                    }
                    title={onEditSentence ? '单击播放；双击直接改这句原文' : '单击播放'}
                    style={{
                      flex: 1, minWidth: 0, cursor: 'pointer', fontSize: 15, lineHeight: 1.7,
                      // 冗余碎片：整句标红划掉，一眼看出「这句没信息」
                      color: filler ? 'var(--danger)' : 'var(--text)',
                      textDecoration: filler ? 'line-through' : 'none',
                      textDecorationColor: filler ? 'var(--danger-line)' : undefined,
                      opacity: savingId === s.id ? 0.55 : 1,
                    }}
                  >
                    {/* 存疑句整句标黄：AI 说不清哪里错、也不敢改，让人自己判断。
                        和「差异大标红」区分开——红是「改得多」，黄是「看不懂」。 */}
                    {isFlag(sug)
                      ? <span style={{ background: 'var(--warning-soft, #fdf6e3)', borderBottom: '2px solid var(--warning, #d9a441)', borderRadius: 3, padding: '1px 3px' }}>{s.text}</span>
                      : heavy && sug
                        ? <span style={{ background: 'var(--danger-soft)', color: 'var(--danger)', borderRadius: 3, padding: '0 2px' }}>{s.text}</span>
                        : renderText(s)}
                    {savingId === s.id && (
                      <span style={{ fontSize: 11, color: 'var(--text-muted)', marginLeft: 6 }}>保存中…</span>
                    )}
                  </div>
                )}
              </div>

              {/* ---------- 右栏：AI 结果 + 操作 ---------- */}
              <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, padding: '8px 10px', minWidth: 0 }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  {filler ? (
                    /* 冗余碎片：直接写「删除此句」 */
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                      <span
                        style={{
                          display: 'inline-flex', alignItems: 'center', gap: 5, alignSelf: 'flex-start',
                          padding: '2px 9px', borderRadius: 4, fontSize: 12, fontWeight: 600,
                          background: 'var(--surface)', border: '1px solid var(--danger-line)', color: 'var(--danger)',
                        }}
                      >
                        ✕ 删除此句
                      </span>
                      <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>只有语气词，没有信息量</span>
                    </div>
                  ) : sug ? (
                    editId === s.id ? (
                      <textarea
                        autoFocus
                        value={draft}
                        onChange={(e) => setDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Escape') { setEditId(null); setDraft('') }
                          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) toggleEdit(s.id, sug.after)
                        }}
                        title="直接修改 AI 修正后的这一句；改完再点一次铅笔退出"
                        style={{
                          width: '100%', minHeight: 56, fontSize: 15, lineHeight: 1.7, padding: '4px 8px',
                          boxSizing: 'border-box', resize: 'vertical', color: 'var(--text)',
                          background: 'var(--surface)', border: '1px solid var(--primary)', borderRadius: 6,
                          caretColor: 'var(--text)',
                        }}
                      />
                    ) : isFlag(sug) ? (
                      /* 存疑句：没有改法，只有「这句可疑」和原因。
                         不给 ✓ 采纳按钮的语义（没东西可采纳），但仍可标黄保留。 */
                      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                        <span
                          style={{
                            display: 'inline-flex', alignItems: 'center', gap: 5, alignSelf: 'flex-start',
                            padding: '2px 9px', borderRadius: 4, fontSize: 12, fontWeight: 600,
                            background: 'var(--warning-soft, #fdf6e3)',
                            border: '1px solid var(--warning, #d9a441)',
                            color: 'var(--text)',
                          }}
                        >
                          ⚑ 存疑，请自己看
                        </span>
                        {sug?.reason && (
                          <span style={{ fontSize: 12, color: 'var(--text-secondary)', lineHeight: 1.6 }}>
                            {sug.reason}
                          </span>
                        )}
                      </div>
                    ) : (
                      <div style={{ fontSize: 15, lineHeight: 1.7, whiteSpace: 'pre-wrap', color: 'var(--text)' }}>
                        {/* 逐字对比：改动的字标黄；整句几乎全变则标红 */}
                        {diff
                          ? diff.right.map((p, i) =>
                              p.kind === 'equal' ? (
                                <span key={i}>{p.text}</span>
                              ) : (
                                <span
                                  key={i}
                                  style={
                                    heavy
                                      ? { background: 'var(--danger-soft)', color: 'var(--danger)', borderRadius: 3, padding: '0 2px' }
                                      : { background: 'var(--warning)', color: 'var(--surface)', borderRadius: 3, padding: '0 2px' }
                                  }
                                >
                                  {p.text}
                                </span>
                              ),
                            )
                          : sug.after}
                        {edited[s.id] != null && (
                          <span style={{ fontSize: 10, color: 'var(--text-muted)', marginLeft: 6 }}>已手改</span>
                        )}
                      </div>
                    )
                  ) : (
                    <span style={{ fontSize: 11, color: 'var(--text-faint)' }}>{polishing ? '' : '—'}</span>
                  )}
                </div>

                {/* 操作区：固定在右栏最右端，竖向对齐 */}
                {isActionable && (
                  <div style={{ display: 'flex', gap: 4, flexShrink: 0, width: 84, justifyContent: 'flex-end' }}>
                    {filler ? (
                      <>
                        <button type="button" onClick={() => onDelete?.(s)} title="同意删除这一句" aria-label="同意删除这一句"
                          style={{ ...actBtn, border: '1px solid var(--success-line)', color: 'var(--success)' }}>
                          <CheckIcon />
                        </button>
                        <button type="button" onClick={() => togglePick(s.id)} title="保留这一句（不删）" aria-label="保留这一句"
                          style={{ ...actBtn, border: '1px solid var(--danger-line)', color: 'var(--danger)' }}>
                          <CrossIcon />
                        </button>
                      </>
                    ) : (
                      isFlag(sug) ? (
                        /* 存疑句没有「改法」可采纳：只让人确认看过，或自己动手改。 */
                        <>
                          <button type="button" onClick={() => onDismiss(sug!)} title="知道了，保留原样" aria-label="知道了"
                            style={{ ...actBtn, border: '1px solid var(--success-line)', color: 'var(--success)' }}>
                            <CheckIcon />
                          </button>
                          <button type="button" onClick={() => toggleEdit(s.id, sug!.before)}
                            title={editId === s.id ? '退出编辑（保留修改）' : '自己改这句'} aria-label="自己改"
                            style={{
                              ...actBtn,
                              color: editId === s.id ? 'var(--surface)' : 'var(--text-secondary)',
                              background: editId === s.id ? 'var(--text)' : 'var(--surface)',
                              border: '1px solid ' + (editId === s.id ? 'var(--info)' : 'var(--info-line)'),
                            }}>
                            <EditIcon size={13} />
                          </button>
                        </>
                      ) : (
                      <>
                        <button type="button" onClick={() => onAccept(sug!, editId === s.id ? draft : edited[s.id])}
                          title="正确（采纳建议）" aria-label="采纳建议"
                          style={{ ...actBtn, border: '1px solid var(--success-line)', color: 'var(--success)' }}>
                          <CheckIcon />
                        </button>
                        <button type="button" onClick={() => onDismiss(sug!)} title="错误（保留原文）" aria-label="忽略建议"
                          style={{ ...actBtn, border: '1px solid var(--danger-line)', color: 'var(--danger)' }}>
                          <CrossIcon />
                        </button>
                        <button type="button" onClick={() => toggleEdit(s.id, sug!.after)}
                          title={editId === s.id ? '退出编辑（保留修改）' : '自己改'} aria-label="自己改"
                          style={{
                            ...actBtn,
                            color: editId === s.id ? 'var(--surface)' : 'var(--text-secondary)',
                            background: editId === s.id ? 'var(--text)' : 'var(--surface)',
                            border: '1px solid ' + (editId === s.id ? 'var(--info)' : 'var(--info-line)'),
                          }}>
                          <EditIcon size={13} />
                        </button>
                      </>
                      )
                    )}
                  </div>
                )}
              </div>
            </div>
          )
        })}

        {suggestions.length === 0 && !polishing && fillerCount === 0 && (
          <div style={{ padding: 20, fontSize: 12, color: 'var(--text-secondary)', textAlign: 'center' }}>
            未发现需要修改的句子。
          </div>
        )}
      </div>
    </div>
  )
}

// ---- 样式常量（内联，保持与现有代码风格一致） ----

const chkBtn: CSSProperties = {
  width: 18,
  height: 18,
  flexShrink: 0,
  marginTop: 3,
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  padding: 0,
  borderRadius: 4,
  border: '1.5px solid var(--line-strong)',
  background: 'var(--surface)',
  cursor: 'pointer',
  fontSize: 11,
  fontWeight: 700,
  lineHeight: 1,
  color: 'transparent',
}

const actBtn: CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  width: 24,
  height: 24,
  background: 'var(--surface)',
  borderRadius: 4,
  cursor: 'pointer',
  padding: 0,
}

const smallBtn: CSSProperties = {
  fontSize: 11,
  padding: '3px 10px',
  minHeight: 24,
  borderRadius: 4,
  border: '1px solid var(--line-strong)',
  background: 'var(--surface)',
  color: 'var(--text-secondary)',
  cursor: 'pointer',
}

const linkBtn: CSSProperties = {
  border: 'none',
  background: 'transparent',
  color: 'var(--primary)',
  fontSize: 11,
  minHeight: 24,
  padding: '2px 4px',
  cursor: 'pointer',
}
