import { useCallback, useEffect, useRef, useState } from 'react'
import * as api from './api'
import BootstrapGuide from './BootstrapGuide'
import CollabPanel from './CollabPanel'
import KnowledgePage from './KnowledgePage'
import LiveRecorder from './LiveRecorder'
import ModelSetup from './ModelSetup'
import SettingsPanel from './SettingsPanel'
import UpdateScreen, { type UpdatePhase } from './UpdateScreen'
import PreflightPanel from './PreflightPanel'
import { jobFor, useModels } from './useModels'
import { BOOTSTRAP_FILES, BUNDLE_VERSION } from './bootstrapFiles'
import CodingPanel from './coding/CodingPanel'
import AnalysisPanel from './coding/AnalysisPanel'
import { CodingContext, useCodingSession, useOptionalCoding } from './coding/CodingContext'
import { TranscriptAudio, TranscriptList } from './TranscriptBody'
import { useSentencePlayer } from './useSentencePlayer'
import SentenceLine from './SentenceLine'
import PolishCompare from './PolishCompare'
import SpeakerPanel from './SpeakerPanel'
import MergeCompare from './MergeCompare'
import type { MergeGroup } from './MergeCompare'
import TranscriptImport from './TranscriptImport'
import DropZone, { extOf, isAcceptableFile } from './DropZone'
import { selectionRangeById, renderRedactedText } from './redaction'
import './coding/coding.css'
import {
  ICON_BTN,
  EditIcon,
  GearIcon,
  HistoryIcon,
  MicIcon,
  DocIcon,
  PlusIcon,
  ShareIcon,
  TrashIcon,
  UploadIcon,
} from './icons'
import type {
  CollabGroupSummary,
  Project,
  Recording,
  RecordingDetail,
  PolishSuggestion,
  RedactionCategory,
  RedactionMark,
  RedactionSuggestion,
  ResegmentResult,
  Sentence,
  Version,
  VersionDetail,
  VersionSummary,
} from './types'
import {
  applyUpdate,
  backendOutdated,
  bundleApplied,
  ensureWritePermission,
  isOutdated,
  loadDirHandle,
  markBundleApplied,
  pickDirectory,
  saveDirHandle,
} from './updater'

type UpdateState = 'idle' | UpdatePhase

async function waitForBackend(timeoutMs: number): Promise<boolean> {
  const deadline = Date.now() + timeoutMs
  let streak = 0
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1000))
    if (await api.fetchHealth()) {
      // 连续两次成功才算真的起来了：进程刚拉起时端口可能已经能连上，
      // 但请求处理还没就绪，探一次就放行会让紧接着的 fetchVersion 失败。
      streak += 1
      if (streak >= 2) return true
    } else {
      streak = 0
    }
  }
  return false
}

function statusLabel(status: string): string {
  switch (status) {
    case 'pending':
      return '待转写'
    case 'loading':
      return '准备中'
    case 'transcribing':
      return '转写中'
    case 'postprocessing':
      return '整理中'
    case 'stopped':
      return '已停止'
    case 'done':
      return '已完成'
    case 'error':
      return '转写失败'
    default:
      return status
  }
}

/** 状态只用颜色说话：黄=待转写 / 蓝=转写中 / 红=失败 / 绿=完成。文字只在 hover 的 title 里。 */
function statusColor(status: string): string {
  switch (status) {
    case 'pending': return 'var(--warning)'
    case 'loading': return 'var(--text-muted)'
    case 'transcribing': return 'var(--primary)'
    case 'postprocessing': return 'var(--primary)'
    case 'stopped': return 'var(--warning)'
    case 'done': return 'var(--success)'
    case 'error': return 'var(--danger)'
    default: return 'var(--line-strong)'
  }
}

