import type { ReactNode } from 'react'
import type { RedactionMark, RedactionSuggestion } from './types'

/**
 * 脱敏的两个纯逻辑：选区坐标计算 + 正文高亮渲染。
 * 个人录音与协作材料共用同一份——同一段文字、同一批标记，两处显示与交互完全一致。
 * 普通视图正文只加彩色底纹、不替换文字（保证选区坐标不漂移）；preview=true 时只读展示模糊说法替换效果。
 */

/** 从页面选区算出相对某句子容器的纯文本字符偏移；选区不在容器内返回 null。 */
export function selectionRangeById(containerId: string): { start: number; end: number } | null {
  const sel = window.getSelection()
  if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null
  const container = document.getElementById(containerId)
  if (!container) return null
  const range = sel.getRangeAt(0)
  if (!container.contains(range.commonAncestorContainer)) return null
  const pre = document.createRange()
  pre.selectNodeContents(container)
  pre.setEnd(range.startContainer, range.startOffset)
  const start = pre.toString().length
  const end = start + sel.toString().length
  sel.removeAllRanges()
  return end > start ? { start, end } : null
}

export type RenderRedactionOptions = {
  /** 尚未采纳的 AI 建议：以虚线底纹实时标在正文上，不影响已确认标记。 */
  pending?: RedactionSuggestion[]
  /** 只读预览：把已确认标记直接显示成占位符（此模式下禁用划词标记，避免坐标漂移）。 */
  preview?: boolean
}

/** 把句子正文按脱敏标记渲染成带底纹的片段；redactMode 下点标记可移除。 */
export function renderRedactedText(
  text: string,
  marks: RedactionMark[],
  redactMode: boolean,
  onRemove?: (mark: RedactionMark) => void,
  options?: RenderRedactionOptions,
): ReactNode {
  const list = marks
    .filter((m) => m.sentence_id && m.start < m.end && m.end <= text.length)
    .sort((a, b) => a.start - b.start)

  if (options?.preview) {
    if (!list.length) return text
    const nodes: ReactNode[] = []
    let cursor = 0
    list.forEach((m, i) => {
      if (m.start < cursor) return
      if (m.start > cursor) nodes.push(text.slice(cursor, m.start))
      nodes.push(
        <span
          key={m.id || i}
          title={`原文：${text.slice(m.start, m.end)}（导出时即为 ${m.placeholder}）`}
          style={{
            background: `${m.color}22`,
            color: m.color,
            border: `1px solid ${m.color}55`,
            borderRadius: 3,
            padding: '0 3px',
            fontSize: '0.92em',
          }}
        >
          {m.placeholder}
        </span>,
      )
      cursor = m.end
    })
    if (cursor < text.length) nodes.push(text.slice(cursor))
    return nodes
  }

  const pending = (options?.pending ?? [])
    .filter((p) => p.start >= 0 && p.start < p.end && p.end <= text.length)
    .sort((a, b) => a.start - b.start)
  const keptPending: RedactionSuggestion[] = []
  for (const p of pending) {
    const hitMark = list.some((m) => p.start < m.end && m.start < p.end)
    const hitPending = keptPending.some((k) => p.start < k.end && k.start < p.end)
    if (!hitMark && !hitPending) keptPending.push(p)
  }

  if (!list.length && !keptPending.length) return text

  // 合并两类区间按位置排一次，避免嵌套 span 造成文字重复。
  const spans = [
    ...list.map((m) => ({ start: m.start, end: m.end, mark: m, sug: null as RedactionSuggestion | null })),
    ...keptPending.map((s) => ({ start: s.start, end: s.end, mark: null as RedactionMark | null, sug: s })),
  ].sort((a, b) => a.start - b.start)

  const nodes: ReactNode[] = []
  let cursor = 0
  spans.forEach((sp, i) => {
    if (sp.start < cursor) return
    if (sp.start > cursor) nodes.push(text.slice(cursor, sp.start))
    if (sp.mark) {
      const m = sp.mark
      nodes.push(
        <span
          key={m.id || `m-${i}`}
          title={`${m.category_name}：导出时改写为「${m.placeholder}」${redactMode ? '（点击移除）' : ''}`}
          onClick={(e) => { e.stopPropagation(); if (redactMode) onRemove?.(m) }}
          style={{
            background: `${m.color}22`,
            borderBottom: `2px solid ${m.color}`,
            borderRadius: 3,
            cursor: redactMode ? 'pointer' : 'text',
          }}
        >
          {text.slice(m.start, m.end)}
        </span>,
      )
    } else if (sp.sug) {
      const s = sp.sug
      const color = s.color || '#e5484d'
      nodes.push(
        <span
          key={`s-${i}`}
          title={`AI 建议（未写入）：${s.category_name || s.category_id} → ${s.placeholder}（可在上方建议列表采纳或忽略）`}
          style={{
            background: `${color}14`,
            borderBottom: `2px dashed ${color}`,
            borderRadius: 3,
          }}
        >
          {text.slice(s.start, s.end)}
        </span>,
      )
    }
    cursor = sp.end
  })
  if (cursor < text.length) nodes.push(text.slice(cursor))
  return nodes
}
