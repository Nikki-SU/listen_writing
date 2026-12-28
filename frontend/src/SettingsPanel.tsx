import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import * as api from './api'
import { jobFor, useModels } from './useModels'
import type { AppSettings, ModelJob, ModelOption, ModelState, ModelStatus, SettingsPayload } from './types'
import { ICON_BTN, DownloadIcon, RefreshIcon, StopIcon } from './icons'

// 设置弹层：身份 + 模型。模型选项由后端 S-1 返回（唯一权威），
// 前端只渲染，不重复维护标签与最低配置。切换模型对“之后的转写/AI 任务”生效，
// 已完成的录音不会被追溯改动——这是用户的预期，也避免悄悄重跑长任务。
export default function SettingsPanel({
  onClose,
  onSaved,
  runningVer,
  pageVer,
}: {
  onClose: () => void
  onSaved?: (s: AppSettings) => void
  /** 运行中后端返回的版本；后端没连上时为 null。 */
  runningVer?: { frontend: number; backend: number } | null
  /** 页面自己内置的版本（这份 JS 是从线上加载的那一版）。 */
  pageVer?: { frontend: number; backend: number }
}) {
  const [payload, setPayload] = useState<SettingsPayload | null>(null)
  const [nick, setNick] = useState('')
  const [deviceCode, setDeviceCode] = useState('')
  const [leafInfo, setLeafInfo] = useState<{ code: string; urls: string[] } | null>(null)
  const [leafError, setLeafError] = useState('')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const { models, error: modelError, download, cancel } = useModels(1500)
  // 补充组件（MinerU / 向量模型）统一在这里安装，知识库页只显示状态。
  const [mineru, setMineru] = useState<api.MineruStatus | null>(null)
  const [embed, setEmbed] = useState<{ models: { key: string; label: string; ready: boolean }[]; max_loaded: number } | null>(null)
  const [componentError, setComponentError] = useState('')
  const [embedError, setEmbedError] = useState('')
  const [diag, setDiag] = useState<api.DiagSnapshot | null>(null)
  const [diagBusy, setDiagBusy] = useState('')

  async function runCheck(scope: 'active' | 'all' | 'asr' | 'llm' | 'mineru' | 'embed' | 'speaker' | 'backend') {
    setDiagBusy(scope)
    try {
      await api.startDiagnostics(scope)
      setDiag(await api.fetchDiagnostics())
    } finally {
      setDiagBusy('')
    }
  }

  // 后端真实检测中，前端轮询刷新每个组件的状态灯。
  useEffect(() => {
    if (!diag?.items.some((i) => i.status === 'checking')) return
    const timer = window.setInterval(() => {
      void api.fetchDiagnostics().then(setDiag).catch(() => undefined)
    }, 700)
    return () => window.clearInterval(timer)
  }, [diag])

  const refreshComponents = () => Promise.all([
    api.kbApi.mineruStatus().then(setMineru).catch(() => undefined),
    api.kbApi.embedStatus()
      .then((e) => { setEmbed(e); setEmbedError('') })
      .catch((e) => setEmbedError(String(e).replace(/^Error:\s*/, ''))),
  ])

  useEffect(() => {
    void refreshComponents()
    void api.fetchDiagnostics().then(setDiag).catch(() => undefined)
  }, [])

  // MinerU 安装、向量模型下载都是长任务：运行中每 1.5 秒刷新一次状态。
  const embedRunning = (models?.jobs ?? []).some((j) => j.kind === 'embed' && j.status === 'running')
  useEffect(() => {
    if (!mineru?.install.running && !embedRunning) return
    const timer = window.setInterval(() => { void refreshComponents() }, 1500)
    return () => window.clearInterval(timer)
  }, [mineru?.install.running, embedRunning])

  useEffect(() => {
    let cancelled = false
    api
      .fetchSettings()
      .then((p) => {
        if (cancelled) return
        setPayload(p)
        setNick(p.settings.identity.nick)
        setDeviceCode(p.settings.identity.device_code)
      })
      .catch((e) => !cancelled && setError(String(e)))
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    api
      .fetchLeafInfo()
      .then((info) => !cancelled && setLeafInfo({ code: info.code, urls: info.urls }))
      .catch((e) => !cancelled && setLeafError(String(e)))
    return () => {
      cancelled = true
    }
  }, [])

  // 写设置一律乐观更新 + 回滚（工程纪律三.3）。
  async function patch(fields: Partial<AppSettings>, optimistic: Partial<AppSettings>) {
    if (!payload) return
    const before = payload.settings
    setPayload({ ...payload, settings: { ...before, ...optimistic } })
    setSaving(true)
    setError('')
    try {
      const s = await api.updateSettings(fields)
      setPayload((p) => (p ? { ...p, settings: s } : p))
      onSaved?.(s)
    } catch (e) {
      setPayload((p) => (p ? { ...p, settings: before } : p))
      setError(`保存失败：${String(e)}`)
    } finally {
      setSaving(false)
    }
  }

  function saveNick() {
    if (!payload) return
    const trimmed = nick.trim()
    if (!trimmed || trimmed === payload.settings.identity.nick) {
      setNick(payload.settings.identity.nick)
      return
    }
    void patch({ identity: { ...payload.settings.identity, nick: trimmed } }, {
      identity: { ...payload.settings.identity, nick: trimmed },
    })
  }

  function saveDeviceCode() {
    if (!payload) return
    const current = payload.settings.identity.device_code
    const code = deviceCode.trim()
    if (code === current) return
    if (code.length < 4 || code.length > 64 || !/^[A-Za-z0-9._:-]+$/.test(code)) {
      setDeviceCode(current)
      setError('设备码需为 4–64 位，只能包含字母、数字和 . _ : -')
      return
    }
    void patch({ identity: { ...payload.settings.identity, device_code: code } }, {
      identity: { ...payload.settings.identity, device_code: code },
    })
  }

  function installMineru(resume: boolean, force = false) {
    const size = mineru?.disk_required_gb ? `约 ${mineru.disk_required_gb}GB` : '数 GB'
    const tip = force
      ? '重新安装会删除 MinerU 的独立运行环境并重装依赖（已下载的模型会保留），不会影响主程序或系统环境。继续？'
      : resume
        ? '继续安装会跳过已完成步骤，并从上次中断处续传已下载的包。继续？'
        : `安装 PDF 转换组件需要下载${size}（依赖 + 模型），且转换在 CPU 上较慢。继续安装？`
    if (!window.confirm(tip)) return
    setComponentError('')
    void api.kbApi.mineruInstall(force).then(() => refreshComponents())
      .catch((e) => setComponentError(`安装启动失败：${String(e).replace(/^Error:\s*/, '')}`))
  }

  function cancelMineru(clearProgress: boolean) {
    if (clearProgress && !window.confirm('清除已完成的安装进度？已下载的包会保留，但步骤会从头开始。')) return
    void api.kbApi.mineruCancel(clearProgress).then(() => refreshComponents())
      .catch((e) => setComponentError(String(e)))
  }

  function statusOf(kind: 'asr' | 'llm', id: string): ModelStatus | undefined {
    const list = kind === 'asr' ? models?.asr : models?.llm
    return list?.find((m) => m.id === id)
  }

  return (
    <div
      onClick={onClose}
      style={{
        position: 'fixed',
        inset: 0,
        zIndex: 50,
        background: 'rgba(16, 24, 40, 0.32)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        padding: 24,
        boxSizing: 'border-box',
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        className="scroll-hidden"
        style={{
          width: 620,
          maxWidth: '100%',
          maxHeight: '86vh',
          overflowY: 'auto',
          background: 'var(--surface)',
          borderRadius: 14,
          padding: 24,
          boxShadow: '0 12px 40px rgba(16, 24, 40, 0.18)',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
          <h2 style={{ margin: 0, fontSize: 18, flex: 1 }}>设置</h2>
          {/* 版本号放在标题行：面板内容很长要滚动，放底部用户根本看不到，
              而它正是判断「更新生效了没有」的唯一依据。 */}
          <span style={{ fontSize: 11, color: 'var(--text-faint)', whiteSpace: 'nowrap' }}>
            {pageVer && <>页面 {pageVer.frontend} · </>}
            后端 {runningVer ? runningVer.backend : '未连接'}
            {runningVer && pageVer && runningVer.backend !== pageVer.backend && (
              <span style={{ color: 'var(--warning)' }}> · 待重启</span>
            )}
          </span>
          <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>{saving ? '保存中…' : '改动自动保存'}</span>
          <button onClick={onClose} style={{ fontSize: 12, padding: '3px 10px', color: 'var(--text-secondary)' }}>
            关闭
          </button>
        </div>
        <p style={{ margin: '8px 0 0', fontSize: 12, color: 'var(--text-muted)', lineHeight: 1.7 }}>
          模型负责“转得快不快、改得准不准”，这里改的是后续任务要用的引擎；已有录音不会被重跑。
        </p>

        <Section title="健康检测">
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
            <span style={{ fontSize: 12, color: 'var(--text-muted)', flex: 1 }}>
              真实装载并试跑一次，看到红点就知道哪个组件不可用
            </span>
            <button
              onClick={() => void runCheck('all')}
              disabled={Boolean(diagBusy)}
              style={{
                fontSize: 12, padding: '5px 12px', borderRadius: 4,
                border: '1px solid var(--primary-line)', background: 'var(--primary-soft)',
                color: 'var(--primary)', cursor: 'pointer',
              }}
            >
              {diagBusy === 'all' ? '检测中…' : '一键检查全部组件'}
            </button>
          </div>
          {(
            [
              ['asr', 'ASR 模型'],
              ['llm', 'LLM 模型'],
              ['mineru', 'MinerU'],
              ['embed', 'Embedding 向量库'],
              ['speaker', '声纹模型'],
              ['backend', '后端服务'],
            ] as const
          ).map(([group, title]) => {
            const items = (diag?.items ?? []).filter((i) => i.group === group)
            return (
              <div key={group} style={{ borderTop: '1px solid var(--line)', padding: '8px 0' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span style={{ fontSize: 13, fontWeight: 600, flex: 1 }}>{title}</span>
                  <button
                    onClick={() => void runCheck(group)}
                    disabled={Boolean(diagBusy)}
                    style={{
                      fontSize: 11, padding: '3px 10px', borderRadius: 4,
                      border: '1px solid var(--line-strong)', background: 'var(--surface)',
                      color: 'var(--text-secondary)', cursor: 'pointer',
                    }}
                  >
                    {diagBusy === group ? '检测中…' : '检查这一部分'}
                  </button>
                </div>
                {items.length > 0 && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 4, marginTop: 6 }}>
                    {items.map((i) => (
                      <div key={i.id} style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12 }}>
                        <span className={`diag-dot ${i.status}`} title={i.reason} />
                        <span style={{ flexShrink: 0, color: 'var(--text)' }}>{i.label}</span>
                        <span style={{ color: i.status === 'fail' ? 'var(--danger)' : 'var(--text-muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {i.reason}{i.ms ? ` · ${i.ms}ms` : ''}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )
          })}
        </Section>

        {(error || modelError) && (
          <div style={{ color: 'var(--danger)', fontSize: 13, marginTop: 12 }}>{error || modelError}</div>
        )}
        {!payload && !error && (
          <div style={{ color: 'var(--text-muted)', fontSize: 13, marginTop: 24 }}>正在读取设置…</div>
        )}

        {payload && (
          <>
            <Section title="你是谁">
              <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
                <label style={{ fontSize: 13, color: 'var(--text-secondary)', width: 70 }}>昵称</label>
                <input
                  value={nick}
                  onChange={(e) => setNick(e.target.value)}
                  onBlur={saveNick}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') e.currentTarget.blur()
                  }}
                  placeholder="用于版本记录里的作者"
                  style={{ flex: 1, fontSize: 13 }}
                />
              </div>
              <div style={{ display: 'flex', gap: 10, alignItems: 'center' }}>
                <label style={{ fontSize: 13, color: 'var(--text-secondary)', width: 70 }}>设备码</label>
                <input
                  value={deviceCode}
                  onChange={(e) => setDeviceCode(e.target.value)}
                  onBlur={saveDeviceCode}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') e.currentTarget.blur()
                    if (e.key === 'Escape') setDeviceCode(payload.settings.identity.device_code)
                  }}
                  spellCheck={false}
                  style={{ flex: 1, fontSize: 12, letterSpacing: '0.06em' }}
                />
              </div>
              <p style={{ margin: 0, fontSize: 11, color: 'var(--text-muted)' }}>
                设备码用于协作时区分“谁改的”。可以改成你易记的标识（4–64 位字母数字），改完后本机旧授权仍按原码记录。
              </p>
            </Section>

            <Section title="手机 / 平板（同一 Wi-Fi）">
              {leafError && <div style={{ fontSize: 12, color: 'var(--danger)' }}>{leafError}</div>}
              {leafInfo ? (
                <>
                  <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
                    <label style={{ fontSize: 13, color: 'var(--text-secondary)', width: 70 }}>配对码</label>
                    <span style={{ fontSize: 22, letterSpacing: '0.22em', fontFamily: 'ui-monospace, monospace' }}>
                      {leafInfo.code}
                    </span>
                  </div>
                  <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
                    <label style={{ fontSize: 13, color: 'var(--text-secondary)', width: 70 }}>访问地址</label>
                    {leafInfo.urls.map((u) => (
                      <code key={u} style={{ fontSize: 12.5, color: 'var(--primary)' }}>{u}</code>
                    ))}
                    <button
                      style={{ fontSize: 12, padding: '3px 10px' }}
                      onClick={() => void navigator.clipboard?.writeText(leafInfo.urls[0] || '')}
                    >
                      复制链接
                    </button>
                  </div>
                  <p style={{ margin: 0, fontSize: 11, color: 'var(--text-muted)', lineHeight: 1.7 }}>
                    手机与电脑连同一个 Wi-Fi，用浏览器打开上面的地址，输入配对码。手机不跑模型、不存整库，
                    改完直接写回这台电脑；电脑上按 F5 即可看到。首次配对后手机会记住授权。
                  </p>
                </>
              ) : (
                !leafError && <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>正在读取配对信息…</div>
              )}
            </Section>

            <Section title="转写模型（语音 → 文字）">
              {payload.options.asr.map((m) => (
                <ModelRow
                  key={m.id}
                  option={m}
                  checked={payload.settings.asr_model === m.id}
                  onSelect={() => void patch({ asr_model: m.id }, { asr_model: m.id })}
                  status={statusOf('asr', m.id)}
                  job={jobFor(models, 'asr', m.id)}
                  onDownload={() => void download('asr', m.id, statusOf('asr', m.id)?.state === 'corrupt')}
                  onCancel={(id) => void cancel(id)}
                />
              ))}
              <Hint>换档后，下一段录音会用新模型；当前录音的转写结果不受影响。未下载的档位可以先下载，下完再选。</Hint>
            </Section>

            <Section title="用字风格">
              <div style={{ display: 'flex', gap: 8 }}>
                {(
                  [
                    {
                      id: 'simplified',
                      label: '简体中文',
                      hint: '中国大陆用字，默认',
                    },
                    {
                      id: 'traditional',
                      label: '繁体中文',
                      hint: '港澳台用字；简体稿会转成繁体',
                    },
                  ] as const
                ).map((opt) => {
                  const active = (payload.settings.zh_style ?? 'simplified') === opt.id
                  return (
                    <button
                      key={opt.id}
                      onClick={() =>
                        void patch(
                          { zh_style: opt.id },
                          { zh_style: opt.id },
                        )
                      }
                      style={{
                        flex: 1,
                        textAlign: 'left',
                        padding: '10px 12px',
                        borderRadius: 8,
                        // 选中态：浅染底 + 主色描边 + 主色文字。不整块填饱和色。
                        border: `1px solid ${active ? 'var(--primary)' : 'var(--line)'}`,
                        background: active ? 'var(--primary-soft)' : 'var(--surface)',
                        cursor: 'pointer',
                        display: 'flex',
                        flexDirection: 'column',
                        gap: 4,
                        transition: 'background 200ms, border-color 200ms',
                      }}
                    >
                      <span style={{ fontSize: 12, fontWeight: 600, color: active ? 'var(--primary-text)' : 'var(--text)' }}>
                        {opt.label}
                        {active && ' ✓'}
                      </span>
                      <span style={{ fontSize: 11, color: 'var(--text-muted)', lineHeight: 1.5 }}>
                        {opt.hint}
                      </span>
                    </button>
                  )
                })}
              </div>
              <Hint>
                双向转换：选简体时，繁体稿会转成简体；选繁体时，简体稿会转成繁体。
                语音识别有时会把中文输出成繁体（Whisper 尤其明显，它训练语料里繁体很多），
                所以这个开关不是可选项，是必需品。
                <br />
                只改字形与用词（「網路」→「网络」、「头发」→「頭髮」），
                <strong>不翻译成英文</strong>——翻译是另一回事，不属于这里。
                说话人、时间轴都不受影响；只影响之后的转写，已完成的录音不会变。
              </Hint>
            </Section>

            <Section title="转写完成后自动整理">
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <label style={{ display: 'flex', alignItems: 'flex-start', gap: 8, cursor: 'pointer', fontSize: 13 }}>
                  <input
                    type="checkbox"
                    checked={payload.settings.auto_resegment !== false}
                    onChange={(e) => void patch({ auto_resegment: e.target.checked }, { auto_resegment: e.target.checked })}
                    style={{ marginTop: 2 }}
                  />
                  <span>
                    <strong>自动合并断句（AI 整理断句同一引擎）</strong>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                      转写和说话人识别后自动把碎片并成完整句，每批合并结果立刻替换正文并标「已合并」（鼠标悬停看原句），单独存一个版本，可随时在版本历史恢复。
                    </div>
                  </span>
                </label>
                <label style={{ display: 'flex', alignItems: 'flex-start', gap: 8, cursor: 'pointer', fontSize: 13 }}>
                  <input
                    type="checkbox"
                    checked={payload.settings.auto_polish !== false}
                    onChange={(e) => void patch({ auto_polish: e.target.checked }, { auto_polish: e.target.checked })}
                    style={{ marginTop: 2 }}
                  />
                  <span>
                    <strong>自动纠错（听错字直接改进正文，并标出存疑句）</strong>
                    <div style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 2 }}>
                      确定的听错字在后台过安全守卫后直接写进正文并标「已纠」（悬停看原文）；拿不准的术语不改字、标黄「存疑」并写明怀疑点。改前原稿和改后版本都保留在版本历史，可一键恢复。
                    </div>
                  </span>
                </label>
              </div>
            </Section>

            <Section title="AI 模型（语义纠错 / 智能脱敏）">
              {payload.options.llm.map((m) => (
                <ModelRow
                  key={m.id}
                  option={m}
                  checked={payload.settings.llm_model === m.id}
                  onSelect={() => void patch({ llm_model: m.id }, { llm_model: m.id })}
                  status={statusOf('llm', m.id)}
                  job={jobFor(models, 'llm', m.id)}
                  onDownload={() => void download('llm', m.id, statusOf('llm', m.id)?.state === 'corrupt')}
                  onCancel={(id) => void cancel(id)}
                />
              ))}
              <Hint>
                先在这里下载选定模型（约 1–5GB），之后全程离线运行；未下载时点击「AI 纠错 / AI 整理断句」也会自动开始后台下载。
                {models && !models.runtime.llm && ' 当前 AI 运行时未安装，下载完成后仍需运行启动器安装组件。'}
              </Hint>
            </Section>

            <Section title="组件安装（补充下载）">
              {componentError && <div style={{ fontSize: 12, color: 'var(--danger)' }}>{componentError}</div>}

              <div style={{ border: '1px solid var(--line)', borderRadius: 8, padding: '10px 12px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <span style={{ fontSize: 13, fontWeight: 600 }}>PDF 转换组件（MinerU）</span>
                  {mineru?.available && (
                    <span style={{ fontSize: 11, color: 'var(--success)', background: 'var(--success-line)', borderRadius: 4, padding: '1px 6px' }}>
                      已安装{mineru.version ? ` v${mineru.version}` : ''}
                    </span>
                  )}
                  {mineru?.install.running && (
                    <span style={{ fontSize: 11, color: 'var(--warning)', background: 'var(--warning-soft)', borderRadius: 4, padding: '1px 6px' }}>
                      安装中 {mineru.install.progress}%
                    </span>
                  )}
                  {mineru && !mineru.available && !mineru.install.running && (
                    <span style={{
                      fontSize: 11, borderRadius: 4, padding: '1px 6px',
                      color: mineru.install.status === 'failed' ? 'var(--danger)' : mineru.install.status === 'interrupted' ? 'var(--warning)' : 'var(--text-muted)',
                      background: mineru.install.status === 'failed' ? 'var(--danger-soft)' : mineru.install.status === 'interrupted' ? 'var(--warning-soft)' : 'var(--info-soft)',
                    }}>
                      {mineru.install.status === 'failed' ? '安装失败'
                        : mineru.install.status === 'interrupted' ? '已中断 · 可续传'
                          : mineru.install.status === 'cancelled' ? '已停止 · 可续传'
                            : '未安装'}
                    </span>
                  )}
                  {/* 与 AI 模型行一致：右侧常驻一个动作按钮（安装 / 重新安装） */}
                  <span style={{ flex: 1 }} />
                  {mineru?.available && (
                    <button onClick={() => installMineru(true, true)} style={{ fontSize: 11, padding: '2px 8px' }}>
                      重新安装
                    </button>
                  )}
                </div>
                {mineru && (
                  <div style={{ fontSize: 12, color: 'var(--text-secondary)' }}>
                    设备 {mineru.device} · 内存 {mineru.ram_gb}GB · 磁盘剩余 {mineru.disk_free_gb}GB · 建议档位 {mineru.profile_suggestion}
                  </div>
                )}
                {mineru?.install.running && (
                  <>
                    <div style={{ height: 4, background: 'var(--surface-sunken)', borderRadius: 2 }}>
                      <div style={{ width: `${Math.max(4, mineru.install.progress)}%`, height: 4, background: 'var(--primary)', borderRadius: 2, transition: 'width .3s' }} />
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span style={{ flex: 1, fontSize: 11, color: 'var(--text-muted)' }}>{mineru.install.message || '准备中…'}</span>
                      <button onClick={() => cancelMineru(false)} style={{ fontSize: 11, padding: '2px 8px', color: 'var(--danger)' }}>停止（保留进度）</button>
                    </div>
                  </>
                )}
                {mineru?.available && (
                  <div style={{ fontSize: 11, color: 'var(--success)', lineHeight: 1.7 }}>
                    安装完成{mineru.install.finished_at ? ` · ${mineru.install.finished_at.replace('T', ' ').slice(0, 16)}` : ''} · 模型 {((mineru.install.models_bytes || 0) / 1024 ** 2).toFixed(0)}MB
                    <span style={{ color: 'var(--text-muted)' }}>　{mineru.timing_note}</span>
                  </div>
                )}
                {mineru && !mineru.available && !mineru.install.running && (
                  <>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      <button onClick={() => installMineru(mineru.install.resumable)} style={{ fontSize: 12, padding: '4px 10px', background: 'var(--primary)', color: 'var(--surface)', border: 'none', borderRadius: 6 }}>
                        {mineru.install.resumable
                          ? '继续安装（断点续传）'
                          : mineru.install.status === 'failed'
                            ? '重试安装'
                            : `安装（约 ${mineru.disk_required_gb}GB）`}
                      </button>
                      {mineru.install.resumable && (
                        <button onClick={() => cancelMineru(true)} style={{ fontSize: 11, padding: '3px 8px' }}>
                          取消并清除进度
                        </button>
                      )}
                      <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>PDF 入库必需；docx / md / txt 不需要它。</span>
                    </div>
                    {mineru.install.done_stages.length > 0 && (
                      <div style={{ fontSize: 11, color: 'var(--text-secondary)' }}>
                        已完成：{mineru.install.done_stages.join('、')}
                        {mineru.install.models_bytes > 0 && ` · 模型已下 ${(mineru.install.models_bytes / 1024 ** 2).toFixed(0)}MB`}
                      </div>
                    )}
                    {(mineru.install.status === 'failed' || mineru.install.status === 'interrupted') && (
                      <div style={{ fontSize: 11, color: mineru.install.status === 'failed' ? 'var(--danger)' : 'var(--warning)', lineHeight: 1.6 }}>
                        {mineru.install.error || mineru.install.message}
                      </div>
                    )}
                  </>
                )}
              </div>

              <div style={{ border: '1px solid var(--line)', borderRadius: 8, padding: '10px 12px', display: 'flex', flexDirection: 'column', gap: 6 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span style={{ fontSize: 13, fontWeight: 600, flex: 1 }}>向量模型（知识库检索）</span>
                  {embed && <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>同时最多装 {embed.max_loaded} 个</span>}
                </div>
                {embedError && (
                  <div style={{ fontSize: 11, color: 'var(--danger)', lineHeight: 1.6 }}>
                    读取向量模型状态失败：{embedError}
                    <button onClick={() => void refreshComponents()} style={{ marginLeft: 8, fontSize: 11, padding: '1px 8px' }}>
                      重试
                    </button>
                  </div>
                )}
                {!embed && !embedError && <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>正在读取状态…</div>}
                {embed?.models.map((m) => {
                  const job = jobFor(models, 'embed', m.key)
                  const running = job?.status === 'running'
                  const failed = job?.status === 'error'
                  const stopped = job?.status === 'cancelled'
                  const ready = m.ready || job?.status === 'done'
                  return (
                    <div key={m.key} style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        <span style={{ flex: 1, fontSize: 12 }}>{m.label}</span>
                        <span style={{
                          fontSize: 11, borderRadius: 4, padding: '1px 6px',
                          color: ready ? 'var(--success)' : running ? 'var(--warning)' : failed ? 'var(--danger)' : 'var(--text-muted)',
                          background: ready ? 'var(--success-line)' : running ? 'var(--warning-soft)' : failed ? 'var(--danger-soft)' : 'var(--info-soft)',
                        }}>
                          {ready ? '已下载'
                            : running ? `下载中 ${job?.progress ?? 0}%`
                              : failed ? '下载失败'
                                : stopped ? '已停止 · 可续传' : '未下载'}
                        </span>
                        {running && job ? (
                          <button onClick={() => void cancel(job.id)} style={{ fontSize: 11, padding: '2px 8px', color: 'var(--danger)' }}>
                            停止
                          </button>
                        ) : !ready ? (
                          <button
                            onClick={() => { setComponentError(''); void download('embed', m.key) }}
                            style={{ fontSize: 11, padding: '2px 8px' }}
                          >
                            {failed ? '重试' : stopped ? '继续下载' : '下载（约 420MB）'}
                          </button>
                        ) : (
                          <button
                            onClick={() => { setComponentError(''); void download('embed', m.key, true) }}
                            title="删掉现有文件重新下载（模型损坏或运行报错时用）"
                            style={{ fontSize: 11, padding: '2px 8px' }}
                          >
                            重新下载
                          </button>
                        )}
                      </div>
                      {running && (
                        <>
                          <div style={{ height: 4, background: 'var(--surface-sunken)', borderRadius: 2 }}>
                            <div style={{
                              width: `${Math.max(4, job?.progress ?? 4)}%`, height: 4,
                              background: 'var(--primary)', borderRadius: 2, transition: 'width .3s',
                            }} />
                          </div>
                          <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>{job?.message || '准备下载…'}</div>
                        </>
                      )}
                      {failed && job?.error && (
                        <div style={{ fontSize: 11, color: 'var(--danger)', lineHeight: 1.6 }}>{job.error}</div>
                      )}
                    </div>
                  )
                })}
                <Hint>向量模型没下载时知识库仍可用 BM25 词法检索，只是召回弱一些；下载后再「建向量索引」。</Hint>
                {models && !models.runtime.llm && (
                  <div style={{ fontSize: 11, color: 'var(--warning)', lineHeight: 1.7 }}>
                    本地 AI 运行时（llama-cpp-python）未安装：向量模型可以下载，但建索引前需要重新运行一次启动器安装组件。
                  </div>
                )}
              </div>

              <Hint>所有补充组件都集中在这里安装；知识库页只显示状态，不再单独提供安装按钮。</Hint>
            </Section>
          </>
        )}
      </div>
    </div>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div style={{ marginTop: 22, display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div style={{ fontSize: 13, fontWeight: 600, color: 'var(--text)' }}>{title}</div>
      {children}
    </div>
  )
}

function Hint({ children }: { children: ReactNode }) {
  return <p style={{ margin: 0, fontSize: 11, color: 'var(--text-muted)', lineHeight: 1.7 }}>{children}</p>
}

/**
 * 一条模型卡片。
 *
 * 为什么要重写：原来是一行文字（标签 + 状态 + 下载按钮），用户看不出
 * 「这个模型准不准、快不快、我的电脑跑不跑得动」——只能读文字描述，
 * 而「约 1.5–2 倍实时」和「约 6–8 倍实时」放在一起根本没法比较。
 *
 * 现在改成卡片：左边是名字 + 语言标签 + 两条对比条（准确率 / 速度），
 * 右边是状态与下载按钮。分数来自后端实测（见 transcriber.ASR_MODELS 注释），
 * 只用于相对比较，不是绝对百分比。
 */
function ModelRow({
  option,
  checked,
  onSelect,
  status,
  job,
  onDownload,
  onCancel,
}: {
  option: ModelOption
  checked: boolean
  onSelect: () => void
  status?: ModelStatus
  job?: ModelJob
  onDownload: () => void
  onCancel?: (jobId: string) => void
}) {
  const running = job?.status === 'running'
  const failed = job?.status === 'error'
  const stopped = job?.status === 'cancelled'
  // models 还没拉回来时，status 是 undefined。这时**不能**默认当成 absent——
  // 首次进设置页会先闪一片「未下载」，几百毫秒后才跳成「已下载」，
  // 用户会以为模型没下好、去点下载。加载中就该显示加载中。
  const loading = status === undefined && !job
  // 以磁盘校验结果为准：下载任务说 done 但文件不完整时，不能显示「已下载」。
  const state: ModelState = status?.state ?? (job?.status === 'done' ? 'ready' : 'absent')
  const ready = state === 'ready'
  const corrupt = state === 'corrupt'
  const partial = state === 'partial'
  const lastError = status?.last_error || job?.error || ''
  const manual = status?.manual
  const showManual = Boolean(manual?.importable) && !ready && !running
  const [importing, setImporting] = useState(false)
  const [importMsg, setImportMsg] = useState('')
  const [importErr, setImportErr] = useState('')
  const fileRef = useRef<HTMLInputElement | null>(null)

  // 状态标签的优先级：磁盘校验结果 > 下载任务的历史状态。
  // 曾经出现过「已下载」和「下载失败」同时显示：任务因代码 bug 报 error，
  // 但文件其实是完整的（state=ready）。任务状态是历史，磁盘才是事实——
  // 让人看着「下载失败」去重下 4.7GB 却永远修不好，是这套 UI 最坏的一种状态。
  // 所以只要 ready 就显示已下载；只有真的没就绪时才轮到失败/未下完这些词。
  const stateLabel = loading
    ? '读取中…'
    : ready
      ? '已下载'
      : running
      ? `下载中 ${job?.progress ?? 0}%`
      : failed
        ? '下载失败'
        : stopped
          ? '已停止'
          : corrupt
            ? '文件损坏'
            : partial
              ? '未下完'
              : '未下载'
  const stateTone = loading
    ? { fg: 'var(--text-muted)', bg: 'var(--surface-sunken)' }
    : ready
    ? { fg: 'var(--success)', bg: 'var(--success-line)' }
    : running || partial || stopped
      ? { fg: 'var(--warning)', bg: 'var(--warning-soft)' }
      : failed || corrupt
        ? { fg: 'var(--danger)', bg: 'var(--danger-soft)' }
        : { fg: 'var(--text-muted)', bg: 'var(--info-soft)' }

  // 有分数才画条；旧后端没这些字段就不画，不编数字
  const hasBars = typeof option.accuracy === 'number' && typeof option.speed_score === 'number'

  return (
    <div
      style={{
        padding: '12px 14px',
        borderRadius: 10,
        // 选中态用「浅染底 + 主色描边 + 左侧色条」，不用整块饱和色。
        // 整块填满饱和色会把卡片里的文字、对比条全压掉（文字得反白才看得清），
        // 而且一屏里同时出现两三个饱和块会互相抢注意力——主色只该给唯一的主动作。
        border: `1px solid ${checked ? 'var(--primary-line)' : 'var(--line)'}`,
        borderLeft: `3px solid ${checked ? 'var(--primary)' : 'transparent'}`,
        background: checked ? 'var(--primary-soft)' : 'var(--surface)',
        display: 'flex',
        gap: 12,
        alignItems: 'stretch',
        transition: 'background 200ms, border-color 200ms',
      }}
    >
      <div style={{ flex: 1, minWidth: 0 }}>
        {/* 第一行：名字 + 语言标签 */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span style={{ fontSize: 14, fontWeight: 600, color: 'var(--text)' }}>{option.label}</span>
          {(option.languages ?? []).map((lang) => (
            <span
              key={lang}
              style={{
                fontSize: 10,
                color: 'var(--text-secondary)',
                background: 'var(--info-soft)',
                borderRadius: 3,
                padding: '1px 5px',
                lineHeight: 1.6,
              }}
            >
              {lang}
            </span>
          ))}
        </div>

        {/* 第二行：两条对比条 */}
        {hasBars && (
          <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 5, maxWidth: 300 }}>
            <Bar label="准确率" value={option.accuracy as number} tone="var(--primary)" />
            <Bar label="速度" value={option.speed_score as number} tone="var(--success)" />
          </div>
        )}

        {/* 第三行：配置要求 + 说明 */}
        <div style={{ marginTop: 8, display: 'flex', gap: 10, flexWrap: 'wrap', alignItems: 'center' }}>
          <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
            配置要求：{option.ram_gb ? `约 ${option.ram_gb}GB 内存` : option.min_ram}
          </span>
          <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>{option.speed}</span>
        </div>
        {option.note && (
          <div style={{ marginTop: 4, fontSize: 11, color: 'var(--text-muted)', lineHeight: 1.6 }}>
            {option.note}
          </div>
        )}

        {lastError && !ready && !running && (
          <div style={{ marginTop: 6, fontSize: 11, color: 'var(--danger)' }}>上次失败：{lastError}</div>
        )}

        {showManual && manual && (
          <div
            style={{
              marginTop: 8,
              padding: '8px 10px',
              borderRadius: 6,
              background: 'var(--surface-hover)',
              border: '1px solid var(--info-soft)',
            }}
          >
            <div style={{ fontSize: 11, color: 'var(--text-secondary)', lineHeight: 1.7 }}>{manual.hint}</div>
            <div style={{ marginTop: 6, display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {manual.pages.map((p) => (
                <a
                  key={p.url}
                  href={p.url}
                  target="_blank"
                  rel="noreferrer"
                  style={{
                    fontSize: 11,
                    padding: '3px 8px',
                    borderRadius: 4,
                    border: '1px solid var(--info-line)',
                    background: 'var(--surface)',
                    color: 'var(--primary)',
                    textDecoration: 'none',
                  }}
                  title={`打开即可下载：${p.files.join('、')}`}
                >
                  {p.label} ↗
                </a>
              ))}
            </div>
            <div style={{ marginTop: 6, fontSize: 11, color: 'var(--text-muted)' }}>
              需要下载：
              {manual.files.map((f, i) => (
                <span key={f.name}>
                  {i > 0 && '、'}
                  <code style={{ fontSize: 11 }}>{f.name}</code>
                  <span style={{ color: 'var(--line-strong)' }}>（{(f.size / 1e6).toFixed(0)}MB）</span>
                </span>
              ))}
            </div>
            <div style={{ marginTop: 8, display: 'flex', alignItems: 'center', gap: 8 }}>
              <button
                onClick={() => fileRef.current?.click()}
                disabled={importing}
                style={{
                  fontSize: 11,
                  padding: '4px 10px',
                  borderRadius: 4,
                  border: '1px solid var(--primary)',
                  background: importing ? 'var(--info-soft)' : 'var(--surface)',
                  color: importing ? 'var(--text-muted)' : 'var(--primary)',
                  cursor: importing ? 'default' : 'pointer',
                }}
              >
                {importing ? '导入中…' : '导入已下载的文件'}
              </button>
              <input
                ref={fileRef}
                type="file"
                accept=".onnx,.txt,.bz2,.tbz2"
                multiple
                style={{ display: 'none' }}
                onChange={async (e) => {
                  const files = Array.from(e.target.files || [])
                  if (!files.length) return
                  setImporting(true)
                  setImportMsg('')
                  setImportErr('')
                  try {
                    const msgs: string[] = []
                    for (const f of files) {
                      msgs.push(await api.importModelFile('asr', 'sensevoice-small', f))
                    }
                    setImportMsg(msgs.join('；'))
                  } catch (err) {
                    setImportErr(err instanceof Error ? err.message : String(err))
                  } finally {
                    setImporting(false)
                    if (fileRef.current) fileRef.current.value = ''
                  }
                }}
              />
            </div>
            {importMsg && <div style={{ marginTop: 6, fontSize: 11, color: 'var(--success)' }}>{importMsg}</div>}
            {importErr && <div style={{ marginTop: 6, fontSize: 11, color: 'var(--danger)' }}>{importErr}</div>}
          </div>
        )}
      </div>

      {/* 右侧：状态 + 操作 */}
      <div
        style={{
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'flex-end',
          gap: 6,
          flexShrink: 0,
          justifyContent: 'space-between',
        }}
      >
        <span
          style={{
            fontSize: 11,
            color: stateTone.fg,
            background: stateTone.bg,
            borderRadius: 4,
            padding: '2px 7px',
            whiteSpace: 'nowrap',
          }}
        >
          {stateLabel}
        </span>
        {!option.available && (
          <span style={{ fontSize: 10, color: 'var(--warning)', background: 'var(--warning-soft)', borderRadius: 4, padding: '2px 6px' }}>
            运行时未装
          </span>
        )}
        {checked && (
          <span style={{ fontSize: 11, color: 'var(--primary)', fontWeight: 600, whiteSpace: 'nowrap' }}>
            ✓ 使用中
          </span>
        )}
        <div style={{ display: 'flex', gap: 6, marginTop: 'auto' }}>
          {running && onCancel && job && (
            <button
              onClick={() => onCancel(job.id)}
              title="停止下载"
              aria-label="停止下载"
              style={{ ...ICON_BTN, width: 28, height: 26, color: 'var(--danger)', border: '1px solid var(--danger)' }}
            >
              <StopIcon size={12} />
            </button>
          )}
          {!ready && !running && !loading && (
            <button
              onClick={onDownload}
              title={
                corrupt
                  ? '文件损坏，重新下载'
                  : failed
                    ? '重试下载'
                    : partial || stopped
                      ? '继续下载（断点续传）'
                      : '下载模型'
              }
              style={{
                fontSize: 11,
                padding: '5px 12px',
                borderRadius: 6,
                border: '1px solid var(--primary)',
                background: 'var(--primary)',
                color: 'var(--surface)',
                cursor: 'pointer',
                display: 'flex',
                alignItems: 'center',
                gap: 5,
              }}
            >
              {failed || corrupt ? <RefreshIcon size={11} /> : <DownloadIcon size={11} />}
              {failed || corrupt ? '重试' : partial || stopped ? '续传' : '下载'}
            </button>
          )}
          {ready && !checked && option.available && !loading && (
            <button
              onClick={onSelect}
              style={{
                fontSize: 11,
                padding: '5px 12px',
                borderRadius: 6,
                border: '1px solid var(--primary)',
                background: 'var(--surface)',
                color: 'var(--primary)',
                cursor: 'pointer',
              }}
            >
              选用
            </button>
          )}
        </div>
      </div>
    </div>
  )
}

/** 一条对比条：label + 底槽 + 填充。数值 0–100，只用于相对比较。 */
function Bar({ label, value, tone }: { label: string; value: number; tone: string }) {
  const pct = Math.max(0, Math.min(100, value))
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
      <span style={{ fontSize: 10, color: 'var(--text-muted)', width: 36, flexShrink: 0 }}>{label}</span>
      <div
        style={{
          flex: 1,
          height: 5,
          borderRadius: 3,
          background: 'var(--surface-sunken)',
          overflow: 'hidden',
        }}
      >
        <div
          style={{
            width: `${pct}%`,
            height: '100%',
            borderRadius: 3,
            background: tone,
            opacity: 0.85,
          }}
        />
      </div>
    </div>
  )
}