export default function App() {
  const [health, setHealth] = useState<'checking' | 'ok' | 'down'>('checking')
  // 全局后台任务概览：跨页面实时看到所有录音正在后台跑的纠错、断句与转写，点击可跳回对应任务面板
  const [bgOverview, setBgOverview] = useState<api.AiJobsOverview>({ ai_jobs: [], transcribes: [] })
  const [bgOpen, setBgOpen] = useState(false)

  useEffect(() => {
    let alive = true
    async function pollBg() {
      try {
        const ov = await api.fetchAiJobsOverview()
        if (alive) setBgOverview(ov)
      } catch {
        // 后端未重启更新或暂时未连接时静默跳过，不打断主界面
      }
    }
    void pollBg()
    const timer = setInterval(() => void pollBg(), 2000)
    return () => { alive = false; clearInterval(timer) }
  }, [])

  function jumpToBackgroundTask(pid: string, rid: string, kind?: string) {
    setBgOpen(false)
    setWorkspaceMode('transcript')
    const openPanel = () => {
      if (kind === 'redact') window.dispatchEvent(new CustomEvent('lw:open-redact-panel'))
    }
    if (pid === projectId) {
      setRecordingId(rid)
      window.setTimeout(openPanel, 60)
    } else {
      setProjectId(pid)
      window.setTimeout(() => { setRecordingId(rid) }, 150)
      window.setTimeout(openPanel, 450)
    }
  }

  const [diag, setDiag] = useState<api.DiagSnapshot | null>(null)
  const [diagOpen, setDiagOpen] = useState(false)
  const [projects, setProjects] = useState<Project[]>([])
  const [projectId, setProjectId] = useState<string | null>(null)
  const [recordings, setRecordings] = useState<Recording[]>([])
  const [recordingId, setRecordingId] = useState<string | null>(null)
  const [detail, setDetail] = useState<RecordingDetail | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [upd, setUpd] = useState<UpdateState>('idle')
  const [updText, setUpdText] = useState('')
  const [updProgress, setUpdProgress] = useState<{ done: number; total: number }>()
  const [updDismissed, setUpdDismissed] = useState(false)
  // 仅前端更新：只提示刷新页面，不写本地文件、不重启后端（用户明确要求）。
  const [needRefresh, setNeedRefresh] = useState(false)
  // 在线版本是否同时包含本地程序（后端）改动：决定刷新提示是「刷新即可」还是「刷新后再更新并重启」。
  const [refreshHasBackend, setRefreshHasBackend] = useState(false)
  // 本地程序比页面新（缓存旧页面 / 版本回退）时的警告文案。
  const [rollbackWarn, setRollbackWarn] = useState('')
  // 运行中后端的版本号（不是页面内置的）。用户看不到版本就无法判断
  // 「更新到底生效了没有」——之前排查问题只能靠猜，所以必须显示出来。
  const [runningVer, setRunningVer] = useState<Version | null>(null)
  const [guideOpen, setGuideOpen] = useState(false)
  // 共享任务不是弹层里的“小入口”：它和「我的录音」并列，是同一层级的常驻工作区。
  const [view, setView] = useState<'workspace' | 'collab' | 'knowledge'>('workspace')
  // 共享任务顶栏的协作/审批切换（与工作空间、模式同在顶栏）
  const [collabView, setCollabView] = useState<'collab' | 'approve'>('collab')
  // 选中录音后的四个工作状态：转写 / 编码 / 分析 / 对比。
  // 编码、分析、对比读取同一条录音的音频与转写稿，不复制正文。
  const [workspaceMode, setWorkspaceMode] = useState<'transcript' | 'coding' | 'analysis' | 'compare'>('transcript')
  // 项目区：true=列出所有项目（选项目用）；false=折叠到当前项目，直接显示其材料。
  const [projectsExpanded, setProjectsExpanded] = useState(true)
  // 左栏“条目”区：展开列全部条目，折叠只留当前条目。与项目区各自独立。
  const [entriesExpanded, setEntriesExpanded] = useState(true)
  // 左栏材料的“分享”：把一条录音加入某个协作组（复用已有的 addGroupMaterial）。
  const [shareTarget, setShareTarget] = useState<Recording | null>(null)
  const [shareGroups, setShareGroups] = useState<CollabGroupSummary[]>([])
  const [shareBusy, setShareBusy] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [liveOpen, setLiveOpen] = useState(false)
  const [importOpen, setImportOpen] = useState(false)
  const [importing, setImporting] = useState(false)
  const [restarting, setRestarting] = useState(false)
  const [detailNonce, setDetailNonce] = useState(0)
  const [modelSetupDone, setModelSetupDone] = useState(() => {
    try {
      return localStorage.getItem('lw_model_setup_done_v1') === '1'
    } catch {
      return false
    }
  })
  const fileInputRef = useRef<HTMLInputElement>(null)

  // 启动：检查后端 + 版本 + 项目列表；后端离线时进入引导部署
  const boot = useCallback(async () => {
    const ok = await api.fetchHealth()
    setHealth(ok ? 'ok' : 'down')
    if (!ok) return
    try {
      const v = await api.fetchVersion()
      setRunningVer(v)
      setProjects(await api.listProjects())
      setError('')
      // 本地文件落后就提示写入：既包括后端代码（backend 段），也包括启动脚本 /
      // requirements / 说明等嵌入文件（frontend 段）。只用 backend 段判断会漏掉
      // 「只改了启动器、没改后端代码」的版本，用户永远收不到更新。
      const filesBehind = isOutdated(v) && !bundleApplied()
      const backendBehind = backendOutdated(v)
      setUpd((prev) =>
        filesBehind || backendBehind ? (prev === 'idle' ? 'available' : prev) : 'idle',
      )
      // 反向检查：本地程序比当前页面新 = 打开的是缓存旧页面，或版本被回退过。
      // 继续用旧界面操作新数据有风险，必须明确警告，不能装作没事。
      if (v.frontend > BUNDLE_VERSION.frontend || v.backend > BUNDLE_VERSION.backend) {
        // 文案要点：说清哪个是「你浏览器里的页面」、哪个是「本机程序」。
        // 原来写成「本地 / 页面」两套词，用户会以为「页面」指线上最新版，
        // 反过来以为我把云端回退了——其实是他浏览器里开着旧页面。
        setRollbackWarn(
          `你浏览器里打开的还是旧页面（页面 ${BUNDLE_VERSION.frontend}），` +
          `但本机程序已经是新版（${v.frontend}）。` +
          '按 F5 刷新一下就能对齐；刷新后点「更新」即可把本机程序也升到最新。',
        )
      } else {
        setRollbackWarn('')
      }
    } catch (e) {
      setError(String(e))
    }
  }, [])

  useEffect(() => {
    void boot()
  }, [boot])

  // 前端更新探测：no-store 拉取随每次部署生成的 version.json，和本页面编译时的版本比。
  // 线上前端版本更高 = 已部署新版但用户还开着旧页面 → 提示刷新（与后端版本无关）。
  useEffect(() => {
    let alive = true
    const check = async () => {
      try {
        const res = await fetch(`version.json?t=${Date.now()}`, { cache: 'no-store' })
        if (!res.ok) return
        const v = (await res.json()) as { frontend?: number; backend?: number }
        if (alive && typeof v.frontend === 'number' && v.frontend > BUNDLE_VERSION.frontend) {
          setNeedRefresh(true)
          // 部署包的 backend 段比本页内置的新 → 这次发布带了本地程序改动，刷新后仍需更新并重启。
          setRefreshHasBackend(typeof v.backend === 'number' && v.backend > BUNDLE_VERSION.backend)
        }
      } catch {
        // 探测失败就安静跳过，不打扰用户
      }
    }
    void check()
    const timer = setInterval(() => void check(), 60_000)
    return () => { alive = false; clearInterval(timer) }
  }, [])

  // 后端连通性监控（双向）。
  //
  // 之前这里只在 health === 'down' 时启动探测，但 health 只会由 boot() 设置，
  // 而 boot() 只在挂载时跑一次——于是后端中途挂掉（更新重启、崩溃、用户关窗口）
  // 页面根本不知道，health 永远停在 'ok'：
  //   · 顶部仍显示「已连接」，所有请求静默失败；
  //   · 那条 2 秒重连探测因为 health !== 'down' 永远不启动，也就永远连不回来；
  //   · 更新流程里 waitForBackend 等到后端起来、boot() 也跑了，
  //     但页面上的数据（项目/录音/详情）还是重启前的旧快照，看着像"没重连"。
  //
  // 现在改成：
  //   · down  → 每 2 秒重试，一连上就 boot() 重新拉全部数据；
  //   · ok    → 每 8 秒轻量探活，失败即切 down 并进入上面的快速重试。
  // 8 秒够快（用户感知不到延迟），又不至于让接口被白刷。
  useEffect(() => {
    if (health === 'checking') return
    let alive = true
    const period = health === 'down' ? 2000 : 8000
    const timer = setInterval(async () => {
      if (!alive) return
      const ok = await api.fetchHealth()
      if (!alive) return
      if (ok) {
        // 从离线恢复：重新拉项目/录音/版本，让页面回到真实状态
        if (health === 'down') void boot()
      } else if (health === 'ok') {
        setHealth('down')
      }
    }, period)
    return () => {
      alive = false
      clearInterval(timer)
    }
  }, [health, boot])

  // 组件健康检测：主页只测当前正在使用的组件；后端真实探测，前端轮询亮灯。
  // 检测中蓝色一亮一暗，完成后绿（可用）/红（不可用）。设置页的分组/全量检测
  // 也会写进同一份状态，关掉设置后顶栏检测点同步显示这些结果。
  useEffect(() => {
    if (health !== 'ok') return
    let alive = true
    void api.startDiagnostics('active').catch(() => undefined)
    const timer = window.setInterval(async () => {
      if (!alive) return
      try {
        const snap = await api.fetchDiagnostics()
        if (alive) setDiag(snap)
      } catch {
        // 后端短暂不可用时保留上次检测点，由上面的 health 监控接管
      }
    }, 700)
    return () => {
      alive = false
      clearInterval(timer)
    }
  }, [health])

  const refreshRecordings = useCallback(async (pid: string) => {
    try {
      setRecordings(await api.listRecordings(pid))
    } catch (e) {
      setError(String(e))
    }
  }, [])

  // 任务/录音改名：只改显示名，不动音频、转写和版本。
  const handleRenameRecording = useCallback(
    async (id: string, name: string) => {
      if (!projectId) return
      const trimmed = name.trim()
      if (!trimmed) return
      const snapshot = recordings
      setRecordings((prev) => prev.map((r) => (r.id === id ? { ...r, name: trimmed } : r)))
      setDetail((prev) =>
        prev && prev.recording.id === id
          ? { ...prev, recording: { ...prev.recording, name: trimmed } }
          : prev,
      )
      try {
        const updated = await api.renameRecording(projectId, id, trimmed)
        setRecordings((prev) => prev.map((r) => (r.id === id ? updated : r)))
        setDetail((prev) =>
          prev && prev.recording.id === id ? { ...prev, recording: updated } : prev,
        )
        setError('')
      } catch (e) {
        setRecordings(snapshot)
        setError(`改名失败：${String(e)}`)
      }
    },
    [projectId, recordings],
  )

  // 删除录音：音频、转写、版本、脱敏标记一起删，删前必须二次确认。
  const handleDeleteRecording = useCallback(
    async (id: string) => {
      if (!projectId) return
      const rec = recordings.find((r) => r.id === id)
      if (!window.confirm(`删除录音「${rec?.name || '未命名'}」？音频、转写和所有历史版本都会一起删除，无法恢复。`)) {
        return
      }
      try {
        await api.deleteRecording(projectId, id)
        setRecordings((prev) => prev.filter((r) => r.id !== id))
        if (recordingId === id) {
          setRecordingId(null)
          setDetail(null)
          setEntriesExpanded(true)
        }
        setError('')
      } catch (e) {
        setError(String(e))
      }
    },
    [projectId, recordings, recordingId],
  )

  // 分享条目：点材料行的分享图标 → 拉取我所在的协作组 → 选一个把这条录音加入。
  async function openShare(r: Recording) {
    setShareTarget(r)
    setShareGroups([])
    setError('')
    try {
      const data = await api.listGroups()
      setShareGroups(data.groups)
    } catch (e) {
      setError(`读取协作组失败：${String(e)}`)
    }
  }

  async function doShare(groupId: string) {
    if (!shareTarget || !projectId || shareBusy) return
    setShareBusy(true)
    setError('')
    try {
      await api.addGroupMaterial(groupId, projectId, shareTarget.id)
      const g = shareGroups.find((x) => x.id === groupId)
      setNotice(`已把「${shareTarget.name}」分享到协作组「${g?.name || groupId}」。`)
      setShareTarget(null)
    } catch (e) {
      setError(`分享失败：${String(e)}`)
    } finally {
      setShareBusy(false)
    }
  }

  // 删除项目：项目下所有录音、音频、转写与历史版本一起删除，删前必须二次确认。
  const handleDeleteProject = useCallback(
    async (id: string) => {
      const p = projects.find((x) => x.id === id)
      if (
        !window.confirm(
          `删除项目「${p?.name || '未命名'}」？项目下所有录音、音频、转写和所有历史版本都会一起删除，无法恢复。`,
        )
      ) {
        return
      }
      try {
        await api.deleteProject(id)
        setProjects((prev) => prev.filter((x) => x.id !== id))
        if (projectId === id) {
          setProjectId(null)
          setRecordings([])
          setRecordingId(null)
          setDetail(null)
          setProjectsExpanded(true)
        }
        setError('')
      } catch (e) {
        setError(String(e))
      }
    },
    [projects, projectId],
  )

  useEffect(() => {
    if (projectId) {
      refreshRecordings(projectId)
      setRecordingId(null)
      setDetail(null)
      setEntriesExpanded(true)
    }
  }, [projectId, refreshRecordings])

  // 轮询转写进度（长任务，例外允许进度反馈）
  useEffect(() => {
    if (!projectId || !recordingId) {
      setDetail(null)
      return
    }
    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | undefined
    async function poll() {
      try {
        const d = await api.fetchRecordingDetail(projectId!, recordingId!)
        if (cancelled) return
        setDetail(d)
        if (
          d.transcribe.status === 'pending' ||
          d.transcribe.status === 'loading' ||
          d.transcribe.status === 'transcribing' ||
          d.transcribe.status === 'postprocessing'
        ) {
          // 转写中每 0.5 秒取一次：后端每 3 句或 2 秒落盘，轮询跟上就能尽快看到新句子。
          timer = setTimeout(poll, 500)
        }
      } catch {
        // 轮询失败静默停止，避免抖动；用户可重新点选录音重新触发
      }
    }
    poll()
    return () => {
      cancelled = true
      if (timer) clearTimeout(timer)
    }
  }, [projectId, recordingId, detailNonce])

  // 写操作一律乐观更新 + 回滚（工程纪律三.3）：先立刻显示结果，失败再撤掉。
  // 不切到临时 id，否则会触发对不存在对象的 GET（404）而闪错误。
  async function onCreateProject(name: string) {
    const trimmed = name.trim()
    if (!trimmed) return
    const tempId = `tmp-${Date.now()}`
    const optimistic: Project = { id: tempId, name: trimmed, description: '', created_at: new Date().toISOString() }
    setProjects((prev) => [optimistic, ...prev])
    try {
      const p = await api.createProject(trimmed, '')
      setProjects((prev) => prev.map((x) => (x.id === tempId ? p : x)))
      setProjectId(p.id)
      setProjectsExpanded(false)
    } catch (e) {
      setProjects((prev) => prev.filter((x) => x.id !== tempId))
      setError(`新建项目失败：${String(e)}`)
    }
  }

  async function onUpload(file: File) {
    if (!projectId) return
    const tempId = `tmp-${Date.now()}`
    const optimistic: Recording = {
      id: tempId,
      project_id: projectId,
      name: file.name,
      audio_path: '',
      format: file.name.split('.').pop()?.toLowerCase() ?? '',
      duration_sec: 0,
      created_at: new Date().toISOString(),
      transcribe: { status: 'pending', progress: 0, error: '' },
    }
    setRecordings((prev) => [optimistic, ...prev])
    setError('')
    try {
      const rec = await api.uploadRecording(projectId, file)
      setRecordings((prev) => prev.map((x) => (x.id === tempId ? rec : x)))
      setRecordingId(rec.id)
      await refreshRecordings(projectId)
    } catch (e) {
      setRecordings((prev) => prev.filter((x) => x.id !== tempId))
      setError(`上传失败：${String(e)}`)
    } finally {
      if (fileInputRef.current) fileInputRef.current.value = ''
    }
  }

  // 拖拽上传：多个文件按顺序逐个上传（后端是单文件接口），
  // 音频走上传录音，txt/md 等文本走导入逐字稿。
  const onDropFiles = useCallback(
    async (files: File[]) => {
      if (!projectId) return
      for (const f of files) {
        const e = extOf(f.name)
        if (['txt', 'md', 'csv', 'srt', 'vtt'].includes(e)) {
          try {
            const text = await f.text()
            await onImportTranscript(f.name.replace(/\.[^.]+$/, ''), text)
          } catch (err) {
            setError(`导入「${f.name}」失败：${String(err)}`)
          }
          continue
        }
        if (!isAcceptableFile(f)) continue
        await onUpload(f)
      }
    },
    // onUpload / onImportTranscript 是每次渲染重建的函数，这里只依赖 projectId 即可
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [projectId],
  )

  function onLiveFinished(recordingId: string) {
    setLiveOpen(false)
    if (projectId) void refreshRecordings(projectId)
    setRecordingId(recordingId)
  }

  async function onImportTranscript(name: string, text: string) {
    if (!projectId) return
    setImporting(true)
    setError('')
    try {
      const res = await api.importTranscript(projectId, name, text)
      setImportOpen(false)
      setRecordingId(res.recording.id)
      setWorkspaceMode('transcript')
      await refreshRecordings(projectId)
    } catch (e) {
      setError(`导入逐字稿失败：${String(e).replace(/^Error:\s*/, '')}`)
    } finally {
      setImporting(false)
    }
  }

  async function onUpdate() {
    setUpd('updating')
    setUpdText('正在把新版本写入本地后端…')
    const total = BOOTSTRAP_FILES.filter((f) => !f.launcher).length
    setUpdProgress({ done: 0, total })
    try {
      // 让正在运行的后端把新文件写进它自己的 PROJECT_ROOT：无论用户从哪个文件夹的
      // start-windows.bat 启动，更新都落在后端实际运行的目录，不再依赖浏览器记住的
      // 目录句柄（换工作区后句柄与后端目录可能同名却是两个完全不同的文件夹）。
      const running = await api.fetchVersion().catch(() => null)
      const selfRes = await api.selfUpdateApi(
        BOOTSTRAP_FILES.map((f) => ({
          path: f.path,
          content: f.content,
          launcher: f.launcher,
          promote: f.promote,
        })),
      )
      let changed: number
      let launcherStale: string[]
      let writtenRoot = running?.root || ''
      if (selfRes) {
        changed = selfRes.written.length
        launcherStale = selfRes.launcherStale
        writtenRoot = selfRes.root
        setUpdProgress({ done: total, total })
      } else {
        // 旧版后端还没有 /api/self-update：回退到浏览器写文件，这是最后一次
        // 仍需用户选对文件夹的路径，更新成功后下次就能走上面的自更新接口。
        setUpdText('正在写入本地文件…（旧版后端，需要确认文件夹）')
        let dir = await loadDirHandle()
        if (!dir || !(await ensureWritePermission(dir))) {
          dir = await pickDirectory()
          await saveDirHandle(dir)
        }
        const res = await applyUpdate(dir, (done) =>
          setUpdProgress({ done, total }),
        )
        changed = res.changed
        launcherStale = res.launcherStale
        writtenRoot = dir.name
      }
      const launcherNote = launcherStale.length
        ? `启动器脚本有更新（${launcherStale.join('、')}），请回到引导页重新点一次「写入启动文件」覆盖它们。`
        : ''

      // 只有后端代码真的落后才重启本地进程：纯页面更新、只改了启动脚本/说明时
      // 不重启，避免每次发版都打断正在录音/转写的用户。
      const needRestart = running ? backendOutdated(running) : true

      if (!needRestart) {
        markBundleApplied()
        if (launcherStale.length) {
          setUpd('manual')
          setUpdText(`已更新 ${changed} 个文件，后端无需重启。${launcherNote}`)
        } else {
          setUpd('idle')
          setUpdText('')
        }
        return
      }

      const restarted = await api.restartBackend()
      if (!restarted) {
        setUpd('manual')
        setUpdText(
          `已更新 ${changed} 个文件。${launcherNote} ` +
          '请关闭启动窗口，再双击 start-windows.bat / start.sh（本次需手动重启，之后会自动重启）。',
        )
        return
      }

      setUpd('restarting')
      setUpdText(`已更新 ${changed} 个文件，正在重启后端…${launcherNote}`)
      setRestarting(true)
      const slowTimer = setTimeout(() => {
        setUpdText(`正在重启本地后端…如果这是首次下载语音模型（约 500MB），需要几分钟，请保持启动窗口开启。${launcherNote}`)
      }, 60000)
      const ok = await waitForBackend(8 * 60 * 1000)
      clearTimeout(slowTimer)
      setRestarting(false)
      if (!ok) {
        setUpd('manual')
        setUpdText('后端没有自动起来。请看启动窗口里的提示：如果它正在下载模型，请等下载完成后再刷新本页面；如果是报错，把窗口内容发给我们。')
        return
      }

      // 起来了还要确认「起来的是不是刚更新的那份代码」。
      const after = await api.fetchVersion().catch(() => null)
      if (after && (isOutdated(after) || backendOutdated(after))) {
        const picked = writtenRoot.split(/[\\/]/).filter(Boolean).pop() || writtenRoot
        const runningName = after.root ? after.root.split(/[\\/]/).filter(Boolean).pop() : ''
        setUpd('manual')
        setUpdText(
          `文件已写入「${picked || '本地后端目录'}」，但重启后的本地程序仍是旧版本（frontend ${after.frontend} / backend ${after.backend}）。` +
          (runningName && runningName !== picked
            ? `正在运行的程序在「${runningName}」文件夹。请关掉窗口，到「${runningName}」里双击启动器，或重新打开引导页写入到该文件夹。`
            : '请关闭启动窗口后重新双击启动器；若仍不更新，请打开引导页重新写入一次。'),
        )
        return
      }

      markBundleApplied()
      setUpd('idle')
      setUpdText('')
      // 重启后页面还拿着重启前的数据快照（项目、录音、当前详情）。
      // 不重新拉一遍的话，用户看到的还是旧列表，会以为"更新没生效/没连上"。
      // boot() 会重新拉 version + projects；详情由下面的 detailNonce 触发重取。
      setHealth('ok')
      setDetailNonce((n) => n + 1)
      await boot()
    } catch (e) {
      if (e instanceof DOMException && e.name === 'AbortError') {
        setUpd('available') // 用户取消选文件夹
        setUpdText('')
        return
      }
      if (e instanceof Error && e.message === 'unsupported') {
        setUpd('manual')
        setUpdText('当前浏览器不支持一键写入。请在引导页逐个下载文件覆盖，或换用 Chrome / Edge。')
        return
      }
      setUpd('error')
      setUpdText(String(e))
    }
  }

  // 后端没连上时整页只保留部署引导，不再渲染那排灰掉的顶栏按钮。
  // 初次使用本来就是「只有前端、没有后端」：用户需要的是明确的三步引导，
  // 而不是一堆点不动的工作台入口（看起来像软件坏了，或变成了另一个页面）。
  const diagItems = (diag?.items ?? []).filter((i) => i.status !== 'idle')
  const diagActive = diagItems.some((i) => i.status === 'checking')

  const showGuide = guideOpen || (health === 'down' && !restarting)
  if (showGuide) {
    const forcedGuide = health === 'down' && !restarting
    return (
      <BootstrapGuide
        onRetry={() => {
          setGuideOpen(false)
          void boot()
        }}
        // 后端真的没连上时没有「返回应用」可回，就不给关闭按钮。
        onClose={forcedGuide ? undefined : () => setGuideOpen(false)}
      />
    )
  }
  if (health === 'checking') {
    return (
      <div style={{ display: 'flex', height: '100vh', alignItems: 'center', justifyContent: 'center', color: 'var(--text-muted)', fontSize: 14, background: 'var(--info-soft)' }}>
        正在连接本地后端…
      </div>
    )
  }

  const blockingUpdate =
    upd === 'updating' ||
    upd === 'restarting' ||
    ((upd === 'available' || upd === 'manual' || upd === 'error') && !updDismissed)

  return (
    <div style={{ display: 'flex', flexDirection: 'column', height: '100vh', background: 'var(--info-soft)' }}>
      {/* 后台模型准备进度：中文面板 + 进度条，不阻塞操作，不让用户盯黑窗口 */}
      {health === 'ok' && <PreflightPanel />}
      {blockingUpdate && (
        <UpdateScreen
          phase={upd as UpdatePhase}
          text={updText}
          progress={updProgress}
          onUpdate={onUpdate}
          onLater={() => setUpdDismissed(true)}
          onOpenGuide={() => {
            setUpdDismissed(true)
            setGuideOpen(true)
          }}
        />
      )}

      {/* 用户选择「稍后」后，收起成一行的提示，不挡操作 */}
      {upd !== 'idle' && updDismissed && (upd === 'available' || upd === 'manual' || upd === 'error') && (
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 12,
            padding: '8px 24px',
            fontSize: 13,
            borderBottom: '1px solid var(--surface-sunken)',
            background: upd === 'error' ? 'var(--danger-soft)' : 'var(--warning)',
          }}
        >
          <span style={{ flex: 1, lineHeight: 1.6 }}>
            <strong>含本地程序更新：</strong>页面已是新版，本地程序还是旧版。更新后会重启本地后端（自动，通常十几秒；首次下载模型会更久），不会动你的录音。
          </span>
          <button onClick={onUpdate} style={{ fontSize: 13, padding: '4px 12px', flexShrink: 0 }}>
            更新本地文件
          </button>
        </div>
      )}

      {/* 反向版本警告：本地程序比页面新（缓存旧页面 / 版本回退），必须让人知道 */}
      {rollbackWarn && (
        <div
          role="alert"
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 12,
            padding: '8px 24px',
            fontSize: 13,
            borderBottom: '1px solid var(--danger)',
            background: 'var(--danger-soft)',
            color: 'var(--danger)',
          }}
        >
          <span style={{ flex: 1, lineHeight: 1.6 }}>{rollbackWarn}</span>
          <button onClick={() => window.location.reload()} style={{ fontSize: 13, padding: '4px 12px', flexShrink: 0 }}>
            刷新页面
          </button>
          <button
            onClick={() => setRollbackWarn('')}
            title="知道了"
            aria-label="关闭"
            style={{ fontSize: 13, padding: '2px 8px', color: 'var(--danger)', flexShrink: 0 }}
          >
            ×
          </button>
        </div>
      )}

      {/* 仅前端更新：不写本地文件、不重启后端，只提示刷新页面 */}
      {needRefresh && upd === 'idle' && (
        <div className="refresh-hint" role="status">
          <span>
            {refreshHasBackend
              ? '新版本包含本地程序改动：先刷新页面，再按提示更新本地文件，后端会自动重启。'
              : '界面已更新：刷新即可。如果刷新后提示更新本地文件，请按提示操作。'}
          </span>
          <button type="button" onClick={() => window.location.reload()}>刷新页面</button>
          <button type="button" className="refresh-hint-close" onClick={() => setNeedRefresh(false)} title="稍后再说" aria-label="关闭">×</button>
        </div>
      )}

      {/* 分享条目到协作组：点材料行的分享图标调出 */}
      {shareTarget && (
        <div className="share-overlay" onClick={() => setShareTarget(null)}>
          <div className="share-dialog" onClick={(e) => e.stopPropagation()} role="dialog" aria-label="分享到协作组">
            <div className="share-title">
              <span>分享「{shareTarget.name}」</span>
              <button onClick={() => setShareTarget(null)} title="关闭" aria-label="关闭">×</button>
            </div>
            <p className="share-sub">选择要加入的协作组；分享后对方可在该组材料里看到这条录音。</p>
            <div className="share-list">
              {shareGroups.length === 0 && <div className="share-empty">你还没有加入任何协作组，请先到「共享任务」创建或加入一个组。</div>}
              {shareGroups.map((g) => (
                <button key={g.id} className="share-group" disabled={shareBusy} onClick={() => void doShare(g.id)}>
                  <span>{g.name}</span>
                  <span className="share-go">加入 →</span>
                </button>
              ))}
            </div>
          </div>
        </div>
      )}

      <header className="app-header">
        {/* 左：软件标志 + 标题（身份区，固定） */}
        <div className="app-brand">
          <span className="app-mark" aria-hidden="true"><MicIcon size={16} /></span>
          <span className="app-title">访谈工作台</span>
        </div>

        {/* 全局后台任务入口：所有录音正在跑的转写/纠错/断句都可见，点任意一项直接跳回对应面板 */}
        {(() => {
          const runningAi = bgOverview.ai_jobs.filter((j) => j.status === 'running')
          const runningTr = bgOverview.transcribes
          const totalRunning = runningAi.length + runningTr.length
          const recentFinished = bgOverview.ai_jobs.filter((j) => j.status !== 'running')
          if (totalRunning === 0 && recentFinished.length === 0) return null
          return (
            <div style={{ position: 'relative', display: 'flex', alignItems: 'center' }}>
              <button
                type="button"
                onClick={() => setBgOpen((v) => !v)}
                title="后台任务：查看所有正在后台运行的转写、AI 纠错与合并断句（点击可跳转）"
                style={{
                  fontSize: 12, padding: '3px 10px', borderRadius: 14, cursor: 'pointer',
                  display: 'inline-flex', alignItems: 'center', gap: 6, whiteSpace: 'nowrap',
                  border: `1px solid ${totalRunning > 0 ? 'var(--primary-line)' : 'var(--line-strong)'}`,
                  background: totalRunning > 0 ? 'var(--info-soft)' : 'var(--surface)',
                  color: totalRunning > 0 ? 'var(--primary)' : 'var(--text-muted)',
                }}
              >
                <span
                  className={totalRunning > 0 ? 'diag-dot checking' : 'diag-dot ok'}
                  style={{ width: 7, height: 7 }}
                />
                {totalRunning > 0 ? `后台任务 ${totalRunning} 项` : `后台任务 · 近期记录`}
              </button>
              {bgOpen && (
                <div
                  onClick={(e) => e.stopPropagation()}
                  style={{
                    position: 'absolute', top: 'calc(100% + 8px)', left: 0, zIndex: 1200, width: 340,
                    background: 'var(--surface)', border: '1px solid var(--line-strong)', borderRadius: 10,
                    boxShadow: '0 10px 32px rgba(16, 24, 40, 0.16)', padding: 10, fontSize: 12,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', marginBottom: 8 }}>
                    <strong style={{ fontSize: 13 }}>后台任务</strong>
                    <button type="button" onClick={() => setBgOpen(false)} style={{ marginLeft: 'auto', padding: '1px 8px', fontSize: 12 }}>×</button>
                  </div>
                  {runningAi.map((j) => (
                    <div
                      key={`${j.kind}:${j.project_id}/${j.recording_id}`}
                      onClick={() => jumpToBackgroundTask(j.project_id, j.recording_id, j.kind)}
                      style={{ padding: '7px 8px', borderRadius: 6, cursor: 'pointer', borderBottom: '1px solid var(--line)' }}
                      title="点击跳转到该录音并打开任务面板"
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                        <span style={{ fontWeight: 600 }}>{j.kind === 'polish' ? 'AI 纠错' : j.kind === 'redact' ? 'AI 脱敏' : '合并断句'} · {j.recording_name}</span>
                        <span style={{ color: 'var(--primary)' }}>{j.processed}/{j.total || '…'} 句</span>
                      </div>
                      <div style={{ color: 'var(--text-muted)', fontSize: 11, marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {j.message || '正在处理…'}（点击打开面板）
                      </div>
                    </div>
                  ))}
                  {runningTr.map((t) => (
                    <div
                      key={`tr:${t.project_id}/${t.recording_id}`}
                      onClick={() => jumpToBackgroundTask(t.project_id, t.recording_id)}
                      style={{ padding: '7px 8px', borderRadius: 6, cursor: 'pointer', borderBottom: '1px solid var(--line)' }}
                      title="点击跳转到该录音"
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                        <span style={{ fontWeight: 600 }}>语音转写 · {t.recording_name}</span>
                        <span style={{ color: 'var(--primary)' }}>{t.progress}%</span>
                      </div>
                      <div style={{ color: 'var(--text-muted)', fontSize: 11, marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {t.message || '转写进行中…'}
                      </div>
                    </div>
                  ))}
                  {recentFinished.map((j) => (
                    <div
                      key={`fin:${j.kind}:${j.project_id}/${j.recording_id}`}
                      onClick={() => jumpToBackgroundTask(j.project_id, j.recording_id, j.kind)}
                      style={{ padding: '6px 8px', borderRadius: 6, cursor: 'pointer', color: 'var(--text-secondary)' }}
                      title="点击查看该任务的结果/状态"
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                        <span>{j.kind === 'polish' ? 'AI 纠错' : j.kind === 'redact' ? 'AI 脱敏' : '合并断句'} · {j.recording_name}</span>
                        <span style={{ fontSize: 11, color: j.status === 'error' ? 'var(--danger)' : 'var(--text-muted)' }}>
                          {j.status === 'done' ? '已完成' : j.status === 'cancelled' ? '已停止' : j.status === 'error' ? '出错' : j.status}
                        </span>
                      </div>
                      <div style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                        {j.kind === 'polish' ? `建议/标记 ${j.count} 条` : j.kind === 'redact' ? `待确认建议 ${j.count} 处` : `预览 ${j.count} 句`} · 点击打开查看
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )
        })()}

        {/* 组件健康检测点：检测中蓝色一亮一暗，完成后绿/红；点开看逐项原因 */}
        <div
          className="diag-cluster"
          onClick={() => setDiagOpen((v) => !v)}
          title="组件健康检测（点击展开明细）"
          aria-label="组件健康检测"
        >
          {(diagItems.length > 0 ? diagItems : [{ id: 'pending', label: '正在检测', status: 'checking' } as api.DiagItem]).map((i) => (
            <span
              key={i.id}
              className={`diag-dot ${i.status}`}
              title={`${i.label}：${i.reason || (i.status === 'checking' ? '正在检测…' : '')}`}
            />
          ))}
        </div>
        {diagOpen && (
          <div className="diag-popover" onClick={(e) => e.stopPropagation()}>
            <div className="diag-head">
              <span>组件健康检测</span>
              <button onClick={() => void api.startDiagnostics('active')} title="重新检测当前在用的组件">重测当前</button>
              <button onClick={() => setDiagOpen(false)} title="关闭">×</button>
            </div>
            <div className="diag-list">
              {diagItems.map((i) => (
                <div key={i.id} className="diag-row">
                  <span className={`diag-dot ${i.status}`} />
                  <span className="diag-label">{i.group_label} · {i.label}</span>
                  <span className="diag-reason" title={i.reason}>{i.reason}</span>
                </div>
              ))}
              {diagItems.length === 0 && <div className="diag-empty">等待后端返回检测结果…</div>}
            </div>
            <div className="diag-foot">
              {diagActive ? '检测中…' : '全部检测在后端真实试跑，设置里可逐组或一键全检'}
            </div>
          </div>
        )}

        {/* 中：工作空间（我的录音 / 共享任务） */}
        <nav className="seg-nav" aria-label="工作空间">
          {(
            [
              ['workspace', '我的录音'],
              ['collab', '共享任务'],
              ['knowledge', '知识库'],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              className={view === key ? 'on' : ''}
              disabled={health !== 'ok'}
              onClick={() => {
                setView(key)
                // 对比只在协作视图存在；切回个人视图时退回转写，避免模式条没有任何高亮项。
                if (key === 'workspace' && workspaceMode === 'compare') setWorkspaceMode('transcript')
              }}
            >
              {label}
            </button>
          ))}
        </nav>

        {/* 共享任务视图：协作 / 审批切换（顶栏，与个人页同构） */}
        {view === 'collab' && (
          <nav className="seg-nav" aria-label="协作审批">
            {([['collab', '协作'], ['approve', '审批']] as const).map(([key, label]) => (
              <button
                key={key}
                className={collabView === key ? 'on' : ''}
                disabled={health !== 'ok'}
                onClick={() => setCollabView(key)}
              >
                {label}
              </button>
            ))}
          </nav>
        )}

        {/* 右：当前模式（转写/编码/分析[/对比]），常驻，不随是否选中录音而出现/消失。
            个人视图 3 档无对比；协作视图 4 档含对比。两套共用同一个 workspaceMode。 */}
        <nav className="seg-nav mode-nav" aria-label="工作模式">
          {(
            (
              view === 'collab'
                ? [['transcript', '转写'], ['coding', '编码'], ['analysis', '分析'], ['compare', '对比']]
                : [['transcript', '转写'], ['coding', '编码'], ['analysis', '分析']]
            ) as [typeof workspaceMode, string][]
          ).map(([key, label]) => (
            <button
              key={key}
              className={workspaceMode === key ? 'on' : ''}
              disabled={health !== 'ok'}
              onClick={() => setWorkspaceMode(key)}
            >
              {label}
            </button>
          ))}
        </nav>

        <div className="app-tools">
          <button onClick={() => setSettingsOpen(true)} title="设置" aria-label="设置" style={{ ...ICON_BTN, height: 28 }}>
            <GearIcon />
          </button>
          <button onClick={() => setGuideOpen(true)} title="启动设置" style={{ ...ICON_BTN, height: 28, width: 'auto', padding: '0 8px' }}>
            启动
          </button>
        </div>
      </header>

      {view === 'knowledge' ? (
        <KnowledgePage
          projects={projects}
          projectId={projectId}
          onProjectChange={setProjectId}
          recordings={recordings}
          onOpenSettings={() => setSettingsOpen(true)}
        />
      ) : view === 'collab' ? (
        <div style={{ flex: 1, minHeight: 0, padding: '0 12px 12px', boxSizing: 'border-box', display: 'flex', flexDirection: 'column' }}>
          <main className="workspace-grid">
            <CollabPanel projects={projects} embedded gridMode mainView={collabView} workspaceMode={workspaceMode}
              onJumpToTranscript={(sentenceId) => {
                setWorkspaceMode('transcript')
                window.setTimeout(() => {
                  document.getElementById(`sentence-${sentenceId}`)?.scrollIntoView({ block: 'center' })
                }, 300)
              }}
              onClose={() => setView('workspace')} />
          </main>
        </div>
      ) : (
        <div
          style={{
            flex: 1,
            minHeight: 0,
            display: 'flex',
            flexDirection: 'column',
            padding: '0 12px 12px',
            boxSizing: 'border-box',
          }}
        >
          {error && <div className="workspace-error">{error}</div>}
          {notice && <div className="workspace-notice" onClick={() => setNotice('')}>{notice}</div>}
          <DropZone onFiles={onDropFiles} disabled={!projectId}>
          <main className="workspace-grid">
            {/* 第 1 列：项目区两态——展开列全部项目选项目；折叠只显当前项目+其材料 */}
            <aside className="workspace-card task-rail scroll-hidden">
              <ProjectList
                projectCreator={<ProjectCreator onCreate={onCreateProject} />}
                projects={projects}
                activeId={projectId}
                onSelect={setProjectId}
                onDelete={handleDeleteProject}
                expanded={projectsExpanded}
                onToggleExpand={() => setProjectsExpanded((v) => !v)}
                entriesExpanded={entriesExpanded}
                onToggleEntriesExpand={() => setEntriesExpanded((v) => !v)}
                recordings={recordings}
                activeRecordingId={recordingId}
                onSelectRecording={setRecordingId}
                onDeleteRecording={handleDeleteRecording}
                onRenameRecording={(id, name) => void handleRenameRecording(id, name)}
                onShareRecording={(r) => void openShare(r)}
                onUpload={onUpload}
                onLive={() => setLiveOpen(true)}
                onImport={() => setImportOpen(true)}
                fileInputRef={fileInputRef}
              />
            </aside>

            {detail ? (
              workspaceMode === 'coding' ? (
                <CodingWorkspace
                  key={`coding/${projectId}/${recordingId}`}
                  projectId={projectId!}
                  recordingId={recordingId!}
                  detail={detail}
                  onError={setError}
                  onRetry={() => setDetailNonce((n) => n + 1)}
                />
              ) : workspaceMode === 'analysis' ? (
                <AnalysisPanel
                  key={`analysis/${projectId}/${recordingId}`}
                  projectId={projectId!}
                  recordings={recordings}
                  detail={detail}
                  onJump={(recId, sentenceId) => {
                    setWorkspaceMode('transcript')
                    if (recId !== recordingId) setRecordingId(recId)
                    window.setTimeout(() => {
                      document.getElementById(`sentence-${sentenceId}`)?.scrollIntoView({ block: 'center' })
                    }, 300)
                  }}
                />
              ) : (
                <section className="workspace-card transcript-workspace" style={{ gridColumn: 'span 4' }}>
                  <TranscriptPanel
                    key={`${projectId}/${recordingId}`}
                    projectId={projectId!}
                    recordingId={recordingId!}
                    detail={detail}
                    onError={setError}
                    onRetry={() => setDetailNonce((n) => n + 1)}
                  />
                </section>
              )
            ) : (
              <section className="workspace-card" style={{ gridColumn: 'span 4', display: 'grid', placeItems: 'center' }}>
                <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 14, maxWidth: 460, textAlign: 'center' }}>
                  {projects.length === 0 ? (
                    <>
                      <div style={{ color: 'var(--text-muted)', fontSize: 14, lineHeight: 1.8 }}>
                        还没有项目。先新建一个项目，再往里添加录音或逐字稿。
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                        <span style={{ fontSize: 13, color: 'var(--text-secondary)' }}>新建项目</span>
                        <ProjectCreator onCreate={onCreateProject} />
                      </div>
                    </>
                  ) : recordings.length === 0 ? (
                    <>
                      <div style={{ color: 'var(--text-muted)', fontSize: 14, lineHeight: 1.8 }}>
                        这个项目还没有条目。可以上传录音、直接实时录音，或导入已有的逐字稿。
                      </div>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', justifyContent: 'center' }}>
                        <button onClick={() => fileInputRef.current?.click()} style={{ fontSize: 13, padding: '6px 14px', borderRadius: 8, border: '1px solid var(--line-strong)', background: 'var(--surface)', cursor: 'pointer' }}>
                          上传录音
                        </button>
                        <button onClick={() => setLiveOpen(true)} style={{ fontSize: 13, padding: '6px 14px', borderRadius: 8, border: '1px solid var(--line-strong)', background: 'var(--surface)', cursor: 'pointer' }}>
                          实时录音
                        </button>
                        <button onClick={() => setImportOpen(true)} style={{ fontSize: 13, padding: '6px 14px', borderRadius: 8, border: '1px solid var(--line-strong)', background: 'var(--surface)', cursor: 'pointer' }}>
                          导入逐字稿
                        </button>
                      </div>
                    </>
                  ) : (
                    <div style={{ color: 'var(--text-faint)', fontSize: 14 }}>选择一条录音查看转写结果</div>
                  )}
                </div>
              </section>
            )}
          </main>
          </DropZone>
        </div>
      )}

      {settingsOpen && <SettingsPanel
          onClose={() => setSettingsOpen(false)}
          runningVer={runningVer}
          pageVer={BUNDLE_VERSION}
        />}
      {liveOpen && projectId && (
        <LiveRecorder
          projectId={projectId}
          onClose={() => setLiveOpen(false)}
          onFinished={onLiveFinished}
        />
      )}
      {importOpen && projectId && (
        <TranscriptImport
          busy={importing}
          onClose={() => setImportOpen(false)}
          onImport={(name, text) => { void onImportTranscript(name, text) }}
        />
      )}
      {!modelSetupDone && (
        <ModelSetup
          onClose={() => {
            try {
              localStorage.setItem('lw_model_setup_done_v1', '1')
            } catch {
              // 隐私模式下 localStorage 不可写，忽略即可，下次仍会提示
            }
            setModelSetupDone(true)
          }}
        />
      )}
    </div>
  )
}

/** 新建项目：收起时是「项目」标签行里的小 ＋（与条目标签行的图标同款）；展开为内联输入。 */
function ProjectCreator({ onCreate }: { onCreate: (name: string) => void }) {
  const [name, setName] = useState('')
  const [open, setOpen] = useState(false)

  if (!open) {
    return (
      <button className="rail-fold" onClick={() => setOpen(true)} title="新建项目" aria-label="新建项目">
        <PlusIcon size={12} />
      </button>
    )
  }
  return (
    <input
      autoFocus
      value={name}
      placeholder="项目名"
      onChange={(e) => setName(e.target.value)}
      onKeyDown={(e) => {
        if (e.key === 'Enter' && name.trim()) {
          onCreate(name)
          setName('')
          setOpen(false)
        }
        if (e.key === 'Escape') { setName(''); setOpen(false) }
      }}
      onBlur={() => { if (name.trim()) onCreate(name); setName(''); setOpen(false) }}
      style={{ flex: 1, minWidth: 0, fontSize: 13 }}
    />
  )
}

/**
 * 左栏两级：项目 → 项目下面的条目（一条录音 = 一个条目）。
 * 每级一个文字标签 + 折叠图标：项目标签常驻顶部；条目标签在项目展开后才出现。
 * 录音/上传 = 新建条目，放在“条目”标签右侧，只有图标、文字退到 title。
 */
function ProjectList({
  projects,
  activeId,
  onSelect,
  onDelete,
  expanded,
  onToggleExpand,
  entriesExpanded,
  onToggleEntriesExpand,
  recordings,
  activeRecordingId,
  onSelectRecording,
  onDeleteRecording,
  onRenameRecording,
  onShareRecording,
  onUpload,
  onLive,
  onImport,
  fileInputRef,
  projectCreator,
}: {
  projects: Project[]
  activeId: string | null
  onSelect: (id: string) => void
  onDelete: (id: string) => void
  expanded: boolean
  onToggleExpand: () => void
  entriesExpanded: boolean
  onToggleEntriesExpand: () => void
  recordings: Recording[]
  activeRecordingId: string | null
  onSelectRecording: (id: string) => void
  onDeleteRecording: (id: string) => void
  onRenameRecording: (id: string, name: string) => void
  onShareRecording: (r: Recording) => void
  onUpload: (f: File) => void
  onLive: () => void
  onImport: () => void
  fileInputRef: React.RefObject<HTMLInputElement>
  projectCreator: React.ReactNode
}) {
  if (projects.length === 0) {
    // 空状态必须保留「新建项目」入口：否则新用户第一次打开就无路可走。
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div className="rail-head">
          <span className="rail-head-label">项目</span>
          {projectCreator}
        </div>
        <div style={{ color: 'var(--text-muted)', fontSize: 13, lineHeight: 1.7 }}>
          还没有项目。点上面的 ＋ 新建一个，再上传录音或导入逐字稿。
        </div>
      </div>
    )
  }

  // 删除按钮：默认中性灰，鼠标移到项目行上才显形并变红。
  // 原来一直是红描边，一列项目里每行都挂着一个红框，看起来像满屏错误提示。
  // 危险色应该只在「真的要删」的那一刻出现，平时不该抢注意力。
  const deleteBtn = (p: Project) => (
    <button
      onClick={(e) => { e.stopPropagation(); onDelete(p.id) }}
      title="删除项目（连同其下所有条目与版本）"
      aria-label="删除项目"
      className="row-delete"
      style={{ ...ICON_BTN, width: 26, height: 24 }}
    >
      <TrashIcon size={12} />
    </button>
  )

  // 项目标签行：文字“项目” + 折叠图标，常驻顶部。
  const projectHead = (
    <div className="rail-head">
      <span className="rail-head-label">项目</span>
      <button className="rail-fold" onClick={onToggleExpand} title={expanded ? '折叠项目' : '展开项目'} aria-label={expanded ? '折叠项目' : '展开项目'}>
        {expanded ? '▴' : '▾'}
      </button>
      {projectCreator}
    </div>
  )

  const current = projects.find((p) => p.id === activeId) || projects[0]

  if (expanded) {
    return (
      <div className="scroll-hidden" style={{ overflowY: 'auto', flex: 1, minHeight: 0 }}>
        {projectHead}
        <ul className="project-list" style={{ listStyle: 'none', margin: 0, padding: 0 }}>
          {projects.map((p) => (
            <li key={p.id} className="project-node">
              <div
                className={`project-row${p.id === activeId ? ' current' : ''}`}
                onClick={() => { onSelect(p.id); onToggleExpand() }}
                role="button" tabIndex={0}
                onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { onSelect(p.id); onToggleExpand() } }}
              >
                <span className="project-caret">▸</span>
                <span className="project-name" title={p.name}>{p.name}</span>
                {deleteBtn(p)}
              </div>
            </li>
          ))}
        </ul>
      </div>
    )
  }

  // 折叠态：当前项目 + “条目”标签行（右侧录音/上传图标）+ 条目列表。
  const list = entriesExpanded ? recordings : recordings.filter((r) => r.id === activeRecordingId)
  return (
    <div className="scroll-hidden" style={{ overflowY: 'auto', flex: 1, minHeight: 0 }}>
      {projectHead}
      <div className="project-row expanded" onClick={onToggleExpand} role="button" tabIndex={0}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') onToggleExpand() }}
        title="点开切换项目"
      >
        <span className="project-caret">▾</span>
        <span className="project-name" title={current.name}>{current.name}</span>
        {deleteBtn(current)}
      </div>

      <div className="rail-head entry-head">
        <span className="rail-head-label">条目</span>
        <button className="rail-fold" onClick={onToggleEntriesExpand} title={entriesExpanded ? '折叠条目' : '展开条目'} aria-label={entriesExpanded ? '折叠条目' : '展开条目'}>
          {entriesExpanded ? '▴' : '▾'}
        </button>
        <span className="head-spacer" />
        <input
          ref={fileInputRef}
          type="file"
          hidden
          /* 不限格式：解码走 FFmpeg，音视频容器基本都能解出音轨。
             写死一小串扩展名只会让用户在自己的文件面前选不中它。 */
          accept="audio/*,video/*,.mp4,.mov,.mkv,.avi,.webm,.flv,.wmv,.m4v,.ts,.mts,.m2ts,.3gp,.mp3,.m4a,.wav,.flac,.aac,.ogg,.opus,.wma,.aiff,.amr,.caf,.au,.ra"
          onChange={(e) => { const f = e.target.files?.[0]; if (f) onUpload(f) }}
        />
        <button onClick={onLive} title="现场录音（新建条目）" aria-label="现场录音" className="rail-fold"><MicIcon /></button>
        <button onClick={() => fileInputRef.current?.click()} title="上传录音（新建条目）" aria-label="上传录音" className="rail-fold"><UploadIcon /></button>
        <button onClick={onImport} title="导入逐字稿（腾讯会议 Markdown，无音轨）" aria-label="导入逐字稿" className="rail-fold"><DocIcon /></button>
      </div>
      <div className="project-materials">
        <RecordingList
          recordings={list}
          activeId={activeRecordingId}
          onSelect={onSelectRecording}
          onDelete={onDeleteRecording}
          onRename={onRenameRecording}
          onShare={onShareRecording}
        />
      </div>
    </div>
  )
}

function RecordingList({
  recordings,
  activeId,
  onSelect,
  onDelete,
  onRename,
  onShare,
}: {
  recordings: Recording[]
  activeId: string | null
  onSelect: (id: string) => void
  onDelete: (id: string) => void
  onRename: (id: string, name: string) => void
  onShare: (r: Recording) => void
}) {
  const [renamingId, setRenamingId] = useState<string | null>(null)
  const [renameDraft, setRenameDraft] = useState('')

  function startRename(r: Recording) {
    setRenamingId(r.id)
    setRenameDraft(r.name)
  }

  function commitRename(r: Recording) {
    const name = renameDraft.trim()
    setRenamingId(null)
    if (name && name !== r.name) onRename(r.id, name)
  }

  if (recordings.length === 0) {
    return <div style={{ color: 'var(--text-faint)', fontSize: 13 }}>还没有条目，点上方图标新建</div>
  }
  return (
    <ul className="scroll-hidden" style={{ listStyle: 'none', margin: 0, padding: 0, overflowY: 'auto', flex: 1, minHeight: 0 }}>
      {recordings.map((r) => {
        const renaming = renamingId === r.id
        return (
          <li
            key={r.id}
            onClick={() => {
              if (!renaming) onSelect(r.id)
            }}
            style={{
              padding: '6px 10px',
              cursor: renaming ? 'default' : 'pointer',
              borderRadius: 6,
              fontSize: 13,
              background: r.id === activeId ? 'var(--primary-soft)' : 'transparent',
              marginBottom: 2,
              display: 'flex',
              alignItems: 'center',
              gap: 6,
            }}
          >
            {/* 状态只用颜色：黄/蓝/红/绿；文字退到 hover 的 title */}
            <span
              className="mat-status"
              style={{ background: statusColor(r.transcribe.status) }}
              title={statusLabel(r.transcribe.status)}
              aria-label={statusLabel(r.transcribe.status)}
            />
            {renaming ? (
              <input
                autoFocus
                value={renameDraft}
                onChange={(e) => setRenameDraft(e.target.value)}
                onClick={(e) => e.stopPropagation()}
                onBlur={() => commitRename(r)}
                onKeyDown={(e) => {
                  e.stopPropagation()
                  if (e.key === 'Enter') commitRename(r)
                  if (e.key === 'Escape') setRenamingId(null)
                }}
                style={{ flex: 1, minWidth: 0, fontSize: 13, padding: '2px 5px' }}
              />
            ) : (
              <span
                style={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                title={r.name}
                onDoubleClick={(e) => {
                  e.stopPropagation()
                  startRename(r)
                }}
              >
                {r.name}
              </span>
            )}
            {/* 顺序：分享（对外行为）→ 重命名、删除（对条目自身的 CRUD）。两类行为不混放。 */}
            <button
              onClick={(e) => {
                e.stopPropagation()
                onShare(r)
              }}
              title="分享到协作组"
              aria-label="分享到协作组"
              style={{ ...ICON_BTN, width: 22, height: 20, color: 'var(--primary)' }}
            >
              <ShareIcon size={13} />
            </button>
            {!renaming && (
              <button
                onClick={(e) => {
                  e.stopPropagation()
                  startRename(r)
                }}
                title="重命名"
                aria-label="重命名"
                style={{ ...ICON_BTN, width: 22, height: 20, color: 'var(--text-secondary)' }}
              >
                <EditIcon size={12} />
              </button>
            )}
            <button
              onClick={(e) => {
                e.stopPropagation()
                onDelete(r.id)
              }}
              title="删除这条材料"
              aria-label="删除这条材料"
              style={{ ...ICON_BTN, width: 22, height: 20, color: 'var(--danger)', border: '1px solid var(--danger-line)' }}
            >
              <TrashIcon size={12} />
            </button>
          </li>
        )
      })}
    </ul>
  )
}

/**
 * 编码工作区：录音区与「转写」用的是同一个 TranscriptPanel，一行样式都没改；
 * 只在右侧附加编码右栏。编码状态通过 Context 下发给录音区（荧光/密度条/选区）。
 */
function CodingWorkspace({
  projectId,
  recordingId,
  detail,
  onError,
  onRetry,
}: {
  projectId: string
  recordingId: string
  detail: RecordingDetail
  onError: (msg: string) => void
  onRetry: () => void
}) {
  const session = useCodingSession(projectId, recordingId, detail)
  return (
    <CodingContext.Provider value={session}>
      <section className="workspace-card transcript-workspace" style={{ gridColumn: 'span 3' }}>
        <TranscriptPanel
          projectId={projectId}
          recordingId={recordingId}
          detail={detail}
          onError={onError}
          onRetry={onRetry}
        />
      </section>
      <CodingPanel />
    </CodingContext.Provider>
  )
}

function TranscriptPanel({
  projectId,
  recordingId,
  detail,
  onError,
  onRetry,
}: {
  projectId: string
  recordingId: string
  detail: RecordingDetail
  onError: (msg: string) => void
  onRetry: () => void
}) {
  const { transcribe, sentences, recording } = detail
  // 编码模式：录音区本身不改造，只从 Context 拿增强（荧光正文 / 页边密度 / 选区）。
  // 普通转写模式这里恒为 null，行为与改动前逐字一致。
  const coding = useOptionalCoding()
  const [localSentences, setLocalSentences] = useState<Sentence[]>(sentences)
  const [version, setVersion] = useState(recording.version?.current ?? '')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  const [draftSpeaker, setDraftSpeaker] = useState('')
  // 发言人花名册：单独登记名字，才能在“原本只有 1 个发言人”时先加人再拆分。
  const [roster, setRoster] = useState<string[]>(detail.speakers ?? [])
  // 发言人管理浮层：全局的改名/并入/新增/识别都收在这里，由标题栏图标调出。
  const [speakerPanelOpen, setSpeakerPanelOpen] = useState(false)
  const [newSpeakerName, setNewSpeakerName] = useState('')
  // 重新跑说话人聚类（历史录音没有自动分人时也能补上，不需要重新转写）。
  const [detectingSpeakers, setDetectingSpeakers] = useState(false)

  /** 整段重转：后端覆盖旧句子并提交新版本；旧稿可在版本历史里找回。 */
  async function retryTranscribeNow() {
    try {
      await api.retryTranscribe(projectId, recordingId)
      onError('')
      onRetry()
    } catch (e) {
      onError(`重新转写失败：${String(e).replace(/^Error:\s*/, '')}`)
    }
  }

  // 按最新解析规则重新解析已导入的逐字稿（有原文则重放，无原文则修复被劈开的残句）。
  async function reparseRecording() {
    try {
      const res = await api.reparseTranscript(projectId, recordingId)
      if (res.mode === 'noop') {
        onError(res.note || '没有可修复的内容')
        return
      }
      onRetry()
    } catch (e) {
      onError(`重新解析失败：${String(e).replace(/^Error:\s*/, '')}`)
    }
  }
  /** AI 合并里被用户点 ✕ 排除的组（key = ids.join('|')）。默认全接受。 */
  const [rejectedAuto, setRejectedAuto] = useState<Set<string>>(new Set())
  const [merging, setMerging] = useState(false)
  const [showHistory, setShowHistory] = useState(false)
  const [marks, setMarks] = useState<RedactionMark[]>(detail.redactions ?? [])
  // 批量删除选择模式：不弹确认窗，删后给内联撤销条（或去版本历史一键恢复）。
  const [selectMode, setSelectMode] = useState(false)
  const [pickedIds, setPickedIds] = useState<Set<string>>(new Set())
  const [lastPickedIndex, setLastPickedIndex] = useState<number | null>(null)
  const [batchDeleting, setBatchDeleting] = useState(false)
  const [undoInfo, setUndoInfo] = useState<{ label: string; prevVersion: string } | null>(null)

  useEffect(() => {
    setSelectMode(false)
    setPickedIds(new Set())
    setLastPickedIndex(null)
    setBatchDeleting(false)
    setUndoInfo(null)
  }, [recordingId])

  useEffect(() => {
    if (!undoInfo) return
    const timer = window.setTimeout(() => setUndoInfo(null), 15000)
    return () => window.clearTimeout(timer)
  }, [undoInfo])
  const [redactMode, setRedactMode] = useState(false)
  const [categories, setCategories] = useState<RedactionCategory[]>([])
  const [activeCat, setActiveCat] = useState('')
  const [catPanel, setCatPanel] = useState(false)
  const [catDraft, setCatDraft] = useState<RedactionCategory[]>([])
  // AI 智能脱敏：只给带偏移的建议，采纳仍走人工确认的 addRedactions。
  const [aiSuggesting, setAiSuggesting] = useState(false)
  const [aiSuggestions, setAiSuggestions] = useState<RedactionSuggestion[]>([])
  const [aiError, setAiError] = useState('')
  const [redactProgress, setRedactProgress] = useState<{ processed: number; total: number; message: string } | null>(null)
  const [redactPreview, setRedactPreview] = useState(false)
  const [redactCancelling, setRedactCancelling] = useState(false)
  // AI 语义纠错：建议列表、运行时的可用性、模型名；运行不可用时按钮置灰。
  const [polishOpen, setPolishOpen] = useState(false)
  const [polishing, setPolishing] = useState(false)
  const [polishStage, setPolishStage] = useState('')
  const [suggestions, setSuggestions] = useState<PolishSuggestion[]>([])
  const [polishModel, setPolishModel] = useState('')
  const [llmReady, setLlmReady] = useState<boolean | null>(null)
  // 模型下载状态：选了档位但还没下载时，点 AI 按钮先起后台下载，而不是让请求挂几分钟。
  const { models: modelState, download: downloadModel } = useModels(1500)
  const [aiNotice, setAiNotice] = useState('')
  // AI 整理断句：先出预览（合并前后句数 + 正文），用户确认后才落盘。
  const [resegmenting, setResegmenting] = useState(false)
  const [resegStage, setResegStage] = useState('')
  const [resegPreview, setResegPreview] = useState<ResegmentResult | null>(null)
  // 预览弹窗是否展开：关掉不等于停止任务，后台继续跑，用户可以去实时录音。
  const [resegOpen, setResegOpen] = useState(false)
  const [resegDone, setResegDone] = useState(false)
  const [editOrigin, setEditOrigin] = useState<'ai_polish' | null>(null)
  // 纠错对照里的就地编辑：点铅笔进入反色编辑态，改完再点一次退出，勾勾采纳改后的文字。
  const audioRef = useRef<HTMLAudioElement>(null)
  // 本轮已被用户接受/忽略的建议：轮询回来时过滤掉，避免「点了接受又弹回来」。
  const decidedRef = useRef<Set<string>>(new Set())
  // 播放逻辑与协作材料共用同一个 hook（播放器行为只有一份，杜绝两套）。
  const player = useSentencePlayer(localSentences, audioRef)
  const { activeId, setActiveId, seek } = player

  const llmKey = polishModel || 'qwen3-4b'
  const llmModelInfo = modelState?.llm.find((m) => m.id === llmKey)
  // 只有 state === 'ready' 才算真下好；partial / corrupt 都要让用户重下。
  const llmDownloaded =
    llmModelInfo == null
      ? null
      : (llmModelInfo.state ?? (llmModelInfo.downloaded ? 'ready' : 'absent')) === 'ready'
  const llmJob = jobFor(modelState, 'llm', llmKey)
  const llmDownloading = llmJob?.status === 'running'

  // 把本录音区的 seek 注册给编码会话：右栏“播放这一句/片段”复用同一播放器，不另起一套。
  useEffect(() => {
    coding?.registerSeek((s, onlyThis) => seek(s, onlyThis))
  }, [coding])

  // 服务端轮询到的句子是权威值；转写结束后不再轮询，本地编辑结果不会被覆盖
  useEffect(() => {
    setLocalSentences(sentences)
  }, [sentences])
  useEffect(() => {
    setVersion(recording.version?.current ?? '')
  }, [recording.version?.current])
  useEffect(() => {
    setMarks(detail.redactions ?? [])
  }, [detail.redactions])
  useEffect(() => {
    setRoster(detail.speakers ?? [])
  }, [detail.speakers])

  // 从顶栏「后台任务」点击当前录音的 AI 脱敏任务时，直接展开脱敏面板并拉最新进度。
  useEffect(() => {
    const handler = () => {
      setRedactMode(true)
      api.fetchRedactJob(projectId, recordingId)
        .then((job) => {
          if (job.status !== 'idle') applyRedactJob(job)
        })
        .catch(() => null)
    }
    window.addEventListener('lw:open-redact-panel', handler)
    return () => window.removeEventListener('lw:open-redact-panel', handler)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, recordingId])

  // 进入脱敏态才取类别模板：平时不打扰；模板是项目级，切换录音仍一致。
  useEffect(() => {
    if (!redactMode) return
    let cancelled = false
    api
      .fetchRedactionCategories(projectId)
      .then((cs) => {
        if (cancelled) return
        setCategories(cs)
        setActiveCat((prev) => prev || cs.find((c) => c.enabled)?.id || cs[0]?.id || '')
      })
      .catch((e) => onError(`读取脱敏类别失败：${String(e)}`))
    return () => {
      cancelled = true
    }
  }, [redactMode, projectId, onError])

  // 读取 LLM 运行时是否就绪：未安装时按钮直接置灰并说明原因，而不是点了才报错。
  useEffect(() => {
    let cancelled = false
    api
      .fetchSettings()
      .then((p) => {
        if (cancelled) return
        setLlmReady(p.options.llm.some((o) => o.available))
        setPolishModel(p.settings.llm_model)
      })
      .catch(() => {
        // 设置读取失败不影响其它功能；按钮保持可用，由接口返回明确错误。
      })
    return () => {
      cancelled = true
    }
  }, [])

  function startEdit(s: Sentence, prefill?: string, origin: 'ai_polish' | null = null) {
    setEditingId(s.id)
    setDraft(prefill ?? s.text)
    setDraftSpeaker(s.speaker ?? '')
    setEditOrigin(origin)
  }

  async function saveEdit(s: Sentence) {
    const text = draft.trim()
    const speaker = draftSpeaker.trim()
    const origin = editOrigin
    setEditingId(null)
    setEditOrigin(null)
    if (!text || (text === s.text && speaker === (s.speaker ?? ''))) return
    const snapshot = localSentences
    // 乐观更新：先让用户看到新文字，失败再回滚
    setLocalSentences((list) => list.map((x) => (x.id === s.id ? { ...x, text, speaker } : x)))
    try {
      const res = await api.updateSentence(
        projectId,
        recordingId,
        s.id,
        text,
        speaker,
        origin ? { advance_to: 1, source: origin } : undefined,
      )
      setVersion(res.current || version)
      if (speaker) setRoster((list) => (list.includes(speaker) ? list : [...list, speaker]))
      if (origin === 'ai_polish') {
        setSuggestions((list) => list.filter((x) => x.sentence_id !== s.id))
      }
      onError('')
    } catch (e) {
      setLocalSentences(snapshot)
      onError(`保存失败：${String(e)}`)
    }
  }

  /**
   * 删除一句或多句：不弹确认窗，立即从正文移除。
   * 可逆兜底有两层：删除后正文上方的「撤销」按钮（恢复删除前快照为新版本），
   * 以及版本历史面板里的「恢复到此版本」。音频本身从不删除。
   */
  async function performDelete(ids: string[]) {
    const unique = Array.from(new Set(ids)).filter((id) => localSentences.some((s) => s.id === id))
    if (!unique.length || batchDeleting) return
    if (unique.length >= localSentences.length) {
      onError('至少保留一句，不能全部删除')
      return
    }
    const snapshot = localSentences
    const prevVersion = version
    const idSet = new Set(unique)
    setBatchDeleting(true)
    setLocalSentences((list) => list.filter((x) => !idSet.has(x.id)).map((x, i) => ({ ...x, index: i })))
    setMarks((list) => list.filter((m) => !idSet.has(m.sentence_id)))
    setSuggestions((list) => list.filter((x) => !idSet.has(x.sentence_id)))
    unique.forEach((id) => decidedRef.current.add(id))
    setPickedIds(new Set())
    setSelectMode(false)
    setEditingId(null)
    try {
      const res = unique.length === 1
        ? await api.deleteSentence(projectId, recordingId, unique[0])
        : await api.deleteSentencesBatch(projectId, recordingId, unique)
      setLocalSentences(res.sentences)
      if (res.redactions) setMarks(res.redactions)
      setVersion(res.current || version)
      setUndoInfo({
        label: unique.length === 1 ? '已删除 1 句' : `已删除 ${unique.length} 句`,
        prevVersion,
      })
      onError('')
    } catch (e) {
      setLocalSentences(snapshot)
      unique.forEach((id) => decidedRef.current.delete(id))
      onError(`删除失败：${String(e).replace(/^Error:\s*/, '')}`)
    } finally {
      setBatchDeleting(false)
    }
  }

  async function handleDeleteSentence(s: Sentence) {
    await performDelete([s.id])
  }

  function toggleSentencePick(s: Sentence, shiftKey: boolean) {
    setPickedIds((prev) => {
      const next = new Set(prev)
      if (shiftKey && lastPickedIndex !== null) {
        const lo = Math.max(0, Math.min(lastPickedIndex, s.index))
        const hi = Math.min(localSentences.length - 1, Math.max(lastPickedIndex, s.index))
        for (let i = lo; i <= hi; i++) next.add(localSentences[i].id)
      } else if (next.has(s.id)) {
        next.delete(s.id)
      } else {
        next.add(s.id)
      }
      return next
    })
    setLastPickedIndex(s.index)
  }

  async function undoLastDelete() {
    if (!undoInfo || !undoInfo.prevVersion || batchDeleting) return
    const info = undoInfo
    setBatchDeleting(true)
    try {
      const res = await api.restoreVersion(projectId, recordingId, info.prevVersion)
      setLocalSentences(res.sentences)
      if (res.redactions) setMarks(res.redactions)
      setVersion(res.current || version)
      setSuggestions((list) => list.filter((x) => res.sentences.some((s) => s.id === x.sentence_id)))
      setUndoInfo(null)
      onError('')
    } catch (e) {
      onError(`撤销失败：${String(e).replace(/^Error:\s*/, '')}（也可到右侧「版本历史」手动恢复）`)
    } finally {
      setBatchDeleting(false)
    }
  }

  // 选择模式快捷键：Delete/Backspace 删所选（输入框内不触发），Esc 退出选择。
  useEffect(() => {
    if (!selectMode) return
    function onKey(e: KeyboardEvent) {
      const t = e.target as HTMLElement | null
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return
      if (e.key === 'Escape') {
        setSelectMode(false)
        setPickedIds(new Set())
      } else if ((e.key === 'Delete' || e.key === 'Backspace') && pickedIds.size > 0) {
        e.preventDefault()
        void performDelete(Array.from(pickedIds))
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })

  // AI 调用前的就绪检查：运行时缺失直接说明；模型没下载就先起后台下载任务，
  // 绝不让一个 HTTP 请求在服务端同步拉几 GB（界面看起来就是卡死）。
  async function ensureLlmReady(): Promise<boolean> {
    if (llmReady === false) {
      onError('本机未安装 AI 运行时（llama-cpp-python）：请重新运行启动器安装后重启，再用 AI 功能')
      return false
    }
    if (llmReady === null || llmDownloaded === null) return true // 状态未知，交给后端给明确错误
    if (llmDownloaded) return true
    setAiNotice(
      `AI 模型「${llmModelInfo?.label || llmKey}」还没下载，已开始后台下载（约 1–5GB）；完成后直接再点一次即可。`,
    )
    if (!llmDownloading) await downloadModel('llm', llmKey)
    return false
  }

  useEffect(() => {
    if (!aiNotice) return
    if (llmDownloaded) {
      setAiNotice('AI 模型已就绪，再点一次「AI 纠错 / AI 整理断句」即可使用。')
    } else if (llmJob?.status === 'error') {
      setAiNotice(`AI 模型下载失败：${llmJob.error || llmJob.message || '请到设置里重试'}`)
    } else if (llmDownloading) {
      setAiNotice(`AI 模型下载中 ${Math.max(0, llmJob?.progress ?? 0)}%：${llmJob?.message || '准备下载…'}`)
    }
  }, [aiNotice, llmDownloaded, llmDownloading, llmJob?.status, llmJob?.error, llmJob?.message, llmJob?.progress])

  /** 过滤本轮已被接受/忽略的建议：边跑边改时轮询不能把它们塞回来。 */
  function visibleSuggestions(list: PolishSuggestion[]): PolishSuggestion[] {
    return list.filter((s) => !decidedRef.current.has(s.sentence_id))
  }

  /** 把后端返回的纠错任务快照同步到当前录音界面上（启动、轮询、切回恢复共用一份映射）。 */
  function applyPolishSnapshot(job: api.AiJob) {
    setSuggestions(visibleSuggestions(job.suggestions ?? []))
    if (job.model) setPolishModel(job.model)
    setPolishStage(job.message || (job.status === 'running' ? `已检查 ${job.processed}/${job.total} 句` : ''))
  }

  async function runPolish() {
    // 已在后台跑：只把右侧面板切出来看进度，绝不重复启动或重启任务
    if (polishing) {
      setPolishOpen(true)
      setResegOpen(false)
      return
    }
    if (!(await ensureLlmReady())) return
    setPolishOpen(true)
    setResegOpen(false)
    setPolishing(true)
    setSuggestions([])
    decidedRef.current = new Set()
    setPolishStage('正在启动…')
    try {
      const job = await api.polishRecording(projectId, recordingId)
      applyPolishSnapshot(job)
      if (job.status !== 'running') {
        setPolishing(false)
        if (job.status === 'error') onError(job.error || 'AI 纠错失败')
      }
    } catch (e) {
      setPolishing(false)
      setPolishStage('')
      onError(String(e).replace(/^Error:\s*/, ''))
    }
  }

  // 纠错轮询由 effect 托管：切走录音只停止界面轮询，后端任务继续在后台跑；
  // 切回时本组件重新挂载并从后端恢复状态，effect 会自动接着轮询。
  useEffect(() => {
    if (!polishing) return
    let alive = true
    async function tick() {
      try {
        const job = await api.fetchPolishJob(projectId, recordingId)
        if (!alive) return
        applyPolishSnapshot(job)
        if (job.status === 'running') {
          timer = setTimeout(() => void tick(), 700)
          return
        }
        setPolishing(false)
        if (job.status === 'error') {
          onError(job.error || 'AI 纠错失败')
        } else if (job.status === 'cancelled') {
          setAiNotice(
            `已停止 AI 纠错，保留已完成的 ${job.suggestions?.length ?? 0} 条建议；` +
              `再点「AI 纠错」会从第 ${job.processed + 1} 句继续。`,
          )
          onError('')
        } else {
          setAiNotice('')
          onError('')
        }
      } catch (e) {
        if (!alive) return
        timer = setTimeout(() => void tick(), 1500) // 网络偶发抖动继续重试，不轻易判死
      }
    }
    let timer: ReturnType<typeof setTimeout> | undefined = setTimeout(() => void tick(), 350)
    return () => {
      alive = false
      if (timer) clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, recordingId, polishing])

  async function stopPolish() {
    setPolishStage('正在停止…')
    try {
      await api.cancelPolishJob(projectId, recordingId)
    } catch (e) {
      onError(`停止失败：${String(e)}`)
    }
  }

  async function runResegment() {
    if (resegmenting) {
      setResegOpen(true)
      setPolishOpen(false)
      return
    }
    if (!(await ensureLlmReady())) return
    setResegmenting(true)
    setResegOpen(true)
    setPolishOpen(false)
    setResegDone(false)
    setResegStage('正在启动…')
    // 断点续跑时保留已出的部分预览留在屏幕上（后端第一批回调会带上 seed 拼接），不清成空白。
    setResegPreview((prev) =>
      prev && prev.sentences.length > 0 ? prev : { sentences: [], before: localSentences.length, after: 0 },
    )
    try {
      const job = await api.startResegmentPreview(projectId, recordingId)
      setResegPreview({
        sentences: job.sentences ?? [],
        before: job.before ?? localSentences.length,
        after: job.after ?? 0,
        model: job.model,
      })
      setResegStage(job.message || '')
      if (job.status !== 'running') {
        setResegDone(job.status === 'done')
        setResegmenting(false)
        if (job.status === 'error') onError(job.error || 'AI 整理断句失败')
      }
    } catch (e) {
      setResegmenting(false)
      setResegStage('')
      onError(String(e).replace(/^Error:\s*/, ''))
    }
  }

  useEffect(() => {
    if (!resegmenting) return
    let alive = true
    async function tick() {
      try {
        const job = await api.fetchResegmentJob(projectId, recordingId)
        if (!alive) return
        setResegPreview({
          sentences: job.sentences ?? [],
          before: job.before,
          after: job.after,
          model: job.model,
        })
        setResegStage(job.message || `已整理 ${job.processed}/${job.total} 个片段`)
        if (job.status === 'running') {
          timer = setTimeout(() => void tick(), 700)
          return
        }
        setResegDone(job.status === 'done')
        setResegmenting(false)
        setResegStage('')
        if (job.status === 'error') {
          onError(job.error || 'AI 整理断句失败')
        } else if (job.status === 'cancelled') {
          setAiNotice(
            `已停止整理断句，保留已整理的 ${job.after} 句；` +
              `再点「AI 整理断句」会从第 ${job.processed + 1} 个片段继续。`,
          )
        }
      } catch (e) {
        if (!alive) return
        timer = setTimeout(() => void tick(), 1500)
      }
    }
    let timer: ReturnType<typeof setTimeout> | undefined = setTimeout(() => void tick(), 350)
    return () => {
      alive = false
      if (timer) clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, recordingId, resegmenting])

  // 切到任何一条录音时，主动从后端恢复它正在后台跑（或已完成未处理）的纠错与断句任务。
  // 解决「后端有任务、前端切走再回来变成空白页」的问题。
  useEffect(() => {
    let cancelled = false
    async function restore() {
      const [pj, rj, dj] = await Promise.all([
        api.fetchPolishJob(projectId, recordingId).catch(() => null),
        api.fetchResegmentJob(projectId, recordingId).catch(() => null),
        api.fetchRedactJob(projectId, recordingId).catch(() => null),
      ])
      if (cancelled) return
      const redactHasWork = Boolean(dj && (dj.status === 'running' || (dj.suggestions?.length ?? 0) > 0))
      if (dj && redactHasWork) {
        setRedactMode(true)
        setRedactPreview(false)
        setAiSuggestions(dj.suggestions ?? [])
        setRedactProgress({ processed: dj.processed, total: dj.total, message: dj.message || '' })
        setAiSuggesting(dj.status === 'running')
        setRedactCancelling(dj.status === 'running' && dj.message === '正在停止…')
        setAiError(dj.status === 'error' ? dj.error || 'AI 脱敏失败' : '')
      } else {
        setAiSuggesting(false)
        setRedactCancelling(false)
        setAiSuggestions([])
        setRedactProgress(null)
        setRedactPreview(false)
        setAiError('')
      }
      const polishHasWork = Boolean(pj && (pj.status === 'running' || (pj.suggestions?.length ?? 0) > 0))
      const resegRunning = Boolean(rj && rj.status === 'running')
      if (pj && polishHasWork) {
        setSuggestions(pj.suggestions ?? [])
        if (pj.model) setPolishModel(pj.model)
        setPolishStage(pj.message || '')
        setPolishing(pj.status === 'running')
        setPolishOpen(true)
      } else {
        setPolishing(false)
        setPolishOpen(false)
        setSuggestions([])
      }
      const resegCancelledPartial = Boolean(rj && rj.status === 'cancelled' && (rj.sentences?.length ?? 0) > 0)
      if (rj && (rj.status === 'running' || resegCancelledPartial)) {
        setResegmenting(rj.status === 'running')
        setResegDone(false)
        setResegPreview({
          sentences: rj.sentences ?? [],
          before: rj.before || localSentences.length,
          after: rj.after ?? 0,
          model: rj.model,
        })
        setResegStage(rj.message || '')
        if (!polishHasWork) setResegOpen(true)
      } else {
        setResegmenting(false)
        setResegOpen(false)
        setResegPreview(null)
        setResegDone(false)
      }
      // 若多个 AI 任务同时在后台跑，给一条轻提示让用户知道（工具栏对应按钮均可一键切换查看）
      const runningCount = (pj?.status === 'running' ? 1 : 0) + (resegRunning ? 1 : 0) + (dj?.status === 'running' ? 1 : 0)
      if (runningCount >= 2) {
        setAiNotice('多项 AI 任务正在后台同时进行（纠错/断句/脱敏互不影响），点顶部对应按钮或右上角「后台任务」可切换查看。')
      }
    }
    void restore()
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, recordingId])

  async function stopResegment() {
    setResegStage('正在停止…')
    try {
      await api.cancelResegmentJob(projectId, recordingId)
    } catch (e) {
      onError(`停止失败：${String(e)}`)
    }
  }


  // override：用户点铅笔手改后的文字。采纳时用手改版，而不是模型原建议。
  /**
   * 直接改左栏原文并立刻保存。
   *
   * 和采纳 AI 建议不同：这是用户自己发现的问题，不产生 AI 建议记录，
   * 但要真的落盘（写新版本），否则一刷新就没了。
   * 乐观更新 + 失败回滚，跟其他地方保持一致。
   */
  async function editSentenceText(s: Sentence, text: string) {
    const next = text.trim()
    if (!next || next === s.text) return
    const snapshot = localSentences
    setLocalSentences((list) => list.map((x) => (x.id === s.id ? { ...x, text: next } : x)))
    try {
      const res = await api.updateSentence(projectId, recordingId, s.id, next, undefined, {
        advance_to: 1,
      })
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      setLocalSentences(snapshot)
      onError(`保存失败：${String(e).replace(/^Error:\s*/, '')}`)
    }
  }

  async function acceptSuggestion(item: PolishSuggestion, override?: string) {
    if (!localSentences.some((s) => s.id === item.sentence_id)) return
    const after = (override ?? item.after).trim() || item.after
    const snapshot = localSentences
    decidedRef.current.add(item.sentence_id)
    setSuggestions((list) => list.filter((x) => x.sentence_id !== item.sentence_id))
    setLocalSentences((list) =>
      list.map((x) => (x.id === item.sentence_id ? { ...x, text: after } : x)),
    )
    // 先告诉后端这条已处理，避免轮询把它当成新建议重新塞回列表。
    void api
      .dismissPolishSuggestion(projectId, recordingId, item.sentence_id)
      .catch(() => undefined)
    try {
      const res = await api.updateSentence(projectId, recordingId, item.sentence_id, after, undefined, {
        advance_to: 1,
        source: 'ai_polish',
      })
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      decidedRef.current.delete(item.sentence_id)
      setLocalSentences(snapshot)
      setSuggestions((list) => [...list, item].sort((a, b) => a.index - b.index))
      onError(`采纳失败：${String(e)}`)
    }
  }

  /**
   * 删除一整句（冗余碎片）。
   *
   * 只从逐字稿里去掉，音频保留——用户明确要求「删文字不删音频」，
   * 这样判断错了还能从版本历史里找回来，也不会动原始录音。
   */
  async function deleteSentenceById(s: Sentence) {
    await performDelete([s.id])
  }

  function dismissSuggestion(item: PolishSuggestion) {
    decidedRef.current.add(item.sentence_id)
    setSuggestions((list) => list.filter((x) => x.sentence_id !== item.sentence_id))
    void api
      .dismissPolishSuggestion(projectId, recordingId, item.sentence_id)
      .catch(() => undefined)
  }

  async function renameSpeaker(from: string, to: string) {
    const name = to.trim()
    if (!name || name === from) return
    const snapshot = localSentences
    setLocalSentences((list) => list.map((x) => (x.speaker === from ? { ...x, speaker: name } : x)))
    try {
      const res = await api.updateSpeakers(projectId, recordingId, { action: 'rename', from, to: name })
      setLocalSentences(res.sentences)
      if (res.speakers) setRoster(res.speakers)
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      setLocalSentences(snapshot)
      onError(`改名失败：${String(e)}`)
    }
  }

  async function mergeSpeaker(from: string, into: string) {
    if (!into) return
    const snapshot = localSentences
    setLocalSentences((list) => list.map((x) => (x.speaker === from ? { ...x, speaker: into } : x)))
    try {
      const res = await api.updateSpeakers(projectId, recordingId, { action: 'merge', from, into })
      setLocalSentences(res.sentences)
      if (res.speakers) setRoster(res.speakers)
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      setLocalSentences(snapshot)
      onError(`合并失败：${String(e)}`)
    }
  }

  // 点句子里的发言人标签：单击换下一位；Shift+点击把「同标签的连续一段」一起换。
  // 循环顺序 = 花名册 + 未标注，听录音时单手就能逐句纠错。
  async function cycleSentenceSpeaker(s: Sentence, batch: boolean) {
    // 只在真实发言人之间轮换，不再经过「未知（空）」。
    // 用户明确要求：点击就是在 Speaker 1 → 2 → 3 → 1 之间转，
    // 不要出现「点几下变回未标注」这种反直觉状态——录音里每句话
    // 总得有人说过，未标注不是一个有意义的选项。
    const base = speakers.length ? speakers : ['Speaker 1']
    const current = s.speaker ?? ''
    // 当前是空（历史数据没标注）时，从第一个开始
    const idx = base.indexOf(current)
    const next = base[(idx < 0 ? 0 : idx + 1) % base.length]
    let ids = [s.id]
    if (batch) {
      const i = localSentences.findIndex((x) => x.id === s.id)
      if (i >= 0) {
        let l = i
        let r = i
        while (l > 0 && (localSentences[l - 1].speaker ?? '') === current) l -= 1
        while (r < localSentences.length - 1 && (localSentences[r + 1].speaker ?? '') === current) r += 1
        ids = localSentences.slice(l, r + 1).map((x) => x.id)
      }
    }
    const snapshot = localSentences
    const idSet = new Set(ids)
    setLocalSentences((list) => list.map((x) => (idSet.has(x.id) ? { ...x, speaker: next } : x)))
    try {
      const res = await api.updateSpeakers(projectId, recordingId, {
        action: 'assign',
        sentence_ids: ids,
        speaker: next,
      })
      setLocalSentences(res.sentences)
      if (res.speakers) setRoster(res.speakers)
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      setLocalSentences(snapshot)
      onError(`改发言人失败：${String(e)}`)
    }
  }

  async function addSpeaker(nameArg?: string) {
    const name = (nameArg ?? newSpeakerName).trim()
    if (!name) return
    try {
      const res = await api.updateSpeakers(projectId, recordingId, { action: 'create', name })
      if (res.speakers) setRoster(res.speakers)
      setNewSpeakerName('')
      onError('')
    } catch (e) {
      onError(`新增发言人失败：${String(e)}`)
    }
  }

  /**
   * 从名单里删掉一个发言人。
   *
   * 只删名单，不动已经标了这个人的句子——用户删名字通常是因为建错了，
   * 不是想把已经分好的句子打回未标注。句子上的标注留着，还能再指派。
   * 如果句子还在用这个名字，提示一下数量，让用户知道发生了什么。
   */
  async function deleteSpeaker(name: string) {
    const used = localSentences.filter((s) => s.speaker === name).length
    const tip = used > 0
      ? `从名单删除「${name}」？\n\n还有 ${used} 句标着这个名字，它们会保留标注不动，你可以之后再把它们指派给别人。`
      : `从名单删除「${name}」？`
    if (!window.confirm(tip)) return
    try {
      const res = await api.updateSpeakers(projectId, recordingId, { action: 'delete', name })
      if (res.speakers) setRoster(res.speakers)
      onError('')
    } catch (e) {
      onError(`删除发言人失败：${String(e)}`)
    }
  }

  async function detectSpeakersNow() {
    if (detectingSpeakers) return
    const hasLabels = speakers.some((sp) => localSentences.some((s) => s.speaker === sp))
    if (hasLabels && !window.confirm('重新识别会覆盖当前发言人标注，并生成一个新版本。继续？')) return
    setDetectingSpeakers(true)
    try {
      // 人数不预先指定：声纹会自己在整段音频上判出有几个人。
      const res = await api.detectSpeakers(projectId, recordingId)
      setLocalSentences(res.sentences)
      setRoster(res.speakers)
      if (res.current) setVersion(res.current)
      if (res.detected <= 1) {
        // 判出 1 人可能是对的，分两种情况说清楚，不要让用户以为识别坏了：
        //   ① 整段音频就只有 1 人 → 正确结果
        //   ② 整段音频有 2 人，但这段转写里只有一个人连续说话 → 也是对的
        const audioK = res.audio_speakers || 0
        if (audioK > 1) {
          onError(
            `整段录音里识别出 ${audioK} 位发言人，但这段转写内容里只有 1 位在说话（另一位可能在这段之外，或者还没转写）。` +
              '继续转写更多内容后再识别一次，就能把两个人的句子分开。',
          )
        } else {
          onError(
            '这次识别出 1 位发言人，说明这段录音里只有一个人说话。' +
              '如果应该有两位，点「发言人」面板可以手动把句子改到另一个人身上。',
          )
        }
      } else {
        onError('')
      }
    } catch (e) {
      const msg = String(e).replace(/^Error:\s*/, '')
      // 声纹模型没下载是最常见的原因，直接引导去下载，而不是让用户对着
      // 「识别失败」发愁。
      if (msg.includes('声纹模型') || msg.includes('还没下载')) {
        onError('识别发言人需要先下载声纹模型（27MB）。到「设置 → 模型」里点「说话人声纹（CAM++）」下载。')
      } else {
        onError(`识别发言人失败：${msg}`)
      }
    } finally {
      setDetectingSpeakers(false)
    }
  }


  // ---------------------------------------------------------------- 合并对照
  //
  // 两种来源同时显示：
  //   绿色 = AI 自动断句合并（resegPreview 里的 source_ids）
  // 渲染成 MergeGroup，交给 MergeCompare 做左右对齐。

  const autoMergeGroups: MergeGroup[] = []
  if (resegPreview) {
    const byId = new Map(localSentences.map((s) => [s.id, s]))
    resegPreview.sentences.forEach((item) => {
      const ids = item.source_ids ?? []
      if (ids.length < 2) return
      // 源碎片若有增删导致组不再完整，跳过该过期组而不是偷偷少并一句（保证右栏预览与写入一致）
      if (ids.some((id) => !byId.has(id))) return
      const alive = ids.filter((id) => byId.has(id))
      autoMergeGroups.push({
        ids: alive,
        text: item.text,
        kind: 'auto',
        reason: 'AI 判断这几句是一个完整语气单位',
      })
    })
  }

  // 右侧改为对照/合并栏：同一时间只显示一种评审模式，避免三个面板抢位置。
  const reviewMode: 'polish' | 'merge' | null =
    resegOpen && (resegmenting || resegPreview)
      ? 'merge'
      : polishOpen && (polishing || suggestions.length > 0)
        ? 'polish'
        : null

  // 纠错右侧按句 id 对齐：AI 建议必须落在它对应的那一句右边。


  /** 接受一处合并：从「已排除」里拿掉。 */
  function acceptMergeGroup(g: MergeGroup) {
    if (g.kind !== 'auto') return
    setRejectedAuto((prev) => {
      const n = new Set(prev)
      n.delete(g.ids.join('|'))
      return n
    })
  }

  /** 拒绝一处合并：加进「已排除」，提交时跳过。 */
  function rejectMergeGroup(g: MergeGroup) {
    if (g.kind !== 'auto') return
    setRejectedAuto((prev) => new Set(prev).add(g.ids.join('|')))
  }

  /** 应用 AI 整理断句：默认全部提交，只有用户明确点 ✕ 的才排除。 */
  async function applyMerges() {
    const groups: string[][] = []
    autoMergeGroups.forEach((g) => {
      if (rejectedAuto.has(g.ids.join('|'))) return
      groups.push(g.ids)
    })
    if (groups.length === 0 || merging) return

    setMerging(true)
    try {
      const res = await api.mergeSentences(projectId, recordingId, groups)
      setLocalSentences(res.sentences)
      setMarks(res.redactions ?? [])
      if (res.current) setVersion(res.current)
      setRejectedAuto(new Set())
      setResegPreview(null)
      setResegOpen(false)
      onError('')
    } catch (e) {
      onError(`合并失败：${String(e)}`)
    } finally {
      setMerging(false)
    }
  }


  const speakers = [
    ...new Set([...roster, ...localSentences.map((s) => s.speaker).filter(Boolean)]),
  ] as string[]
  // 配色按句子里的出场顺序：与正文里看到的顺序一致，改名单也不会换色。
  const speakerOrder = [
    ...new Set([...localSentences.map((s) => s.speaker).filter(Boolean), ...roster]),
  ] as string[]

  // 声纹标签由后端实时增量归组下发（speaker_live 彩色标签 + speaker_checking 仅当前几句闪烁），
  // 不再给全文所有句子统一刷一个无差别的「声纹识别中」。

  /** 从当前选区取出句子内的字符区间（只统计文字，不含任何按钮）。 */
  function selectionRange(s: Sentence): { start: number; end: number } | null {
    return selectionRangeById(`stext-${s.id}`)
  }

  async   function markSelection(s: Sentence) {
    if (!redactMode || redactPreview) return
    const cat = categories.find((c) => c.id === activeCat && c.enabled)
    if (!cat) {
      onError('请先选择一个脱敏类别')
      return
    }
    const range = selectionRange(s)
    if (!range) return
    const original = s.text.slice(range.start, range.end)
    window.getSelection()?.removeAllRanges()

    // 乐观更新：先画上颜色，失败回滚（工程纪律三.3）。
    const snapshot = marks
    const temp: RedactionMark = {
      id: `tmp-${Date.now()}`,
      sentence_id: s.id,
      start: range.start,
      end: range.end,
      original,
      category_id: cat.id,
      category_name: cat.name,
      placeholder: cat.placeholder,
      color: cat.color,
    }
    setMarks((list) => [...list, temp])
    try {
      const res = await api.addRedactions(projectId, recordingId, [
        { sentence_id: s.id, start: range.start, end: range.end, category_id: cat.id },
      ])
      setMarks(res.marks)
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      setMarks(snapshot)
      onError(`标记失败：${String(e)}`)
    }
  }

  async function removeMark(mark: RedactionMark) {
    if (!redactMode) return
    const snapshot = marks
    setMarks((list) => list.filter((m) => m.id !== mark.id))
    try {
      const res = await api.deleteRedaction(projectId, recordingId, mark.id)
      setMarks(res.marks)
      setVersion(res.current || version)
      onError('')
    } catch (e) {
      setMarks(snapshot)
      onError(`移除标记失败：${String(e)}`)
    }
  }

  const redactSugKey = (x: { sentence_id: string; start: number; end: number }) =>
    `${x.sentence_id}:${x.start}:${x.end}`

  function applyRedactJob(job: api.RedactJob) {
    setAiSuggestions(job.suggestions ?? [])
    setRedactProgress({ processed: job.processed, total: job.total, message: job.message || '' })
    if (job.status === 'running') {
      setAiSuggesting(true)
      setRedactCancelling(job.message === '正在停止…')
      setAiError('')
    } else {
      setAiSuggesting(false)
      setRedactCancelling(false)
      setAiError(job.status === 'error' ? job.error || 'AI 脱敏失败' : '')
    }
  }

  async function suggestAiRedactions() {
    setRedactPreview(false)
    setAiError('')
    setAiSuggesting(true)
    try {
      const job = await api.suggestRedactions(projectId, recordingId)
      applyRedactJob(job)
    } catch (e) {
      setAiSuggesting(false)
      setAiError(String(e).replace(/^Error:\s*/, ''))
    }
  }

  // 脱敏轮询由 effect 托管：切走/退出脱敏面板只停前端轮询，后端任务继续后台跑；
  // 切回来重新挂载后由恢复逻辑拉取最新快照并自动接着轮询。
  useEffect(() => {
    if (!aiSuggesting) return
    let alive = true
    async function tick() {
      try {
        const job = await api.fetchRedactJob(projectId, recordingId)
        if (!alive) return
        applyRedactJob(job)
        if (job.status === 'running') timer = setTimeout(() => void tick(), 700)
      } catch {
        if (alive) timer = setTimeout(() => void tick(), 1500)
      }
    }
    let timer: ReturnType<typeof setTimeout> | undefined = setTimeout(() => void tick(), 400)
    return () => {
      alive = false
      if (timer) clearTimeout(timer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId, recordingId, aiSuggesting])

  async function stopRedactSuggestions() {
    setRedactCancelling(true)
    setRedactProgress((p) => (p ? { ...p, message: '正在停止…' } : { processed: 0, total: 0, message: '正在停止…' }))
    try {
      const job = await api.cancelRedactJob(projectId, recordingId)
      setRedactProgress({ processed: job.processed, total: job.total, message: job.message || '正在停止…' })
    } catch (e) {
      setRedactCancelling(false)
      onError(`停止脱敏识别失败：${String(e)}`)
    }
  }

  const redactReplacementOf = (x: RedactionSuggestion) => x.replacement ?? x.placeholder
  const redactReplacementLeaks = (x: RedactionSuggestion) =>
    Boolean(x.quote) && redactReplacementOf(x).includes(x.quote)

  function updateAiReplacement(key: string, value: string) {
    setAiSuggestions((list) => list.map((x) => (redactSugKey(x) === key ? { ...x, replacement: value } : x)))
  }

  async function acceptAiRedactions(items: RedactionSuggestion[]) {
    const safeItems = items.filter((x) => !redactReplacementLeaks(x))
    if (safeItems.length === 0) {
      onError('模糊说法不能包含原敏感词，请修改后再采纳')
      return
    }
    try {
      const res = await api.addRedactions(
        projectId,
        recordingId,
        safeItems.map((x) => ({
          sentence_id: x.sentence_id,
          start: x.start,
          end: x.end,
          category_id: x.category_id,
          replacement: redactReplacementOf(x),
        })),
        true, // 跳过与已有标记重叠的条目，不让一条重叠拖死整批采纳
      )
      setMarks(res.marks)
      if (res.current) setVersion(res.current)
      const keys = safeItems.map(redactSugKey)
      const done = new Set(keys)
      setAiSuggestions((list) => list.filter((x) => !done.has(redactSugKey(x))))
      // 同步从后端任务里移除，避免 700ms 后轮询又把已采纳的建议塞回来
      api.dismissRedactSuggestions(projectId, recordingId, keys).catch(() => null)
      onError('')
    } catch (e) {
      onError(`采纳 AI 建议失败：${String(e).replace(/^Error:\s*/, '')}`)
    }
  }

  function ignoreAiRedactions(items: RedactionSuggestion[]) {
    const keys = items.map(redactSugKey)
    const skip = new Set(keys)
    setAiSuggestions((list) => list.filter((x) => !skip.has(redactSugKey(x))))
    if (keys.length) api.dismissRedactSuggestions(projectId, recordingId, keys).catch(() => null)
  }

  function openCategoryPanel() {
    setCatDraft(categories.map((c) => ({ ...c })))
    setCatPanel((v) => !v)
  }

  async function saveCategories() {
    const snapshot = categories
    const cleaned = catDraft.map((c) => ({ ...c, name: c.name.trim() }))
    setCategories(cleaned)
    try {
      const cs = await api.updateRedactionCategories(projectId, cleaned)
      setCategories(cs)
      setActiveCat((prev) => (cs.some((c) => c.id === prev && c.enabled) ? prev : cs.find((c) => c.enabled)?.id || ''))
      setCatPanel(false)
      onError('')
    } catch (e) {
      setCategories(snapshot)
      onError(`保存类别失败：${String(e)}`)
    }
  }

  function renderText(s: Sentence) {
    return renderRedactedText(
      s.text,
      marks.filter((m) => m.sentence_id === s.id),
      redactMode,
      (m) => { void removeMark(m) },
      {
        pending: redactMode ? aiSuggestions.filter((x) => x.sentence_id === s.id) : [],
        preview: redactMode && redactPreview,
      },
    )
  }

  // 只有「一句都还没出来」时才用整页进度条挡住。
  // 曾经这里只看 status==='pending'，于是句子已经出来十几句了、界面还停在
  // 一个 0% 的进度条上——用户看到「0%」但不知道其实已经在出内容了。
  // 判断条件必须加上「有没有句子」，而不是只看状态。
  if ((transcribe.status === 'pending' || transcribe.status === 'loading') && localSentences.length === 0) {
    return (
      <div style={{ marginTop: 40, textAlign: 'center' }}>
        <div style={{ fontSize: 14, color: 'var(--text-secondary)', marginBottom: 12 }}>
          {transcribe.message || '正在准备转写…'}
        </div>
        <div style={{ width: '60%', margin: '0 auto', height: 8, background: 'var(--surface-sunken)', borderRadius: 4 }}>
          <div
            style={{ width: `${Math.max(2, transcribe.progress)}%`, height: 8, background: 'var(--primary)', borderRadius: 4, transition: 'width 300ms' }}
          />
        </div>
        <p style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 12 }}>
          首次使用需要先加载语音模型（约几十秒），加载完会立刻开始出句子。若长时间无进展，可点下方「停止等待」后手动重新启动。
        </p>
        <button
          onClick={async () => {
            try {
              await api.stopTranscribe(projectId, recordingId, true)
              onRetry()
            } catch (e) {
              onError(String(e))
            }
          }}
          style={{ fontSize: 12, padding: '5px 14px', marginTop: 4 }}
        >
          停止等待
        </button>
      </div>
    )
  }

  if (transcribe.status === 'error') {
    return (
      <div style={{ marginTop: 40, textAlign: 'center', color: 'var(--danger)', fontSize: 14 }}>
        <div style={{ marginBottom: 12 }}>转写失败：{transcribe.error}</div>
        <button
          onClick={() => void retryTranscribeNow()}
          style={{ fontSize: 13, padding: '6px 14px' }}
        >
          重新转写
        </button>
        <p style={{ fontSize: 12, color: 'var(--text-muted)', marginTop: 10 }}>
          如果是模型缺失或下载失败，可先在「设置」里下载对应模型再重试。
        </p>
      </div>
    )
  }

  if (transcribe.status === 'done' && localSentences.length === 0) {
    return <div style={{ marginTop: 40, textAlign: 'center', color: 'var(--text-faint)' }}>未识别到任何句子</div>
  }

  return (
    <div style={{ display: 'flex', gap: 20, height: '100%', minHeight: 0, position: 'relative' }}>
      <div style={{ display: 'flex', flexDirection: 'column', flex: 1, minWidth: 0, minHeight: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
          <h2 style={{ fontSize: 16, margin: 0 }}>{recording.name}</h2>
          <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>{localSentences.length} 句</span>
          {version && (
            <span style={{ fontSize: 11, color: 'var(--text-secondary)', background: 'var(--info-soft)', borderRadius: 10, padding: '2px 8px' }}>
              v{version}
            </span>
          )}
          {/* 编码模式不给编辑入口，正文自然只读，不需要写“正文只读”声明 */}
          {recording.source === 'transcript' && (
            <button
              onClick={() => void reparseRecording()}
              title="按最新规则重新解析这份逐字稿（不用重新导入文件）"
              style={{ fontSize: 11, padding: '2px 8px', borderRadius: 6, border: '1px solid var(--line-strong)', background: 'var(--surface)', cursor: 'pointer', color: 'var(--primary)' }}
            >
              重新解析
            </button>
          )}
          <button
            onClick={() => void saveExport(projectId, recordingId, 'md', version || undefined, onError)}
            title="导出为 Markdown"
            aria-label="导出为 Markdown"
            className="export-tag"
          >
            MD
          </button>
          <button
            onClick={() => void saveExport(projectId, recordingId, 'json', version || undefined, onError)}
            title="导出为 JSON"
            aria-label="导出为 JSON"
            className="export-tag"
          >
            JSON
          </button>
          <button
            onClick={() => setShowHistory((v) => !v)}
            title={showHistory ? '收起版本历史' : '版本历史'}
            aria-label="版本历史"
            style={{ ...ICON_BTN, background: showHistory ? 'var(--info-soft)' : 'var(--surface)' }}
          >
            <HistoryIcon />
          </button>
          <span style={{ marginLeft: 'auto' }} />
          {!coding && (
            <>
          <button
            onClick={() => {
              if (polishing || suggestions.length > 0) { setPolishOpen(true); setResegOpen(false) }
              else void runPolish()
            }}
            disabled={
              llmReady === false ||
              llmDownloading ||
              (transcribe.status !== 'done' && transcribe.status !== 'stopped')
            }
            style={{
              fontSize: 12,
              padding: '4px 10px',
              background: polishOpen ? 'var(--info-soft)' : 'var(--surface)',
              border: `1px solid ${polishOpen ? 'var(--primary-line)' : 'var(--line-strong)'}`,
              color: llmReady === false ? 'var(--text-muted)' : 'var(--primary)',
              borderRadius: 4,
              cursor: llmReady === false || llmDownloading ? 'not-allowed' : 'pointer',
            }}
            title={
              llmReady === false
                ? '本机未安装 AI 运行时（llama-cpp-python），请重新运行启动器安装'
                : llmDownloaded === false
                  ? '模型还没下载：点击会先在后台下载，完成后就能用'
                  : '用本地大模型纠错：只给建议，逐句采纳后才改正文；首次使用需下载模型'
            }
          >
            {polishing ? `AI 分析中 ${suggestions.length} 条…` : llmDownloading ? '模型下载中…' : 'AI 纠错'}
          </button>
          <button
            onClick={() => {
              if (resegmenting || resegDone || resegPreview) { setResegOpen(true); setPolishOpen(false) }
              else void runResegment()
            }}
            disabled={
              llmReady === false ||
              llmDownloading ||
              (transcribe.status !== 'done' && transcribe.status !== 'stopped')
            }
            style={{
              fontSize: 12,
              padding: '4px 10px',
              background: 'var(--surface)',
              border: '1px solid var(--line-strong)',
              color: llmReady === false ? 'var(--text-muted)' : 'var(--primary)',
              borderRadius: 4,
              cursor:
                llmReady === false || llmDownloading || transcribe.status !== 'done'
                  ? 'not-allowed'
                  : 'pointer',
            }}
            title={
              llmReady === false
                ? '本机未安装 AI 运行时（llama-cpp-python），请重新运行启动器安装'
                : llmDownloaded === false
                  ? '模型还没下载：点击会先在后台下载，完成后就能用'
                  : '把按停顿切碎的片段交给本地 AI，合并成人类能读懂的句子；只给预览，确认后才写入'
            }
          >
            {resegmenting ? 'AI 整理中…' : llmDownloading ? '模型下载中…' : 'AI 整理断句'}
          </button>
            </>
          )}
          {/* 编码模式下正文天然是脱敏后的稿子，不提供脱敏入口 */}
          {!coding && (
            <button
              onClick={() => setRedactMode((v) => !v)}
              className="text-tool"
              style={{
                background: redactMode ? 'var(--warning-soft)' : 'var(--surface)',
                borderColor: redactMode ? 'var(--warning)' : aiSuggesting ? 'var(--primary)' : 'var(--line-strong)',
                color: redactMode ? 'var(--warning)' : aiSuggesting ? 'var(--primary)' : 'var(--text-secondary)',
              }}
              title={aiSuggesting && !redactMode ? 'AI 脱敏正在后台识别中，点击打开查看实时进度与建议' : '进入脱敏态：选中文字即可标记；AI 识别只给建议，确认后写入，导出时替换为占位符'}
            >
              {redactMode ? '退出脱敏' : aiSuggesting ? '脱敏（识别中）' : '脱敏'}
            </button>
          )}

          {/* 全局工具：发言人管理、多句合并。都是图标，文字退到 hover。
              句内“点胶囊换下一位发言人”在正文行里，不在这里——那是句内交互。 */}
          {!coding &&
            (transcribe.status === 'done' || transcribe.status === 'stopped') &&
            localSentences.length > 0 && (
            <>
              <span className="tool-sep" />
              {recording.source !== 'transcript' && (
                <button
                  className="text-tool"
                  onClick={() => {
                    if (!window.confirm('将用当前设置的转写模型重新识别整段录音，覆盖现在的转写稿。旧稿仍保留在版本历史里。确定继续吗？')) return
                    void retryTranscribeNow()
                  }}
                  title="用当前设置里的转写模型重新识别整段录音，覆盖现有转写稿；旧稿可在版本历史中找回"
                >
                  重新转写
                </button>
              )}
              <button
                className="text-tool"
                onClick={() => setSpeakerPanelOpen((v) => !v)}
                title="新增 / 改名 / 并入发言人，或按音色重新识别"
                style={speakerPanelOpen ? { background: 'var(--info-soft)', borderColor: 'var(--primary-line)', color: 'var(--primary)' } : undefined}
              >
                发言人
              </button>
              <button
                className="text-tool"
                onClick={() => {
                  const next = !selectMode
                  setSelectMode(next)
                  setPickedIds(new Set())
                  setLastPickedIndex(null)
                  if (next) setEditingId(null)
                }}
                title="勾选多句一次性删除（支持 Shift 连选、Delete 键删除、Esc 退出）；删除不弹窗，可撤销"
                style={selectMode ? { background: 'var(--danger-soft, var(--info-soft))', borderColor: 'var(--danger-line)', color: 'var(--danger)' } : undefined}
              >
                {selectMode ? '退出选择' : '批量删除'}
              </button>
            </>
          )}
        </div>

        {/* 发言人管理浮层：从工具栏图标调出，不在正文流里，AI 提示条出现也不会推着它跑 */}
{speakerPanelOpen && !coding && (
          <SpeakerPanel
            speakers={speakers}
            order={speakerOrder}
            onRename={(from, to) => { void renameSpeaker(from, to) }}
            onMerge={(from, into) => { void mergeSpeaker(from, into) }}
            onCreate={(name) => { void addSpeaker(name) }}
            onDelete={(name) => { void deleteSpeaker(name) }}
            onDetect={() => { void detectSpeakersNow() }}
            detecting={detectingSpeakers}
            detectDisabled={localSentences.length < 3}
            onClose={() => setSpeakerPanelOpen(false)}
          />
        )}
        {((polishing && !polishOpen) ||
          (resegPreview && !resegOpen && (resegmenting || resegDone))) && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 8,
              marginBottom: 8,
              padding: '6px 10px',
              border: '1px solid var(--info)',
              background: 'var(--info)',
              borderRadius: 6,
              fontSize: 12,
              color: 'var(--primary)',
            }}
          >
            <span style={{ flex: 1 }}>
              {polishing
                ? `AI 纠错在后台运行：${polishStage || '处理中…'}`
                : resegmenting
                  ? `AI 整理断句在后台运行：${resegStage || '处理中…'}`
                  : `AI 整理断句已完成：${resegPreview?.before ?? 0} 句 → ${resegPreview?.after ?? 0} 句`}
            </span>
            <button
              onClick={() => {
                if (polishing) { setPolishOpen(true); setResegOpen(false) }
                else { setResegOpen(true); setPolishOpen(false) }
              }}
              style={{ fontSize: 11, padding: '2px 8px' }}
            >
              {polishing ? '查看建议' : resegDone ? '查看结果' : '查看进度'}
            </button>
            {polishing ? (
              <button
                onClick={() => void stopPolish()}
                style={{ fontSize: 11, padding: '2px 8px', color: 'var(--danger)' }}
              >
                停止
              </button>
            ) : resegmenting ? (
              <button
                onClick={() => void stopResegment()}
                style={{ fontSize: 11, padding: '2px 8px', color: 'var(--danger)' }}
              >
                停止
              </button>
            ) : null}
          </div>
        )}

        {llmReady === false && (
          <div
            style={{
              fontSize: 12,
              color: 'var(--warning)',
              background: 'var(--warning)',
              border: '1px solid var(--warning)',
              borderRadius: 6,
              padding: '6px 10px',
              marginBottom: 8,
            }}
          >
            AI 纠错 / AI 整理断句需要本地运行时（llama-cpp-python）：请重新运行一次启动器安装组件后重启。
          </div>
        )}

        {aiNotice && (
          <div
            style={{
              fontSize: 12,
              color: 'var(--primary)',
              background: 'var(--info-soft)',
              border: '1px solid var(--info)',
              borderRadius: 6,
              padding: '6px 10px',
              marginBottom: 8,
            }}
          >
            {aiNotice}
            {llmDownloading && ` 下载中 ${Math.max(1, llmJob?.progress ?? 0)}%`}
          </div>
        )}

        {(transcribe.status === 'loading' ||
          transcribe.status === 'transcribing' ||
          transcribe.status === 'postprocessing' ||
          transcribe.status === 'stopped') && (
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 10,
              fontSize: 12,
              color: transcribe.status === 'stopped' ? 'var(--text-secondary)' : 'var(--primary)',
              background: transcribe.status === 'stopped' ? 'var(--surface-sunken)' : 'var(--info-soft)',
              border: `1px solid ${transcribe.status === 'stopped' ? 'var(--line)' : 'var(--info)'}`,
              borderRadius: 6,
              padding: '6px 10px',
              marginBottom: 8,
            }}
          >
            <span style={{ flex: 1 }}>
              {transcribe.status === 'loading'
                ? `${transcribe.message || '正在加载语音模型'}，加载完会立刻开始出句子`
                : transcribe.status === 'stopped'
                  ? `已停止 · 已出 ${localSentences.length} 句，可从断点继续`
                  : transcribe.status === 'postprocessing'
                    // 转写已经结束，句子齐了，正在自动整理。明确说「不用等/不用点停止」，
                    // 否则用户看到进度没到 100 会以为还得自己动手。
                    ? `句子已全部转出（${localSentences.length} 句），正在自动整理 ${transcribe.progress}%`
                    : `正在转写 ${transcribe.progress}% · 已出 ${localSentences.length} 句`}
              {transcribe.message && transcribe.status !== 'loading' ? ` · ${transcribe.message}` : ''}
              {transcribe.status === 'transcribing'
                ? '。现在就能先改，后面的句子会继续追加，不会覆盖你的修改。'
                : ''}
            </span>
            {(transcribe.status === 'loading' ||
              transcribe.status === 'transcribing' ||
              transcribe.status === 'postprocessing') && (
              <button
                onClick={async () => {
                  const stopping = (transcribe.message || '').startsWith('正在停止')
                  try {
                    await api.stopTranscribe(projectId, recordingId, stopping)
                    onRetry()
                  } catch (e) {
                    onError(String(e))
                  }
                }}
                title={transcribe.message?.startsWith('正在停止') ? '后台仍在收尾，点击立即强制停止' : '停止转写，已转出的句子会保留，之后可以继续'}
                style={{
                  flexShrink: 0,
                  fontSize: 12,
                  padding: '3px 12px',
                  borderRadius: 6,
                  border: '1px solid var(--line-strong)',
                  background: 'var(--surface)',
                  color: 'var(--text-secondary)',
                  cursor: 'pointer',
                }}
              >
                {transcribe.message?.startsWith('正在停止') ? '正在停止…（再点强制）' : '停止'}
              </button>
            )}
            {transcribe.status === 'stopped' && (
              <>
              <button
                onClick={async () => {
                  try {
                    const r = await api.resumeTranscribe(projectId, recordingId)
                    if (r.resumed_from && r.resumed_from > 0) {
                      onError('') // 清掉旧错误
                    }
                    onRetry()
                  } catch (e) {
                    onError(`继续转写失败：${String(e)}`)
                  }
                }}
                title="从上次停下的位置继续，已转出的句子不会重复；若还没有句子则从头开始"
                style={{
                  flexShrink: 0,
                  fontSize: 12,
                  padding: '3px 12px',
                  borderRadius: 6,
                  border: '1px solid var(--primary)',
                  background: 'var(--primary)',
                  color: 'var(--text-on-primary)',
                  cursor: 'pointer',
                }}
              >
                {localSentences.length > 0 ? '继续转写' : '重新启动转写'}
              </button>
              {localSentences.length > 0 && (
                <button
                  onClick={() => void retryTranscribeNow()}
                  title="从头重新转写，覆盖当前结果（旧稿保留在版本历史）"
                  style={{ flexShrink: 0, fontSize: 12, padding: '3px 12px' }}
                >
                  重新转写
                </button>
              )}
              </>
            )}
          </div>
        )}

        {detail?.recording.source === 'transcript' ? (
          <div style={{ fontSize: 11, color: 'var(--text-muted)', background: 'var(--surface-sunken)', borderRadius: 6, padding: '6px 10px', marginBottom: 10 }}>
            逐字稿条目（无音轨）· 时间戳与发言人保留，可正常编码与分析
          </div>
        ) : (
          <TranscriptAudio
            audioRef={audioRef}
            audioUrl={api.audioUrl(projectId, recordingId)}
            onTimeUpdate={player.onTimeUpdate}
          />
        )}

        {redactMode && (
          <div style={{ marginBottom: 10, fontSize: 12 }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 }}>
              <span style={{ color: 'var(--warning)' }}>脱敏类别：</span>
              {categories
                .filter((c) => c.enabled)
                .map((c) => (
                  <button
                    key={c.id}
                    onClick={() => setActiveCat(c.id)}
                    style={{
                      fontSize: 12,
                      padding: '2px 10px',
                      borderRadius: 12,
                      background: activeCat === c.id ? `${c.color}22` : 'var(--surface)',
                      color: activeCat === c.id ? c.color : 'var(--text-secondary)',
                      border: `1px solid ${activeCat === c.id ? c.color : 'var(--line-strong)'}`,
                    }}
                    title={c.placeholder}
                  >
                    {c.name}
                  </button>
                ))}
              <button onClick={openCategoryPanel} style={{ fontSize: 12, padding: '2px 10px', color: 'var(--text-secondary)' }}>
                {catPanel ? '收起类别管理' : '管理类别'}
              </button>
              <button
                onClick={() => void suggestAiRedactions()}
                disabled={aiSuggesting || llmReady === false}
                title={
                  llmReady === false
                    ? 'AI 运行时未安装，请先运行启动器安装组件'
                    : '多批并发扫描，边扫边在正文用虚线标出建议；切到别的录音也会继续在后台跑'
                }
                style={{ fontSize: 12, padding: '2px 10px', color: llmReady === false ? 'var(--text-faint)' : 'var(--primary)' }}
              >
                {aiSuggesting
                  ? `AI 识别中 ${redactProgress?.processed ?? 0}/${redactProgress?.total || '…'}`
                  : redactProgress?.message.startsWith('已停止') ? '继续识别（从断点）' : 'AI 识别敏感信息'}
              </button>
              {aiSuggesting && (
                <button
                  onClick={() => void stopRedactSuggestions()}
                  disabled={redactCancelling}
                  style={{ fontSize: 12, padding: '2px 10px', color: 'var(--danger)', borderColor: 'var(--danger-line)' }}
                >
                  {redactCancelling ? '正在停止…' : '停止识别'}
                </button>
              )}
              <button
                onClick={() => setRedactPreview((v) => !v)}
                disabled={!redactPreview && marks.length === 0}
                title={marks.length === 0 ? '先手动标记或采纳 AI 建议后，可预览导出时的占位符替换效果' : '查看已确认标记被替换成占位符后的效果'}
                style={{
                  fontSize: 12,
                  padding: '2px 10px',
                  color: redactPreview ? 'var(--warning)' : marks.length ? 'var(--text-secondary)' : 'var(--text-faint)',
                  borderColor: redactPreview ? 'var(--warning)' : 'var(--line-strong)',
                  background: redactPreview ? 'var(--warning-soft)' : 'var(--surface)',
                }}
              >
                {redactPreview ? '退出预览' : '预览替换效果'}
              </button>
              <span style={{ color: 'var(--text-muted)', fontSize: 11 }}>
                {redactPreview
                  ? '预览中：已标记处显示为模糊说法，原文已遮蔽（退出预览可继续划词标记）'
                  : '选中文字即标记；点实线底纹移除；虚线底纹为待确认建议'}
              </span>
            </div>

            {llmReady === false && (
              <div style={{ marginTop: 6, fontSize: 11, color: 'var(--warning)' }}>
                AI 智能脱敏需要本地 AI 运行时（llama-cpp-python）：请重新运行一次启动器安装组件。
              </div>
            )}

            {redactProgress && (aiSuggesting || redactProgress.message) && (
              <div style={{ marginTop: 6, fontSize: 11, color: aiSuggesting ? 'var(--primary)' : 'var(--text-muted)' }}>
                <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                  <span>{redactProgress.message || '正在扫描…'}</span>
                  {redactProgress.total > 0 && (
                    <span>{Math.min(100, Math.round((redactProgress.processed / redactProgress.total) * 100))}%</span>
                  )}
                </div>
                {aiSuggesting && redactProgress.total > 0 && (
                  <div style={{ marginTop: 4, height: 4, borderRadius: 2, background: 'var(--surface-sunken)', overflow: 'hidden' }}>
                    <div
                      style={{
                        width: `${Math.min(100, Math.round((redactProgress.processed / redactProgress.total) * 100))}%`,
                        height: '100%',
                        background: 'var(--primary)',
                        transition: 'width .3s ease',
                      }}
                    />
                  </div>
                )}
              </div>
            )}

            {aiError && (
              <div style={{ marginTop: 6, fontSize: 11, color: 'var(--danger)' }}>
                {aiError}
              </div>
            )}

            {aiSuggestions.length > 0 && (
              <div
                style={{
                  marginTop: 8,
                  border: '1px solid var(--warning)',
                  background: 'var(--warning-soft)',
                  borderRadius: 8,
                  padding: 10,
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
                  <span style={{ fontSize: 12, color: 'var(--text-primary)', fontWeight: 600 }}>
                    AI 已找到 {aiSuggestions.length} 处待确认敏感信息
                  </span>
                  <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>用模糊说法改写敏感词，可逐条修改；采纳后才写入</span>
                  <button
                    onClick={() => void acceptAiRedactions(aiSuggestions)}
                    style={{ marginLeft: 'auto', fontSize: 11, padding: '2px 8px' }}
                  >
                    全部采纳
                  </button>
                  <button
                    onClick={() => ignoreAiRedactions(aiSuggestions)}
                    style={{ fontSize: 11, padding: '2px 8px' }}
                  >
                    清空列表
                  </button>
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6, maxHeight: 260, overflowY: 'auto' }}>
                  {aiSuggestions.map((item) => {
                    const sk = redactSugKey(item)
                    const leaks = redactReplacementLeaks(item)
                    return (
                    <div
                      key={sk}
                      style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12 }}
                    >
                      <span style={{ color: 'var(--text-muted)', fontSize: 11, flexShrink: 0 }}>
                        第 {item.index + 1} 句
                      </span>
                      <span
                        onClick={() => document.getElementById(`sentence-${item.sentence_id}`)?.scrollIntoView({ block: 'center' })}
                        title="点击跳到正文对应句子"
                        style={{ color: 'var(--danger)', background: 'var(--danger-soft)', borderRadius: 3, padding: '0 4px', cursor: 'pointer', flexShrink: 0 }}
                      >
                        {item.quote}
                      </span>
                      <span style={{ color: 'var(--text-muted)', fontSize: 11, flexShrink: 0 }}>→</span>
                      <input
                        value={redactReplacementOf(item)}
                        onChange={(e) => updateAiReplacement(sk, e.target.value)}
                        title={leaks ? '模糊说法不能包含原敏感词' : '可直接修改为更贴合上下文的模糊说法'}
                        aria-label="模糊替换说法"
                        style={{
                          flex: '1 1 auto', minWidth: 100, fontSize: 12, padding: '2px 6px',
                          border: `1px solid ${leaks ? 'var(--danger)' : 'var(--line-strong)'}`,
                          borderRadius: 4, background: 'var(--surface)',
                        }}
                      />
                      <button
                        disabled={leaks}
                        onClick={() => void acceptAiRedactions([item])}
                        title={leaks ? '不能包含原敏感词' : '采纳这条模糊替换'}
                        style={{ marginLeft: 'auto', fontSize: 11, padding: '1px 8px', opacity: leaks ? 0.45 : 1, cursor: leaks ? 'not-allowed' : 'pointer' }}
                      >
                        采纳
                      </button>
                      <button
                        onClick={() => ignoreAiRedactions([item])}
                        style={{ fontSize: 11, padding: '1px 8px' }}
                      >
                        忽略
                      </button>
                    </div>
                    )
                  })}
                </div>
              </div>
            )}

            {catPanel && (
              <div style={{ marginTop: 8, padding: 10, border: '1px solid var(--line)', borderRadius: 8, background: 'var(--surface-hover)' }}>
                {catDraft.map((c, i) => (
                  <div key={c.id} style={{ display: 'flex', gap: 6, alignItems: 'center', marginBottom: 6 }}>
                    <input
                      value={c.name}
                      onChange={(e) => setCatDraft((list) => list.map((x, j) => (j === i ? { ...x, name: e.target.value } : x)))}
                      placeholder="类别名"
                      style={{ width: 110, fontSize: 12, padding: '2px 6px' }}
                    />
                    <input
                      value={c.placeholder}
                      onChange={(e) => setCatDraft((list) => list.map((x, j) => (j === i ? { ...x, placeholder: e.target.value } : x)))}
                      placeholder="模糊代称，如「某人」"
                      title="导出时把敏感词替换成这段自然模糊的说法，不要用 [人名] 之类方括号标签"
                      style={{ width: 150, fontSize: 12, padding: '2px 6px' }}
                    />
                    <input
                      type="color"
                      value={c.color}
                      onChange={(e) => setCatDraft((list) => list.map((x, j) => (j === i ? { ...x, color: e.target.value } : x)))}
                      style={{ width: 30, height: 24, padding: 0, border: 'none', background: 'none' }}
                    />
                    <label style={{ display: 'flex', alignItems: 'center', gap: 3, color: 'var(--text-secondary)', fontSize: 11 }}>
                      <input
                        type="checkbox"
                        checked={c.enabled}
                        onChange={(e) => setCatDraft((list) => list.map((x, j) => (j === i ? { ...x, enabled: e.target.checked } : x)))}
                      />
                      启用
                    </label>
                    <button
                      onClick={() => setCatDraft((list) => list.filter((_, j) => j !== i))}
                      disabled={catDraft.length <= 1}
                      style={{ fontSize: 11, padding: '1px 8px', color: 'var(--danger)' }}
                    >
                      删除
                    </button>
                  </div>
                ))}
                <div style={{ display: 'flex', gap: 8 }}>
                  <button
                    onClick={() =>
                      setCatDraft((list) => [
                        ...list,
                        { id: `c${Date.now()}`, name: '', placeholder: '', color: 'var(--success)', enabled: true },
                      ])
                    }
                    style={{ fontSize: 12, padding: '3px 10px' }}
                  >
                    新增类别
                  </button>
                  <button onClick={() => void saveCategories()} style={{ fontSize: 12, padding: '3px 12px', background: 'var(--primary)', color: 'var(--surface)', border: 'none', borderRadius: 4 }}>
                    保存类别
                  </button>
                  <span style={{ color: 'var(--text-muted)', fontSize: 11 }}>模糊代称留空时自动用「某＋类别名」；AI 会按上下文生成更贴合的模糊说法（如「美国某政治人物」），此处是手动标记或兜底用语</span>
                </div>
              </div>
            )}
          </div>
        )}


        
        <div style={{ display: 'flex', gap: 16, flex: 1, minHeight: 0 }}>
        {reviewMode === 'polish' ? (
<PolishCompare
            sentences={localSentences}
            suggestions={suggestions}
            order={speakerOrder}
            polishing={polishing}
            stage={polishStage}
            onSeek={seek}
            onSpeakerClick={(s, batch) => { void cycleSentenceSpeaker(s, batch) }}
            onAccept={(sug, override) => { void acceptSuggestion(sug, override) }}
            onDismiss={dismissSuggestion}
            onEditSentence={(s, text) => editSentenceText(s, text)}
            renderText={renderText}
            onClose={() => setPolishOpen(false)}
            onStop={() => { void stopPolish() }}
            onDelete={(s) => { void deleteSentenceById(s) }}
          />
        ) : reviewMode === 'merge' ? (
          <MergeCompare
            sentences={localSentences}
            groups={autoMergeGroups}
            order={speakerOrder}
            busy={merging}
            stage={resegStage}
            onSeek={seek}
            onSpeakerClick={(s, batch) => { void cycleSentenceSpeaker(s, batch) }}
            onAccept={acceptMergeGroup}
            onReject={rejectMergeGroup}
            rejected={rejectedAuto}
            onApply={() => { void applyMerges() }}
            onClose={() => { setResegOpen(false); setPolishOpen(false) }}
            resegmenting={resegmenting}
            resegDone={resegDone}
            onStop={() => { void stopResegment() }}
            onResume={() => { void runResegment() }}
          />
        ) : (
          <>
        {selectMode && !reviewMode && (
          <div
            style={{
              display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
              padding: '8px 12px', marginBottom: 8, borderRadius: 8,
              background: 'var(--surface-sunken)', border: '1px solid var(--line-strong)', fontSize: 12,
            }}
          >
            <span style={{ fontWeight: 600 }}>已选 {pickedIds.size} 句</span>
            <button
              type="button"
              onClick={() => setPickedIds(new Set(localSentences.map((s) => s.id)))}
              style={{ fontSize: 12, padding: '2px 10px' }}
            >
              全选
            </button>
            <button
              type="button"
              disabled={pickedIds.size === 0}
              onClick={() => { setPickedIds(new Set()); setLastPickedIndex(null) }}
              style={{ fontSize: 12, padding: '2px 10px' }}
            >
              清空
            </button>
            <span style={{ color: 'var(--text-muted)', fontSize: 11 }}>
              点句子勾选，Shift + 点击连选一段，Delete 键删除，Esc 退出
            </span>
            <div style={{ marginLeft: 'auto', display: 'flex', gap: 8 }}>
              <button
                type="button"
                onClick={() => { setSelectMode(false); setPickedIds(new Set()) }}
                style={{ fontSize: 12, padding: '3px 10px' }}
              >
                取消
              </button>
              <button
                type="button"
                disabled={pickedIds.size === 0 || batchDeleting || pickedIds.size >= localSentences.length}
                title={pickedIds.size >= localSentences.length ? '至少保留一句，不能全部删除' : '直接删除所选句子（不弹确认框），删后可点「撤销」恢复'}
                onClick={() => void performDelete(Array.from(pickedIds))}
                style={{
                  fontSize: 12, padding: '3px 12px', borderRadius: 6, border: '1px solid var(--danger-line)',
                  background: pickedIds.size === 0 || batchDeleting ? 'var(--surface-sunken)' : 'var(--danger)',
                  color: pickedIds.size === 0 || batchDeleting ? 'var(--text-muted)' : 'var(--text-on-primary, #fff)',
                  cursor: pickedIds.size === 0 || batchDeleting ? 'not-allowed' : 'pointer',
                }}
              >
                {batchDeleting ? '正在删除…' : `删除所选（${pickedIds.size}）`}
              </button>
            </div>
          </div>
        )}
        {undoInfo && !selectMode && (
          <div
            style={{
              display: 'flex', alignItems: 'center', gap: 10,
              padding: '6px 12px', marginBottom: 8, borderRadius: 8,
              background: 'var(--info-soft)', border: '1px solid var(--info-line)', fontSize: 12,
            }}
          >
            <span>{undoInfo.label}</span>
            <button
              type="button"
              disabled={batchDeleting || !undoInfo.prevVersion}
              onClick={() => void undoLastDelete()}
              style={{
                fontSize: 12, padding: '1px 10px', borderRadius: 4,
                border: '1px solid var(--primary-line)', background: 'var(--surface)',
                color: 'var(--primary)', cursor: 'pointer', fontWeight: 600,
              }}
            >
              {batchDeleting ? '处理中…' : '撤销'}
            </button>
            <span style={{ color: 'var(--text-muted)', fontSize: 11 }}>也可在「版本历史」里随时恢复旧版本</span>
            <button
              type="button"
              aria-label="关闭删除提示"
              onClick={() => setUndoInfo(null)}
              style={{ marginLeft: 'auto', border: 'none', background: 'none', cursor: 'pointer', color: 'var(--text-muted)', fontSize: 13 }}
            >
              ×
            </button>
          </div>
        )}
<TranscriptList
          sentences={localSentences}
          activeId={activeId}
          onPlayPressStart={player.playPressStart}
          onPlayPressEnd={player.playPressEnd}
          onPlayPressCancel={player.playPressCancel}
          onRowClick={(s, e) => {
            if (selectMode) {
              const selectedText = window.getSelection()?.toString() || ''
              if (selectedText.trim()) return // 正在划选文字时不误触发勾选
              toggleSentencePick(s, Boolean(e?.shiftKey))
              return
            }
            setActiveId(s.id)
            coding?.selectSentence(s.id)
          }}
          rowStyle={(s, active) => {
            const picked = selectMode && pickedIds.has(s.id)
            return {
              background: picked ? 'var(--info-soft)' : active ? 'var(--primary-soft)' : 'transparent',
              borderLeft: picked ? '3px solid var(--danger)' : active ? '3px solid var(--primary)' : '3px solid transparent',
              cursor: selectMode ? 'pointer' : undefined,
            }
          }}
          renderBody={(s) => (
                  editingId === s.id ? (
                    <div className="transcript-edit" onClick={(e) => e.stopPropagation()}>
                      <textarea
                        autoFocus
                        value={draft}
                        onChange={(e) => setDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Escape') setEditingId(null)
                          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void saveEdit(s)
                        }}
                        style={{ width: '100%', fontSize: 14, lineHeight: 1.6, minHeight: 58, boxSizing: 'border-box' }}
                      />
                      <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                        <select
                          value={draftSpeaker}
                          onChange={(e) => setDraftSpeaker(e.target.value)}
                          style={{ fontSize: 12, padding: '2px 6px', width: 190 }}
                        >
                          <option value="">未标注</option>
                          {speakers.map((sp) => (
                            <option key={sp} value={sp}>
                              {sp}
                            </option>
                          ))}
                          {draftSpeaker && !speakers.includes(draftSpeaker) && (
                            <option value={draftSpeaker}>{draftSpeaker}</option>
                          )}
                        </select>
                        <span style={{ fontSize: 11, color: 'var(--text-faint)' }}>没有想要的？先在顶部「+ 新增发言人」</span>
                        <button onClick={() => void saveEdit(s)} style={{ fontSize: 12, padding: '3px 12px' }}>
                          保存
                        </button>
                        <button onClick={() => setEditingId(null)} style={{ fontSize: 12, padding: '3px 12px' }}>
                          取消
                        </button>
                      </div>
                    </div>
                  ) : (
<SentenceLine
                      sentence={s}
                      order={speakerOrder}
                      leading={selectMode ? (
                        <input
                          type="checkbox"
                          checked={pickedIds.has(s.id)}
                          aria-label={`选择第 ${s.index + 1} 句`}
                          onClick={(e) => { e.preventDefault(); e.stopPropagation(); toggleSentencePick(s, e.shiftKey) }}
                          onChange={() => undefined}
                          style={{ width: 16, height: 16, margin: '3px 2px 0 0', flexShrink: 0, accentColor: 'var(--danger)', cursor: 'pointer' }}
                        />
                      ) : undefined}
                      speakerTitle={
                        s.speaker_live
                          ? '声纹实时归组（全部识别完成后会自动校准为最终 Speaker 编号）'
                          : s.speaker_checking
                            ? '正在为这一句提取声纹…'
                            : '点一下换下一位发言人；Shift + 点击把这一整段同标签的句子一起换'
                      }
                      speakerPending={Boolean(s.speaker_checking)}
                      speakerPendingText="提取中"
                      badge={
                        s.review_checking ? (
                          <span
                            style={{
                              fontSize: 10, color: 'var(--primary)', background: 'var(--info-soft)',
                              border: '1px solid var(--info-line)', borderRadius: 4, padding: '1px 5px',
                              alignSelf: 'flex-start', whiteSpace: 'nowrap',
                              animation: 'diag-blink 1s ease-in-out infinite',
                            }}
                          >
                            {s.review_checking_kind === 'polish' ? 'AI 纠错中' : '合并断句中'}
                          </span>
                        ) : s.review_note ? (
                          <span
                            title={s.review_note}
                            style={{
                              fontSize: 10,
                              color: s.review_kind === 'flag' ? 'var(--warning)' : s.review_kind === 'polish' || s.review_kind === 'merge' ? 'var(--success)' : 'var(--primary)',
                              background: s.review_kind === 'flag' ? 'var(--warning-soft)' : s.review_kind === 'polish' || s.review_kind === 'merge' ? 'var(--success-soft)' : 'var(--info-soft)',
                              border: `1px solid ${s.review_kind === 'flag' ? 'var(--warning)' : s.review_kind === 'polish' || s.review_kind === 'merge' ? 'var(--success-line)' : 'var(--info-line)'}`,
                              borderRadius: 4, padding: '1px 5px',
                              alignSelf: 'flex-start', whiteSpace: 'nowrap', cursor: 'help',
                            }}
                          >
                            {s.review_kind === 'merge' ? '已合并' : s.review_kind === 'polish' ? '已纠' : s.review_kind === 'flag' ? '存疑' : s.review_kind === 'zh' ? '繁转简' : '已调断句'}
                          </span>
                        ) : undefined
                      }
                      speakerOnClick={(e) => { e.stopPropagation(); void cycleSentenceSpeaker(s, e.shiftKey) }}
                      textId={`stext-${s.id}`}
                      textAttrs={{ 'data-coding-sentence': coding ? s.id : undefined }}
                      onTextMouseUp={(e) => {
                        void markSelection(s)
                        if (coding && e.detail <= 1) coding.readSelection(e.currentTarget.closest('.transcript-line') || null)
                      }}
                      tail={
                        <>
                      {!coding && (
                        <button
                          onClick={(e) => {
                            e.stopPropagation()
                            startEdit(s)
                          }}
                          title="修改这一句"
                          style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 22, alignSelf: 'flex-start', color: 'var(--text-secondary)', flexShrink: 0, padding: 0 }}
                        >
                          <EditIcon />
                        </button>
                      )}
                      {!coding && (
                        <button
                          onClick={(e) => { e.stopPropagation(); void handleDeleteSentence(s) }}
                          title="删除这一句"
                          style={{ display: 'inline-flex', alignItems: 'center', justifyContent: 'center', width: 24, height: 22, alignSelf: 'flex-start', color: 'var(--danger)', flexShrink: 0, padding: 0, border: '1px solid var(--danger-line)', borderRadius: 4, background: 'var(--surface)' }}
                        >
                          ×
                        </button>
                      )}
                      {/* 句尾色点：这一句挂了哪几个码，一眼可见（NVivo 式） */}
                      {coding && (() => {
                        const codes = Array.from(
                          new Map(
                            coding.sentenceCodings(s.id)
                              .map((e) => coding.store.codes.find((c) => c.id === e.code_id))
                              .filter((c): c is NonNullable<typeof c> => Boolean(c))
                              .map((c) => [c.id, c]),
                          ).values(),
                        )
                        if (!codes.length) return null
                        return (
                          <span style={{ display: 'inline-flex', gap: 3, alignSelf: 'flex-start', flexShrink: 0, paddingTop: 4 }} title={codes.map((c) => c.name).join('、')}>
                            {codes.map((c) => (
                              <span key={c.id} style={{ width: 8, height: 8, borderRadius: 2, background: c.color }} />
                            ))}
                          </span>
                        )
                      })()}

                        </>
                      }
                    >
                        {coding
                          ? coding.decorateText(s, (entry) => coding.selectCoding(entry, (sid) => {
                              document.getElementById(`sentence-${sid}`)?.scrollIntoView({ block: 'nearest' })
                            }), (entry) => { coding.clearSelection(); coding.removeCoding(entry.id) })
                          : renderText(s)}

                    </SentenceLine>                  )
          )}
          renderGutter={(s) => (
                  coding ? (
                    <span
                      title={`本句编码密度 ${Math.round(coding.coverageOf(s) * 100)}%`}
                      style={{
                        width: 6,
                        alignSelf: 'stretch',
                        minHeight: 20,
                        borderRadius: 3,
                        flexShrink: 0,
                        // 密度条常驻：随密度从淡绿连续过渡到深红，相邻句形成渐变带，而非有色/无色直白跳变。
                        background: (() => {
                          const r = coding.coverageOf(s)
                          const from = r < 0.5 ? [46, 160, 67] : [234, 179, 8]
                          const to = r < 0.5 ? [234, 179, 8] : [220, 38, 38]
                          const k = r < 0.5 ? r * 2 : (r - 0.5) * 2
                          const c = from.map((v, i) => Math.round(v + (to[i] - v) * k))
                          return `rgba(${c[0]}, ${c[1]}, ${c[2]}, ${0.12 + r * 0.88})`
                        })(),
                      }}
                    />
                  ) : undefined

          )}
        />

          </>
        )}
        </div>
      </div>

      {showHistory && !reviewMode && (
        <VersionPanel
          projectId={projectId}
          recordingId={recordingId}
          version={version}
          onError={onError}
          onRestored={(list, cur, red) => {
            setLocalSentences(list)
            setVersion(cur)
            if (red) setMarks(red)
            setSuggestions((prev) => prev.filter((x) => list.some((s) => s.id === x.sentence_id)))
            setUndoInfo(null)
          }}
        />
      )}
    </div>
  )
}

