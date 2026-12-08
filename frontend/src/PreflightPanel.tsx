import { useEffect, useState } from 'react'

// 后台准备面板：把后端 /api/preflight 的进度用中文、进度条展示给非技术用户。
// 不出现代码、不出现黑窗口；可随时收起，不影响正常使用。

type Step = {
  id: string
  label: string
  status: string  // pending | running | done | error
  message: string
  progress: number
  received: number
  total: number
  speed: number
}

type PreflightState = {
  status: string  // idle | running | done | error
  message: string
  steps: Step[]
  current: string
  updated_at: string
}

async function fetchPreflight(): Promise<PreflightState | null> {
  try {
    const resp = await fetch('/api/preflight', { cache: 'no-store' })
    if (!resp.ok) return null
    return await resp.json()
  } catch {
    return null
  }
}

function pctOf(state: PreflightState | null): number {
  if (!state || state.steps.length === 0) return 0
  const sum = state.steps.reduce((acc, s) => {
    if (s.status === 'done') return acc + 1
    if (s.status === 'running') return acc + Math.min(1, (s.progress || 0) / 100)
    return acc
  }, 0)
  return Math.round((sum / state.steps.length) * 100)
}

export default function PreflightPanel() {
  const [state, setState] = useState<PreflightState | null>(null)
  const [collapsed, setCollapsed] = useState(false)
  const [dismissed, setDismissed] = useState(false)

  useEffect(() => {
    let alive = true
    const poll = async () => {
      const data = await fetchPreflight()
      if (alive && data) setState(data)
    }
    void poll()
    const timer = setInterval(() => void poll(), 1500)
    return () => { alive = false; clearInterval(timer) }
  }, [])

  // 只有「正在下载」时才需要弹面板；空闲/从未开始时什么都不显示。
  if (!state || state.status === 'idle' || dismissed) return null
  const isRunning = state.status === 'running'
  const totalPct = pctOf(state)
  const doneCount = state.steps.filter((s) => s.status === 'done').length
  const errCount = state.steps.filter((s) => s.status === 'error').length

  return (
    <div
      role="status"
      style={{
        position: 'fixed',
        right: 20,
        bottom: 20,
        width: collapsed ? 260 : 340,
        maxHeight: collapsed ? 52 : 'min(70vh, 460px)',
        overflow: 'hidden',
        background: '#fff',
        border: '1px solid #dfe3e8',
        borderRadius: 12,
        boxShadow: '0 6px 24px rgba(0,0,0,.12)',
        zIndex: 60,
        fontSize: 13,
      }}
    >
      {/* 标题栏 */}
      <div
        style={{
          display: 'flex', alignItems: 'center', gap: 8,
          padding: '10px 14px', background: isRunning ? '#eef5ff' : errCount ? '#fdecea' : '#eef8f0',
          borderBottom: collapsed ? 'none' : '1px solid #eef0f3', cursor: 'pointer',
        }}
        onClick={() => setCollapsed((v) => !v)}
      >
        <span style={{ fontSize: 15 }}>{isRunning ? '⏬' : errCount ? '⚠️' : '✅'}</span>
        <strong style={{ flex: 1 }}>
          {isRunning ? '正在准备模型与组件' : errCount ? '部分内容未准备好' : '模型与组件已就绪'}
        </strong>
        <span style={{ color: '#888', fontSize: 12 }}>{doneCount}/{state.steps.length} 项</span>
        <button
          onClick={(e) => { e.stopPropagation(); setCollapsed((v) => !v) }}
          title={collapsed ? '展开' : '收起'}
          style={{ border: 'none', background: 'none', cursor: 'pointer', fontSize: 13, color: '#888' }}
        >
          {collapsed ? '▲' : '▼'}
        </button>
        {!isRunning && (
          <button
            onClick={(e) => { e.stopPropagation(); setDismissed(true) }}
            title="关闭"
            style={{ border: 'none', background: 'none', cursor: 'pointer', fontSize: 14, color: '#888' }}
          >
            ×
          </button>
        )}
      </div>

      {!collapsed && (
        <div style={{ padding: '10px 14px', overflowY: 'auto', maxHeight: 'min(60vh, 390px)' }}>
          {/* 总进度条 */}
          <div style={{ height: 7, background: '#eef0f3', borderRadius: 4, overflow: 'hidden' }}>
            <div
              style={{
                width: `${Math.max(2, totalPct)}%`, height: '100%',
                background: isRunning ? '#4285f4' : errCount ? '#e0a800' : '#1e7e34',
                borderRadius: 4, transition: 'width .4s',
              }}
            />
          </div>
          <p style={{ margin: '8px 0 10px', fontSize: 12, color: '#666', lineHeight: 1.6 }}>
            {state.message}
            {isRunning && ' · 你可以继续使用其他功能，下载在后台自动进行。'}
          </p>

          {/* 逐项进度 */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {state.steps.map((s) => (
              <div key={s.id}>
                <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, fontSize: 12 }}>
                  <span style={{ color: s.status === 'error' ? '#b00020' : '#333', flex: 1 }}>{s.label}</span>
                  <span style={{ color: '#999', flexShrink: 0 }}>
                    {s.status === 'done' ? '✓ 已就绪'
                      : s.status === 'error' ? '失败'
                      : s.status === 'running' ? `${s.progress || 0}%`
                      : '等待中'}
                  </span>
                </div>
                {s.status === 'running' && (
                  <>
                    <div style={{ height: 4, background: '#eef0f3', borderRadius: 3, marginTop: 4 }}>
                      <div style={{ width: `${Math.max(3, s.progress || 0)}%`, height: 4, background: '#4285f4', borderRadius: 3 }} />
                    </div>
                    <div style={{ fontSize: 11, color: '#999', marginTop: 3 }}>{s.message}</div>
                  </>
                )}
                {s.status === 'error' && (
                  <div style={{ fontSize: 11, color: '#b00020', marginTop: 3 }}>{s.message}</div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}
