import { useState } from 'react'
import type { CSSProperties } from 'react'
import * as api from '../api'

/**
 * 码本 Markdown 导入对话框。
 *
 * 为什么必须有预览这一步：导入是破坏性操作，尤其「替换」会清空用户手建的码。
 * 看不见结果就点确定是设计事故。所以流程固定为：
 *   贴/选 Markdown → 预览解析出的树 + 新增/跳过/冲突清单 → 选合并或替换 → 落盘
 *
 * 格式就是分级 Markdown（# / ## / ###），因为研究者手里的码本几乎都是这样写的，
 * 不发明新格式、不要求用户学东西。详见 docs/codebook-import-plan.md。
 */

type PreviewNode = {
  name: string
  definition: string
  children: PreviewNode[]
}

type Preview = {
  tree: PreviewNode[]
  total: number
  added: { id: string; name: string }[]
  added_count: number
  skipped: { name: string; path: string; id: string }[]
  skipped_count: number
  conflicts: {
    name: string
    path: string
    existing_definition: string
    imported_definition: string
  }[]
  conflict_count: number
  existing_count: number
}

const SAMPLE = `# 学习动机
内在动机指的是出于兴趣本身而学习。

## 内在动机
### 兴趣驱动
### 好奇心

## 外在动机
### 就业压力
### 家长期望
`