const STAGE_LABEL: Record<number, string> = { 0: '初始转写', 1: '文字润色', 2: '脱敏' }

function VersionPanel({
  projectId,
  recordingId,
  version,
  onError,
  onRestored,
}: {
  projectId: string
  recordingId: string
  version: string
  onError: (msg: string) => void
  onRestored?: (sentences: Sentence[], current: string, redactions?: RedactionMark[]) => void
}) {
  const [versions, setVersions] = useState<VersionSummary[]>([])
  const [selected, setSelected] = useState<VersionDetail | null>(null)
  const [restoring, setRestoring] = useState(false)

  useEffect(() => {
    let cancelled = false
    api
      .listVersions(projectId, recordingId)
      .then((list) => {
        if (!cancelled) setVersions([...list].reverse())
      })
      .catch((e) => onError(`读取版本历史失败：${String(e)}`))
    return () => {
      cancelled = true
    }
  }, [projectId, recordingId, version, onError])

  async function open(v: VersionSummary) {
    if (v.version === selected?.version) {
      setSelected(null)
      return
    }
    try {
      setSelected(await api.fetchVersionDetail(projectId, recordingId, v.version))
    } catch (e) {
      onError(`读取版本失败：${String(e)}`)
    }
  }

  return (
    <aside style={{ width: 280, flexShrink: 0, borderLeft: '1px solid var(--surface-sunken)', paddingLeft: 16, display: 'flex', flexDirection: 'column', minHeight: 0 }}>
      <h3 style={{ fontSize: 13, margin: '0 0 10px', color: 'var(--text)' }}>版本历史</h3>
      <ul className="scroll-hidden" style={{ listStyle: 'none', margin: 0, padding: 0, overflowY: 'auto', flex: 1, minHeight: 0 }}>
        {versions.map((v) => (
          <li
            key={v.version}
            onClick={() => void open(v)}
            style={{
              padding: '8px 8px',
              borderBottom: '1px solid var(--surface-sunken)',
              cursor: 'pointer',
              background: selected?.version === v.version ? 'var(--primary-soft)' : 'transparent',
            }}
          >
            <div style={{ display: 'flex', gap: 6, alignItems: 'baseline' }}>
              <span style={{ fontSize: 13, fontWeight: 600 }}>v{v.version}</span>
              <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>{STAGE_LABEL[v.stage] ?? `阶段 ${v.stage}`}</span>
              {v.version === version && (
                <span style={{ fontSize: 10, color: 'var(--primary)', marginLeft: 'auto' }}>当前</span>
              )}
            </div>
            <div style={{ fontSize: 12, color: 'var(--text-secondary)', marginTop: 3 }}>{v.message || '改动'}</div>
            <div style={{ fontSize: 11, color: 'var(--text-muted)', marginTop: 2 }}>
              {v.author_nick || '本机'} · {fmtTime(v.timestamp)}
            </div>
          </li>
        ))}
      </ul>
      {selected && (
        <div className="scroll-hidden" style={{ borderTop: '1px solid var(--surface-sunken)', marginTop: 8, paddingTop: 8, maxHeight: '45%', overflowY: 'auto', flexShrink: 0 }}>
          <div style={{ display: 'flex', gap: 6, marginBottom: 8 }}>
            <button
              onClick={() => void saveExport(projectId, recordingId, 'md', selected.version, onError)}
              style={{ fontSize: 11, padding: '2px 8px' }}
            >
              导出此版 MD
            </button>
            <button
              onClick={() => void saveExport(projectId, recordingId, 'json', selected.version, onError)}
              style={{ fontSize: 11, padding: '2px 8px' }}
            >
              导出此版 JSON
            </button>
            {selected.version !== version && (
              <button
                disabled={restoring || !selected.sentences?.length}
                onClick={async () => {
                  if (!onRestored || restoring) return
                  setRestoring(true)
                  try {
                    const res = await api.restoreVersion(projectId, recordingId, selected.version)
                    onRestored(res.sentences, res.current || selected.version, res.redactions)
                    onError('')
                  } catch (e) {
                    onError(`恢复失败：${String(e).replace(/^Error:\s*/, '')}`)
                  } finally {
                    setRestoring(false)
                  }
                }}
                title="把这一版的句子和脱敏标记写回当前稿，并生成一个新版本（历史版本本身不会被改动）"
                style={{ fontSize: 11, padding: '2px 8px', color: 'var(--primary)', borderColor: 'var(--primary-line)', fontWeight: 600 }}
              >
                {restoring ? '恢复中…' : '恢复到此版'}
              </button>
            )}
          </div>
          {selected.diff.length === 0 ? (
            <div style={{ fontSize: 12, color: 'var(--text-muted)' }}>本版本为初始稿，无文字改动。</div>
          ) : (
            selected.diff.map((d, i) => {
              const before = typeof d.before === 'object' ? d.before : null
              const after = typeof d.after === 'object' ? d.after : null
              return (
                <div key={i} style={{ fontSize: 12, marginBottom: 8, lineHeight: 1.6 }}>
                  <div style={{ color: 'var(--text-muted)', marginBottom: 2 }}>第 {d.index + 1} 句</div>
                  {d.kind === 'redaction' ? (
                    <div style={{ color: 'var(--warning)' }}>
                      脱敏（{d.category}）：{String(d.before ?? '')} → {String(d.after ?? '')}
                    </div>
                  ) : (
                    <>
                      {before?.speaker !== after?.speaker && (
                        <div style={{ color: 'var(--warning)' }}>
                          发言人：{before?.speaker || '未标注'} → {after?.speaker || '未标注'}
                        </div>
                      )}
                      {before && <div style={{ color: 'var(--danger)', textDecoration: 'line-through' }}>{before.text}</div>}
                      {after && <div style={{ color: 'var(--success)' }}>{after.text}</div>}
                    </>
                  )}
                </div>
              )
            })
          )}
        </div>
      )}
    </aside>
  )
}

async function saveExport(
  projectId: string,
  recordingId: string,
  format: 'md' | 'json',
  version: string | undefined,
  onError: (msg: string) => void,
) {
  try {
    const blob = await api.downloadExport(projectId, recordingId, format, version)
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `转写稿-${version || '当前版本'}.${format}`
    a.click()
    setTimeout(() => URL.revokeObjectURL(url), 2000)
  } catch (e) {
    onError(`导出失败：${String(e)}`)
  }
}

function fmtTime(iso: string): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getMonth() + 1}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}