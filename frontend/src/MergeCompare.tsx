import { useMemo } from 'react'
import type { CSSProperties } from 'react'
import type { Sentence } from './types'
import { CheckIcon, CrossIcon, PlayIcon } from './icons'
import SpeakerTag from './SpeakerTag'

/**
 * 断句合并的左右对照面板。
 *
 * 为什么是左右两栏（用户明确要求，别再改成上下）：
 *   左栏是被 ASR 按停顿切碎的原始句子，右栏是合并结果。
 *   只有严格对齐，人才能一眼看出「哪几句被并成了一句」；
 *   上下堆叠要来回找对应关系，难看也不好用。
 *
 * 两种合并来源同时显示，颜色区分：
 *   绿色 = AI 自动判断的合并（llm resegment 的建议）
 *   蓝色 = 我自己手动勾选合并的
 *   红色 = 建议删除的冗余碎片
 *
 * 对齐做法：右栏用 CSS Grid 的 gridRow span，一组跨 N 行，
 * 高度自动等于左边 N 句的总高，不靠调 padding 凑。
 */
export type MergeGroup = {
  /** 这一组由哪些原句组成（句子 id） */
  ids: string[]
  /** 合并后的正文 */
  text: string
  /** AI 自动合并 */
  kind: 'auto'
  /** 为什么这么合并（只对 auto 有意义，显示给人审阅） */
  reason?: string
}