export default function CodebookImport({
  projectId,
  onClose,
  onImported,
}: {
  projectId: string
  onClose: () => void
  /** 导入成功：把新的 store 交回上层，避免再请求一次。 */
  onImported: (store: unknown) => void
}) {
  const [text, setText] = useState('')
  const [mode, setMode] = useState<'merge' | 'replace'>('merge')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState('')

  const canPreview = text.trim().length > 0 && !busy

  async function doPreview() {
    if (!canPreview) return
    setBusy(true)
    setError('')
    setDone('')
    try {
      const r = (await api.codebookPreview(projectId, text, mode)) as Preview
      setPreview(r)
    } catch (e) {
      setError(String(e).replace(/^Error:\s*/, ''))
      setPreview(null)
    } finally {
      setBusy(false)
    }
  }

  async function doApply() {
    if (!preview || busy) return
    if (mode === 'replace') {
      const ok = window.confirm(
        `替换会清空现有的 ${preview.existing_count} 个码（含你手工建的和改过的定义），只保留这次导入的内容。\n\n确定要替换吗？`,
      )
      if (!ok) return
    }
    setBusy(true)
    setError('')
    try {
      const r = (await api.codebookApply(projectId, text, mode, mode === 'replace')) as {
        store: unknown
        added_count: number
        skipped_count: number
        total_codes: number
      }
      setDone(`导入完成：新增 ${r.added_count} 个码，跳过 ${r.skipped_count} 个，现在共 ${r.total_codes} 个码。`)
      onImported(r.store)
    } catch (e) {
      setError(String(e).replace(/^Error:\s*/, ''))
    } finally {
      setBusy(false)
    }
  }

  async function pickFile() {
    // 用隐藏 input 选文件：不想为此引依赖，浏览器原生 file input 足够。
    const input = document.createElement('input')
    input.type = 'file'
    input.accept = '.md,.markdown,.txt,text/markdown,text/plain'
    input.onchange = async () => {
      const f = input.files?.[0]
      if (!f) return
      if (f.size > 1024 * 1024) {
        setError('文件太大（超过 1MB），请拆分后再导入。')
        return
      }
      const content = await f.text()
      setText(content)
      setPreview(null)
      setError('')
      setDone('')
    }
    input.click()
  }

  return (
    <div style={overlay} onClick={onClose}>
      <div style={panel} onClick={(e) => e.stopPropagation()}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <h2 style={{ margin: 0, fontSize: 16 }}>导入码本</h2>
          <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>
            用 # / ## / ### 分级写出的 Markdown
          </span>
          <button onClick={onClose} style={{ ...ghostBtn, marginLeft: 'auto' }} title="关闭">
            ✕
          </button>
        </div>

        {!preview && (
          <>
            <p style={{ margin: '10px 0 8px', fontSize: 12, color: 'var(--text-secondary)', lineHeight: 1.7 }}>
              标题层级就是码的层级：<code>#</code> 是顶层码，<code>##</code> 挂在它下面，
              <code>###</code> 再下一层。标题下第一段文字会作为这个码的定义。
            </p>
            <div style={{ display: 'flex', gap: 8, marginBottom: 8 }}>
              <button onClick={() => void pickFile()} style={ghostBtn}>
                选文件…
              </button>
              <button onClick={() => setText(SAMPLE)} style={ghostBtn}>
                填入示例
              </button>
            </div>
            <textarea
              value={text}
              onChange={(e) => {
                setText(e.target.value)
                setPreview(null)
                setDone('')
              }}
              placeholder="# 学习动机&#10;## 内在动机&#10;### 兴趣驱动"
              spellCheck={false}
              style={textarea}
            />
          </>
        )}

        {preview && (
          <div style={{ marginTop: 12 }}>
            <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap', fontSize: 12, marginBottom: 10 }}>
              <Stat label="解析出" value={`${preview.total} 个码`} />
              <Stat
                label="新增"
                value={`${preview.added_count}`}
                color="var(--success)"
              />
              <Stat
                label="已存在跳过"
                value={`${preview.skipped_count}`}
                color="var(--text-muted)"
              />
              <Stat
                label="定义冲突"
                value={`${preview.conflict_count}`}
                color={preview.conflict_count ? 'var(--warning)' : 'var(--text-muted)'}
              />
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 12 }}>
              <div style={box}>
                <div style={boxTitle}>将要导入的结构</div>
                <div style={{ overflowY: 'auto', maxHeight: 260 }}>
                  <Tree nodes={preview.tree} />
                </div>
              </div>
              <div style={box}>
                <div style={boxTitle}>
                  {mode === 'replace' ? '替换后' : '合并后'}的变化
                </div>
                <div style={{ overflowY: 'auto', maxHeight: 260, fontSize: 12 }}>
                  {preview.added_count === 0 && preview.skipped_count > 0 && (
                    <div style={{ color: 'var(--text-muted)' }}>
                      这份码本里的码都已经存在，导入不会改变任何东西。
                    </div>
                  )}
                  {preview.added.length > 0 && (
                    <div style={{ marginBottom: 8 }}>
                      <div style={{ color: 'var(--success)', fontWeight: 600, marginBottom: 3 }}>
                        新增 {preview.added.length} 个
                      </div>
                      {preview.added.map((a) => (
                        <div key={a.id} style={{ color: 'var(--text-secondary)', paddingLeft: 8 }}>
                          + {a.name}
                        </div>
                      ))}
                    </div>
                  )}
                  {preview.skipped.length > 0 && (
                    <div style={{ marginBottom: 8 }}>
                      <div style={{ color: 'var(--text-muted)', fontWeight: 600, marginBottom: 3 }}>
                        跳过 {preview.skipped.length} 个（已存在）
                      </div>
                      {preview.skipped.slice(0, 12).map((s, i) => (
                        <div key={`${s.id}-${i}`} style={{ color: 'var(--text-faint)', paddingLeft: 8 }}>
                          = {s.path}
                        </div>
                      ))}
                      {preview.skipped.length > 12 && (
                        <div style={{ color: 'var(--text-faint)', paddingLeft: 8 }}>
                          …还有 {preview.skipped.length - 12} 个
                        </div>
                      )}
                    </div>
                  )}
                  {preview.conflicts.length > 0 && (
                    <div>
                      <div style={{ color: 'var(--warning)', fontWeight: 600, marginBottom: 3 }}>
                        定义冲突 {preview.conflicts.length} 个（保留你原来的定义）
                      </div>
                      {preview.conflicts.map((c, i) => (
                        <div key={`${c.path}-${i}`} style={{ paddingLeft: 8, marginBottom: 4 }}>
                          <div style={{ color: 'var(--text-secondary)' }}>{c.path}</div>
                          <div style={{ color: 'var(--text-faint)' }}>
                            你的：{c.existing_definition.slice(0, 40)}
                          </div>
                          <div style={{ color: 'var(--text-faint)' }}>
                            导入的：{c.imported_definition.slice(0, 40)}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            </div>
          </div>
        )}

        {error && (
          <div style={{ marginTop: 10, fontSize: 12, color: 'var(--danger)', lineHeight: 1.6 }}>
            {error}
          </div>
        )}
        {done && (
          <div style={{ marginTop: 10, fontSize: 12, color: 'var(--success)', lineHeight: 1.6 }}>
            {done}
          </div>
        )}

        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 16 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12, cursor: 'pointer' }}>
            <input
              type="radio"
              checked={mode === 'merge'}
              onChange={() => {
                setMode('merge')
                setPreview(null)
                setDone('')
              }}
            />
            合并（默认，不动已有的码）
          </label>
          <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12, cursor: 'pointer' }}>
            <input
              type="radio"
              checked={mode === 'replace'}
              onChange={() => {
                setMode('replace')
                setPreview(null)
                setDone('')
              }}
            />
            替换（清空现有码本）
          </label>

          <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
            {preview ? (
              <>
                <button onClick={() => setPreview(null)} style={ghostBtn} disabled={busy}>
                  改内容
                </button>
                <button
                  onClick={() => void doApply()}
                  disabled={busy}
                  style={{ ...primaryBtn, opacity: busy ? 0.6 : 1 }}
                >
                  {busy ? '导入中…' : mode === 'replace' ? '确认替换' : `导入 ${preview.added_count} 个新码`}
                </button>
              </>
            ) : (
              <button
                onClick={() => void doPreview()}
                disabled={!canPreview}
                style={{ ...primaryBtn, opacity: canPreview ? 1 : 0.5 }}
              >
                {busy ? '解析中…' : '预览'}
              </button>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}

function Tree({ nodes, depth = 0 }: { nodes: PreviewNode[]; depth?: number }) {
  return (
    <>
      {nodes.map((n, i) => (
        <div key={`${n.name}-${i}`}>
          <div
            style={{
              paddingLeft: depth * 14,
              fontSize: 12,
              lineHeight: 1.9,
              color: depth === 0 ? 'var(--text)' : 'var(--text-secondary)',
              fontWeight: depth === 0 ? 600 : 400,
            }}
          >
            {depth > 0 && <span style={{ color: 'var(--text-faint)' }}>└ </span>}
            {n.name}
            {n.definition && (
              <span style={{ color: 'var(--text-faint)', fontWeight: 400 }}>
                {' '}
                — {n.definition.slice(0, 30)}
              </span>
            )}
          </div>
          {n.children.length > 0 && <Tree nodes={n.children} depth={depth + 1} />}
        </div>
      ))}
    </>
  )
}

function Stat({ label, value, color }: { label: string; value: string; color?: string }) {
  return (
    <span style={{ color: 'var(--text-muted)' }}>
      {label} <strong style={{ color: color ?? 'var(--text)' }}>{value}</strong>
    </span>
  )
}

const overlay: CSSProperties = {
  position: 'fixed',
  inset: 0,
  zIndex: 70,
  background: 'rgba(16, 24, 40, 0.36)',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  padding: 24,
  boxSizing: 'border-box',
}

const panel: CSSProperties = {
  width: 860,
  maxWidth: '100%',
  maxHeight: '88vh',
  overflowY: 'auto',
  background: 'var(--surface)',
  borderRadius: 14,
  padding: 22,
  boxShadow: '0 12px 40px rgba(16, 24, 40, 0.18)',
}

const textarea: CSSProperties = {
  width: '100%',
  minHeight: 200,
  boxSizing: 'border-box',
  fontSize: 12.5,
  lineHeight: 1.75,
  padding: '10px 12px',
  border: '1px solid var(--line-strong)',
  borderRadius: 8,
  fontFamily: 'var(--font-mono)',
  resize: 'vertical',
}

const box: CSSProperties = {
  border: '1px solid var(--line)',
  borderRadius: 8,
  padding: '8px 10px',
  background: 'var(--surface-sunken)',
}

const boxTitle: CSSProperties = {
  fontSize: 12,
  fontWeight: 600,
  color: 'var(--text-secondary)',
  marginBottom: 6,
}

const ghostBtn: CSSProperties = {
  fontSize: 12,
  padding: '4px 10px',
  background: 'transparent',
  color: 'var(--text-secondary)',
  border: '1px solid var(--line-strong)',
  borderRadius: 6,
  cursor: 'pointer',
}

const primaryBtn: CSSProperties = {
  fontSize: 12,
  padding: '5px 14px',
  background: 'var(--primary)',
  color: 'var(--text-on-primary)',
  border: 'none',
  borderRadius: 6,
  cursor: 'pointer',
}
