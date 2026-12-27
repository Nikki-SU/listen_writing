import type { MouseEvent } from 'react'
import { speakerColor } from './speakerColors'

/**
 * 发言人标签：个人录音与协作材料共用同一份渲染。
 * 同一个人按出场顺序取色，同一颜色在所有视图一致，杜绝“个人页彩色、协作页灰色”的两套皮。
 */
export function speakerOrderFrom(sentences: { speaker?: string }[]): string[] {
  return [...new Set(sentences.map((s) => s.speaker).filter(Boolean))] as string[]
}

export default function SpeakerTag({
  speaker,
  order,
  onClick,
  title,
  pending,
}: {
  speaker?: string
  order: string[]
  onClick?: (e: MouseEvent<HTMLButtonElement>) => void
  title?: string
  /** 正在声纹识别且该句还没出标签：显示「识别中」微闪胶囊，而不是灰扑扑的「未标注」 */
  pending?: boolean
}) {
  const isPending = Boolean(pending && !speaker)
  const tone = speaker ? speakerColor(speaker, order) : null
  const style = {
    fontSize: 11,
    color: isPending ? 'var(--primary)' : tone ? tone.fg : 'var(--text-muted)',
    background: isPending ? 'var(--info-soft)' : tone ? tone.bg : 'var(--surface-sunken)',
    border: isPending ? '1px solid var(--info-line)' : tone ? `1px solid ${tone.border}` : '1px dashed var(--line-strong)',
    borderRadius: 4,
    padding: '1px 6px',
    alignSelf: 'flex-start' as const,
    flexShrink: 0,
    cursor: onClick ? 'pointer' : 'default',
    animation: isPending ? 'diag-blink 1s ease-in-out infinite' : undefined,
  }
  const label = speaker || (isPending ? '声纹识别中' : '未标注')
  if (onClick) {
    return <button type="button" onClick={onClick} title={title} style={style}>{label}</button>
  }
  return <span title={title} style={style}>{label}</span>
}
