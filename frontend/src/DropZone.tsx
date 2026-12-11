import { useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'

/**
 * 拖拽上传：把文件拖到界面上任意位置就能上传。
 *
 * 之前只能点「上传录音」再去文件选择器里翻目录，导入一次录音要点三层。
 * 研究者手上通常已经有导出好的 m4a/mp3/wav，拖进来最自然。
 *
 * 几个容易做错的细节（都处理了）：
 *  1. dragenter/dragleave 会在子元素之间反复触发，直接用会把遮罩闪成抽搐。
 *     用计数器统计「进入了几个元素、离开了几个」，归零才算真的离开。
 *  2. 必须 preventDefault 掉 dragover，否则浏览器会拒绝 drop
 *     （默认行为是「用浏览器打开这个文件」，会把当前页面替换掉）。
 *  3. 拖进来的可能是文件夹或多个文件。文件夹的 File 对象 size 常为 0 且
 *     读不出内容，要跳过并说明；多文件逐个上传。
 *  4. 只接受音频/视频/文本，其它类型不静默丢弃，要告诉用户为什么没进来。
 */

const AUDIO_EXT = [
  'mp3', 'wav', 'm4a', 'aac', 'flac', 'ogg', 'opus', 'wma', 'amr', 'aiff', 'aif', 'mp4', 'mov', 'mkv', 'webm', 'm4v',
]
const TEXT_EXT = ['txt', 'md', 'csv', 'json', 'srt', 'vtt']

export function extOf(name: string): string {
  const i = name.lastIndexOf('.')
  return i < 0 ? '' : name.slice(i + 1).toLowerCase()
}

export function isAcceptableFile(f: File): boolean {
  const e = extOf(f.name)
  return AUDIO_EXT.includes(e) || TEXT_EXT.includes(e)
}

export default function DropZone({
  onFiles,
  disabled,
  children,
}: {
  /** 收到一批可接受的文件。 */
  onFiles: (files: File[]) => void
  disabled?: boolean
  children: ReactNode
}) {
  const [active, setActive] = useState(false)
  const [rejected, setRejected] = useState<string[]>([])
  const depth = useRef(0)

  const reset = useCallback(() => {
    depth.current = 0
    setActive(false)
  }, [])

  const onDragEnter = useCallback(
    (e: React.DragEvent) => {
      if (disabled) return
      // 只有真的带着文件才算；拖动选中的文字不该触发上传遮罩。
      if (!Array.from(e.dataTransfer.types || []).includes('Files')) return
      e.preventDefault()
      depth.current += 1
      setActive(true)
    },
    [disabled],
  )

  const onDragOver = useCallback(
    (e: React.DragEvent) => {
      if (disabled) return
      if (!Array.from(e.dataTransfer.types || []).includes('Files')) return
      // 不 preventDefault 的话浏览器会尝试「打开」这个文件，页面直接被替换。
      e.preventDefault()
      e.dataTransfer.dropEffect = 'copy'
    },
    [disabled],
  )

  const onDragLeave = useCallback((e: React.DragEvent) => {
    e.preventDefault()
    depth.current -= 1
    if (depth.current <= 0) reset()
  }, [reset])

  const onDrop = useCallback(
    (e: React.DragEvent) => {
      if (disabled) return
      e.preventDefault()
      reset()

      const all = Array.from(e.dataTransfer.files || [])
      if (all.length === 0) return

      const good: File[] = []
      const bad: string[] = []
      for (const f of all) {
        // 文件夹拖进来会得到一个 size=0、type='' 的条目，读不出内容。
        if (f.size === 0 && !f.type) {
          bad.push(`${f.name}（文件夹不支持，请拖里面的文件）`)
          continue
        }
        if (!isAcceptableFile(f)) {
          bad.push(`${f.name}（不支持的格式）`)
          continue
        }
        good.push(f)
      }
      setRejected(bad)
      if (good.length) onFiles(good)
    },
    [disabled, onFiles, reset],
  )

  // 拖到窗口外松手时浏览器不派发 drop，遮罩会卡住。监听 window 的 dragend/drop 兜底。
  useEffect(() => {
    const clear = () => reset()
    window.addEventListener('dragend', clear)
    window.addEventListener('blur', clear)
    return () => {
      window.removeEventListener('dragend', clear)
      window.removeEventListener('blur', clear)
    }
  }, [reset])

  // 3 秒后自动收掉「格式不支持」提示，避免一直挂着。
  useEffect(() => {
    if (rejected.length === 0) return
    const t = setTimeout(() => setRejected([]), 4000)
    return () => clearTimeout(t)
  }, [rejected])

  return (
    <div
      onDragEnter={onDragEnter}
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
      style={{ position: 'relative', minHeight: 0, height: '100%', display: 'flex', flexDirection: 'column' }}
    >
      {children}

      {active && !disabled && (
        <div
          style={{
            position: 'absolute',
            inset: 0,
            zIndex: 30,
            borderRadius: 12,
            background: 'var(--primary-soft)',
            border: '2px dashed var(--primary)',
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 10,
            pointerEvents: 'none',
          }}
        >
          <div style={{ fontSize: 15, fontWeight: 600, color: 'var(--primary-text)' }}>松手即可上传</div>
          <div style={{ fontSize: 12, color: 'var(--text-secondary)', lineHeight: 1.7, textAlign: 'center' }}>
            支持 mp3 / wav / m4a / aac / flac / ogg 等音频
            <br />
            以及 txt / md 逐字稿；可以一次拖多个文件
          </div>
        </div>
      )}

      {rejected.length > 0 && (
        <div
          style={{
            position: 'absolute',
            left: 16,
            right: 16,
            bottom: 16,
            zIndex: 31,
            padding: '8px 12px',
            borderRadius: 8,
            background: 'var(--surface)',
            border: '1px solid var(--warning-line)',
            boxShadow: 'var(--shadow-md)',
            fontSize: 12,
            color: 'var(--warning)',
            lineHeight: 1.7,
          }}
        >
          <div style={{ fontWeight: 600, marginBottom: 2 }}>这些没有导入：</div>
          {rejected.slice(0, 4).map((r) => (
            <div key={r}>· {r}</div>
          ))}
          {rejected.length > 4 && <div>… 还有 {rejected.length - 4} 个</div>}
        </div>
      )}
    </div>
  )
}