export default function MergeCompare({
  sentences,
  groups,
  order,
  busy,
  stage,
  onSeek,
  onSpeakerClick,
  onAccept,
  onReject,
  rejected,
  onApply,
  onClose,
  resegmenting = false,
  resegDone = true,
  onStop,
  onResume,
}: {
  sentences: Sentence[]
  groups: MergeGroup[]
  order: string[]
  busy: boolean
  stage: string
  onSeek: (s: Sentence, onlyThis: boolean) => void
  onSpeakerClick?: (s: Sentence, batch: boolean) => void
  /** 采纳某一组 */
  onAccept: (g: MergeGroup) => void
  /** 拒绝某一组 */
  onReject: (g: MergeGroup) => void
  /** 已被用户排除的组 key（ids.join('|')） */
  rejected: Set<string>
  /** 应用全部已接受的合并 */
  onApply: () => void
  onClose: () => void
  /** AI 整理任务正在后台推理（区别于落盘合并的 busy） */
  resegmenting?: boolean
  /** 后台整理任务是否完整跑完（中途停止时为 false，禁止只应用一半） */
  resegDone?: boolean
  onStop?: () => void
  onResume?: () => void
}) {

  const groupKey = (g: MergeGroup) => g.ids.join('|')

  /** 每个句子属于哪一组（没被合并的句子是 undefined） */
  const groupOf = useMemo(() => {
    const map = new Map<string, MergeGroup>()
    groups.forEach((g) => g.ids.forEach((id) => map.set(id, g)))
    return map
  }, [groups])

  const autoCount = groups.length

  /**
   * 把句子列表展开成「行」：
   *   - 普通句：一行
   *   - 组的第一句：一行，右栏跨 N 行
   *   - 组的后续句：一行，右栏留空（由第一行的 span 占位）
   *
   * 用 CSS Grid 时，右栏单元格要显式指定 gridRow 起点和 span，
   * 所以这里算出每一组在网格里的起始行。
   */
  const rows = useMemo(() => {
    const out: {
      s: Sentence
      /** 这一行右边要画的组（只有组的第一句才有） */
      group?: MergeGroup
      /** 组跨几行 */
      span: number
      /** 右栏这一格是不是被上面的组占了 */
      covered: boolean
    }[] = []

    let gridRow = 1
    const emitted = new Set<string>()

    sentences.forEach((s) => {
      const g = groupOf.get(s.id)
      if (!g) {
        out.push({ s, span: 1, covered: false })
        gridRow += 1
        return
      }
      if (emitted.has(groupKey(g))) {
        out.push({ s, span: 1, covered: true })
        gridRow += 1
        return
      }
      emitted.add(groupKey(g))
      out.push({ s, group: g, span: g.ids.length, covered: false })
      gridRow += 1
    })

    // 把 gridRow 起点写回去，供渲染时用
    let r = 1
    return out.map((row) => {
      const withRow = { ...row, startRow: r }
      r += 1
      return withRow
    })
  }, [sentences, groupOf])

  function accept(g: MergeGroup) { onAccept(g) }
  function reject(g: MergeGroup) { onReject(g) }

  // 默认全部接受：可提交的组 = 总组数 − 被排除的
  const acceptedCount = groups.filter((g) => !rejected.has(groupKey(g))).length
  const totalReducible = groups.reduce((n, g) => n + g.ids.length - 1, 0)

  return (
    <div style={{ flex: 1, minWidth: 0, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
      {/* ---- 顶部工具条 ---- */}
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
        <span style={{ color: 'var(--text)', fontWeight: 600 }}>原文 {sentences.length} 句</span>
        <span style={{ color: 'var(--text-muted)' }}>·</span>
        <span style={{ color: 'var(--success)' }}>{resegmenting ? '已出合并' : 'AI 合并'} {autoCount} 处</span>
        <span style={{ color: 'var(--text-muted)' }}>·</span>
        <span style={{ color: 'var(--text-secondary)' }}>可减少 {totalReducible} 句</span>
        {(resegmenting || (busy && stage)) && (
          <span style={{ color: 'var(--primary)' }}>{stage || '正在整理…'}</span>
        )}
        {!resegmenting && !resegDone && (
          <span style={{ color: 'var(--warning)', fontSize: 11 }}>
            {stage && stage.startsWith('已停止') ? stage : '任务未完整跑完，只显示已完成部分；请从断点继续，完成后再应用'}
          </span>
        )}

        <div style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 6 }}>
          {resegmenting && onStop && (
            <button
              type="button"
              onClick={onStop}
              disabled={stage === '正在停止…'}
              title="立即停止后台断句整理（已整理出的部分保留，可稍后从断点继续）"
              style={{ fontSize: 12, padding: '4px 10px', color: 'var(--danger)', borderColor: 'var(--danger-line)' }}
            >
              {stage === '正在停止…' ? '正在停止…' : '停止整理'}
            </button>
          )}
          {!resegmenting && !resegDone && onResume && (
            <button
              type="button"
              onClick={onResume}
              title="从上次停下的位置继续整理，保留已出的预览"
              style={{ fontSize: 12, padding: '4px 10px', color: 'var(--primary)' }}
            >
              从断点继续整理
            </button>
          )}
          <button
            type="button"
            onClick={onApply}
            disabled={busy || resegmenting || !resegDone || acceptedCount === 0}
            title={resegmenting ? 'AI 还在后台整理，全部跑完后才能应用，避免只应用一半' : !resegDone ? '任务中途停止，请先「从断点继续整理」跑完再应用' : '把当前未排除的合并写入正文并生成新版本'}
            style={
              busy || resegmenting || !resegDone || acceptedCount === 0
                ? { ...applyBtn, opacity: 0.45, cursor: 'not-allowed' }
                : applyBtn
            }
          >
            {resegmenting
              ? '整理中…（完成后可应用）'
              : busy
                ? '合并中…'
                : !resegDone
                  ? '未跑完不可应用'
                  : `应用 ${acceptedCount} 处合并`}
          </button>
          <button type="button" onClick={onClose} title="关闭合并对照" aria-label="关闭合并对照"
            style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 24, border: '1px solid var(--info-line)', color: 'var(--text-secondary)', background: 'var(--surface)', borderRadius: 4, cursor: 'pointer' }}>
            <CrossIcon />
          </button>
        </div>
      </div>

      {/* ---- 表头 ---- */}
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
        <div>原始句子</div>
        <div>合并后（绿＝AI 判断）</div>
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
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr' }}>
          {rows.map((row) => {
            const { s, group, span, covered, startRow } = row
            const inGroup = Boolean(group)
            const key = group ? groupKey(group) : ''
            const isRejected = group ? rejected.has(key) : false
            const isAccepted = Boolean(group) && !isRejected

            // 左栏背景：属于某个合并组 → 绿色淡染
            const leftBg = inGroup ? 'var(--success-soft)' : 'transparent'
            const leftBar = inGroup ? '3px solid var(--success)' : '3px solid transparent'

            return (
              <div key={s.id} style={{ display: 'contents' }}>
                {/* ---------- 左栏：原始句子 ---------- */}
                <div
                  style={{
                    gridColumn: 1,
                    gridRow: startRow,
                    display: 'flex',
                    alignItems: 'flex-start',
                    gap: 8,
                    padding: '8px 10px',
                    borderBottom: '1px solid var(--surface-sunken)',
                    borderLeft: leftBar,
                    background: leftBg,
                    minWidth: 0,
                  }}
                >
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
                  <div
                    onClick={() => onSeek(s, false)}
                    style={{
                      flex: 1, minWidth: 0, cursor: 'pointer', fontSize: 15, lineHeight: 1.7,
                      color: inGroup ? 'var(--text-secondary)' : 'var(--text)',
                    }}
                  >
                    {s.text}
                  </div>
                </div>

                {/* ---------- 右栏：合并结果（只在组的第一句画，跨 N 行） ---------- */}
                {covered ? null : (
                  <div
                    style={{
                      gridColumn: 2,
                      gridRow: group ? `${startRow} / span ${span}` : startRow,
                      display: 'flex',
                      alignItems: 'flex-start',
                      gap: 8,
                      padding: '8px 10px',
                      borderBottom: '1px solid var(--surface-sunken)',
                      borderLeft: '1px solid var(--surface-sunken)',
                      background: group ? 'var(--success-soft)' : 'transparent',
                      opacity: isRejected ? 0.5 : 1,
                      minWidth: 0,
                    }}
                  >
                    <div style={{ flex: 1, minWidth: 0 }}>
                      {group ? (
                        <>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 5, flexWrap: 'wrap' }}>
                            <span
                              style={{
                                fontSize: 10, fontWeight: 600, padding: '1px 7px', borderRadius: 4,
                                whiteSpace: 'nowrap',
                                background: 'var(--surface)',
                                border: `1px solid ${group.kind === 'auto' ? 'var(--success-line)' : 'var(--info-line)'}`,
                                color: group.kind === 'auto' ? 'var(--success)' : 'var(--info)',
                              }}
                            >
                              {group.kind === 'auto' ? 'AI 合并' : '我手动合并'} · {group.ids.length} 句 → 1 句
                            </span>
                            {isRejected && (
                              <span style={{ fontSize: 10, color: 'var(--text-muted)', fontWeight: 600 }}>已排除</span>
                            )}
                            {group.reason && (
                              <span style={{ fontSize: 10, color: 'var(--text-muted)', flex: '1 1 auto', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                                {group.reason}
                              </span>
                            )}
                          </div>
                          <div style={{ fontSize: 15, lineHeight: 1.7, color: 'var(--text)' }}>{group.text}</div>
                        </>
                      ) : (
                        <span style={{ fontSize: 15, lineHeight: 1.7, color: 'var(--text-secondary)' }}>{s.text}</span>
                      )}
                    </div>

                    {/* 操作区：固定最右端 */}
                    {group && (
                      <div style={{ display: 'flex', gap: 4, flexShrink: 0, width: 56, justifyContent: 'flex-end' }}>
                        <button type="button" onClick={() => accept(group)} title="接受这一处合并" aria-label="接受这一处合并"
                          style={{
                            ...actBtn,
                            border: `1px solid ${isAccepted ? 'var(--success)' : 'var(--success-line)'}`,
                            color: 'var(--success)',
                            background: isAccepted ? 'var(--success)' : 'var(--surface)',
                          }}>
                          <CheckIcon />
                        </button>
                        <button type="button" onClick={() => reject(group)} title="不要合并" aria-label="不要合并"
                          style={{
                            ...actBtn,
                            border: `1px solid ${isRejected ? 'var(--danger)' : 'var(--danger-line)'}`,
                            color: 'var(--danger)',
                            background: isRejected ? 'var(--danger)' : 'var(--surface)',
                          }}>
                          <CrossIcon />
                        </button>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      </div>

    </div>
  )
}

function fmtMs(ms: number) {
  const sec = Math.floor((ms || 0) / 1000)
  return `${String(Math.floor(sec / 60)).padStart(2, '0')}:${String(sec % 60).padStart(2, '0')}`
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

const applyBtn: CSSProperties = {
  fontSize: 12,
  padding: '4px 14px',
  minHeight: 26,
  borderRadius: 4,
  border: 'none',
  background: 'var(--primary)',
  color: 'var(--surface)',
  fontWeight: 600,
  cursor: 'pointer',
}
