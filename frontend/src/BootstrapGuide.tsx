import { useEffect, useState } from 'react'
import { BOOTSTRAP_FILES, type BootstrapFile } from './bootstrapFiles'
import { loadDirHandle, pickDirectory, saveDirHandle, writeAll } from './updater'

// 引导部署：后端离线时的首屏。
//
// 两种状态，用户只在第一次见到完整三步：
// - fresh（从没装过）：① 点按钮写入启动文件 ② 双击启动器 ③ 等页面自动连上。
// - installed（装过一次）：不再要求选文件夹，只显示「已安装，正在等待后端」并自动重连。
//   「装过」的判据是 IndexedDB 里存过的目录句柄，或上次写入成功留下的本地标记；
//   两者都没有（换电脑 / 换浏览器 / 无痕模式）才回到完整引导。
//   这样直接开书签、后端崩溃重启、开机自启还没起好，都不会把用户再拽回「选文件夹」。

type PickState = 'idle' | 'writing' | 'done' | 'error' | 'unsupported'
type InstallState = 'checking' | 'installed' | 'fresh'

// 写入成功后的本地标记：句柄可能被浏览器在隐私模式 / 清站点数据时清掉，
// 标记作为兜底，避免「明明装过又让装一遍」。
const WRITTEN_KEY = 'lw_bootstrap_written_v1'
const DIRNAME_KEY = 'lw_bootstrap_dir_name_v1'

function isWindows(): boolean {
  return /Windows/i.test(navigator.userAgent)
}
function isMac(): boolean {
  return /Macintosh|Mac OS X/i.test(navigator.userAgent)
}

function readWritten(): boolean {
  try {
    return localStorage.getItem(WRITTEN_KEY) === '1'
  } catch {
    return false
  }
}

function readDirName(): string {
  try {
    return localStorage.getItem(DIRNAME_KEY) || ''
  } catch {
    return ''
  }
}

function markWritten(dirName: string): void {
  try {
    localStorage.setItem(WRITTEN_KEY, '1')
    if (dirName) localStorage.setItem(DIRNAME_KEY, dirName)
  } catch {
    // 隐私模式下 localStorage 可能不可写：只是少一个兜底标记，句柄仍在 IndexedDB。
  }
}

async function writeBootstrapFiles(onProgress: (written: number) => void): Promise<string> {
  const dir = await pickDirectory()
  await writeAll(dir, onProgress)
  // 记住目录：以后页面检测到后端过期，可以一键写回，不用再次选文件夹
  await saveDirHandle(dir)
  markWritten(dir.name)
  return dir.name
}

function downloadFile(f: BootstrapFile): void {
  const blob = new Blob([f.content], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = f.path.split('/').pop() || f.path
  a.click()
  URL.revokeObjectURL(url)
}

const cardStyle = {
  border: '1px solid var(--line-faint)',
  borderRadius: 10,
  padding: '16px 20px',
  maxWidth: 560,
  textAlign: 'left' as const,
}

const pageStyle = {
  display: 'flex',
  flexDirection: 'column' as const,
  alignItems: 'center',
  gap: 16,
  padding: '48px 24px 32px',
  minHeight: '100vh',
  boxSizing: 'border-box' as const,
  overflowY: 'auto' as const,
}

const detailsStyle = {
  marginTop: 10,
  fontSize: 12,
  color: 'var(--text-secondary)',
  background: 'var(--info-soft)',
  border: '1px solid var(--line)',
  borderRadius: 8,
  padding: '8px 10px',
}

export default function BootstrapGuide({ onRetry, onClose }: { onRetry: () => void; onClose?: () => void }) {
  const [install, setInstall] = useState<InstallState>('checking')
  const [dirName, setDirName] = useState('')
  const [pick, setPick] = useState<PickState>('idle')
  const [written, setWritten] = useState(0)
  const [pickError, setPickError] = useState('')

  const primaryCmd = isMac()
    ? 'bash + 拖入 start-mac.command'
    : isWindows()
      ? '双击 start-windows.bat'
      : 'bash start.sh'

  // 判定「装过没有」：目录句柄在 IndexedDB 里就说明本浏览器写过启动文件。
  // 只读句柄，不申请写权限——这里不需要写，也不该为一次状态检查弹权限框。
  useEffect(() => {
    let alive = true
    void (async () => {
      const handle = await loadDirHandle()
      if (!alive) return
      setDirName(readDirName() || handle?.name || '')
      setInstall(readWritten() || handle !== null ? 'installed' : 'fresh')
    })()
    return () => {
      alive = false
    }
  }, [])

  async function onPick() {
    setPick('writing')
    setPickError('')
    try {
      const name = await writeBootstrapFiles(setWritten)
      setDirName(name)
      setPick('done')
      setInstall('installed')
    } catch (e) {
      if (e instanceof Error && e.message === 'unsupported') {
        setPick('unsupported')
      } else if (e instanceof DOMException && e.name === 'AbortError') {
        setPick('idle') // 用户取消选择，不算错误
      } else {
        setPick('error')
        setPickError(String(e))
      }
    }
  }

  if (install === 'checking') {
    return (
      <div
        style={{
          display: 'flex',
          height: '100vh',
          alignItems: 'center',
          justifyContent: 'center',
          color: 'var(--text-muted)',
          fontSize: 14,
          background: 'var(--info-soft)',
        }}
      >
        正在检查本机安装状态…
      </div>
    )
  }

  // ---------- 已安装：不再要求选文件夹，只等后端 ----------
  if (install === 'installed') {
    return (
      <div className="scroll-hidden" style={pageStyle}>
        {onClose && (
          <button onClick={onClose} style={{ alignSelf: 'flex-start', fontSize: 13, padding: '4px 10px' }}>
            ← 返回应用
          </button>
        )}
        <header style={{ textAlign: 'center' }}>
          <h1 style={{ margin: 0, fontSize: 22 }}>listen_writing</h1>
          <p style={{ margin: '8px 0 0', fontSize: 14, color: 'var(--text-secondary)' }}>
            本机已经安装过，不需要再准备启动文件。
          </p>
        </header>

        <section style={cardStyle}>
          <h2 style={{ fontSize: 15, margin: '0 0 8px' }}>已安装 · 正在等待本地后端</h2>
          <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: '0 0 10px', lineHeight: 1.7 }}>
            启动文件已写入{dirName ? <>「<strong>{dirName}</strong>」</> : '本机'}。双击桌面图标「Listen Writing」
            或开机自启会在后台拉起后端；本页每 2 秒自动重连，连上后直接进入工作台，
            <strong>不需要再选文件夹、也不需要重新写入</strong>。
          </p>
          <button onClick={onRetry} style={{ fontSize: 14, padding: '8px 16px' }}>
            立即重连
          </button>
          <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '10px 0 0', lineHeight: 1.7 }}>
            一直连不上？确认启动窗口里出现了 <code>http://127.0.0.1:7850</code>；
            窗口被关掉的话，双击桌面「Listen Writing」图标即可重新拉起。
          </p>
        </section>

        <details style={detailsStyle}>
          <summary style={{ cursor: 'pointer', color: 'var(--primary)' }}>需要重新写入启动文件 / 换一个文件夹？</summary>
          <div style={{ marginTop: 8, lineHeight: 1.7 }}>
            <p style={{ margin: '0 0 10px' }}>
              只在文件夹被删掉、换电脑搬目录、或启动器提示需要重新写入时才需要。
              重新写入会覆盖启动脚本，<strong>不会动 data/ 里的录音和转写稿</strong>。
            </p>
            {pick !== 'unsupported' && (
              <button onClick={onPick} disabled={pick === 'writing'} style={{ fontSize: 13, padding: '6px 14px' }}>
                {pick === 'writing'
                  ? '写入中…'
                  : pick === 'done'
                    ? `已写入 ${written}/${BOOTSTRAP_FILES.length} 个文件（可重新写入）`
                    : '重新选择文件夹并写入启动文件'}
              </button>
            )}
            {pick === 'error' && <p style={{ fontSize: 13, color: 'var(--danger)', margin: '8px 0 0' }}>写入失败：{pickError}</p>}
            {pick === 'unsupported' && (
              <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: 0 }}>
                当前浏览器不支持一键写入，请换用 Chrome / Edge。
              </p>
            )}
          </div>
        </details>
      </div>
    )
  }

  // ---------- 首次安装：完整三步 ----------
  return (
    <div className="scroll-hidden" style={pageStyle}>
      {onClose && (
        <button onClick={onClose} style={{ alignSelf: 'flex-start', fontSize: 13, padding: '4px 10px' }}>
          ← 返回应用
        </button>
      )}
      <header style={{ textAlign: 'center' }}>
        <h1 style={{ margin: 0, fontSize: 22 }}>listen_writing</h1>
        <p style={{ margin: '8px 0 0', fontSize: 14, color: 'var(--text-secondary)' }}>
          转写由你电脑上的本地后端完成，录音不出本机。第一次使用，按下面三步准备（首次会自动下载本机配置允许的全部档位与组件，约 12–20GB，之后双击即用；不需要你之后手动安装组件，也不需要开代理）。
        </p>
      </header>

      {/* 第 1 步 */}
      <section style={cardStyle}>
        <h2 style={{ fontSize: 15, margin: '0 0 8px' }}>第 1 步 · 把启动文件放进电脑（点按钮）</h2>
        <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: '0 0 10px' }}>
          点击后选一个<strong>新建的空文件夹</strong>（比如「listen_writing」），启动文件会自动写进去。这一步只做一次。
        </p>
        {pick !== 'unsupported' && (
          <button onClick={onPick} disabled={pick === 'writing'} style={{ fontSize: 14, padding: '8px 16px' }}>
            {pick === 'writing' ? '写入中…' : pick === 'done' ? `已写入 ${written}/${BOOTSTRAP_FILES.length} 个文件（可重新写入）` : '选择文件夹并写入启动文件'}
          </button>
        )}
        {pick === 'error' && <p style={{ fontSize: 13, color: 'var(--danger)', margin: '8px 0 0' }}>写入失败：{pickError}</p>}
        {pick === 'unsupported' && (
          <div style={{ fontSize: 13, color: 'var(--text-secondary)' }}>
            <p style={{ margin: '0 0 8px' }}>当前浏览器不支持一键写入，请逐个下载下面 {BOOTSTRAP_FILES.length} 个文件，放进同一个空文件夹：</p>
            <ul className="scroll-hidden" style={{ listStyle: 'none', margin: 0, padding: 0, maxHeight: 200, overflowY: 'auto' }}>
              {BOOTSTRAP_FILES.map((f) => (
                <li key={f.path} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '4px 0' }}>
                  <span>{f.path}</span>
                  <button onClick={() => downloadFile(f)} style={{ fontSize: 12, padding: '2px 10px' }}>下载</button>
                </li>
              ))}
            </ul>
          </div>
        )}
      </section>

      {/* 第 2 步 */}
      <section style={cardStyle}>
        <h2 style={{ fontSize: 15, margin: '0 0 8px' }}>第 2 步 · 运行启动器</h2>
        {isWindows() ? (
          <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: 0 }}>
            打开刚选的文件夹，<strong>双击 start-windows.bat</strong>。首次会自动准备运行环境，并一次性下载本机配置允许的全部转写/AI 档位、向量模型与 PDF 转换组件（共约 12–20GB），请保持黑窗口开启。如果弹出「是否允许此应用更改设备」的窗口（安装微软运行库），点「是」。下载优先走国内镜像，不需要你开代理。<strong>成功启动后会在桌面创建带应用图标的「Listen Writing」快捷方式，并加入开机启动</strong>：以后双击桌面图标就会同时启动后端并打开工作台页面（后端也会在开机时静默启动）。
          </p>
        ) : isMac() ? (
          <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: 0 }}>
            打开「终端」，输入 <code>bash&nbsp;</code>（bash 加一个空格），把文件夹里的 <strong>start-mac.command</strong> 拖进终端窗口，按回车。首次会自动准备运行环境，并一次性下载本机配置允许的全部档位与 PDF 转换组件（共约 12–20GB），请保持窗口开启。
          </p>
        ) : (
          <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: 0 }}>
            在文件夹里打开终端，运行 <code>bash start.sh</code>。首次会自动准备运行环境，并一次性下载本机配置允许的全部档位与 PDF 转换组件（共约 12–20GB），请保持窗口开启。
          </p>
        )}
        <details style={{ marginTop: 8, fontSize: 12, color: 'var(--text-muted)' }}>
          <summary>其他系统怎么启动？</summary>
          <p style={{ margin: '6px 0 0' }}>Windows：双击 start-windows.bat</p>
          <p style={{ margin: '4px 0 0' }}>macOS：终端里 bash + 拖入 start-mac.command</p>
          <p style={{ margin: '4px 0 0' }}>Linux：bash start.sh</p>
        </details>

        <details style={{ marginTop: 10, fontSize: 12, color: 'var(--text-secondary)', background: 'var(--danger)', border: '1px solid var(--danger-line)', borderRadius: 8, padding: '8px 10px' }}>
          <summary style={{ cursor: 'pointer', color: 'var(--danger)' }}>Windows 提示「无法验证发布者 / 已阻止此应用」？</summary>
          <div style={{ marginTop: 8, lineHeight: 1.7 }}>
            <p style={{ margin: '0 0 6px' }}>这是因为下载的脚本没有代码签名，被 Windows 标记为「来自网络」；不是文件损坏，也不是配置错误。</p>
            <p style={{ margin: '0 0 6px' }}><strong>方法一（最快）：</strong>右键 <code>start-windows.bat</code> →「属性」→ 勾选「解除锁定」→ 确定，再双击。</p>
            <p style={{ margin: '0 0 6px' }}><strong>方法二：</strong>如果弹出 SmartScreen 窗口，点「更多信息」→「仍要运行」。</p>
            <p style={{ margin: '0 0 6px' }}><strong>方法三（整文件夹）：</strong>在启动器文件夹里打开 PowerShell，运行 <code>Get-ChildItem -Recurse | Unblock-File</code>，然后重新双击。</p>
            <p style={{ margin: 0 }}><strong>更省事的办法：</strong>不要从 GitHub 直接下载 BAT；用本页第 1 步「选择文件夹并写入启动文件」，浏览器在本地新建的文件不会被标记为网络来源，通常不会触发拦截。</p>
          </div>
        </details>

        <details style={{ marginTop: 10, fontSize: 12, color: 'var(--text-secondary)', background: 'var(--info-soft)', border: '1px solid var(--line)', borderRadius: 8, padding: '8px 10px' }}>
          <summary style={{ cursor: 'pointer', color: 'var(--primary)' }}>如何卸载？可以保留数据，也可以彻底无痕卸载</summary>
          <div style={{ marginTop: 8, lineHeight: 1.7 }}>
            <p style={{ margin: '0 0 6px' }}>程序、运行时、模型和 data 全部在启动器这一个文件夹里；pip / HuggingFace / MinerU 缓存也在这个文件夹里，不会散落在系统目录。</p>
            {isWindows() ? (
              <>
                <p style={{ margin: '0 0 6px' }}>运行文件夹里的 <code>uninstall-windows.bat</code>：</p>
                <p style={{ margin: '0 0 6px' }}>· 选 <strong>1</strong>：只删程序，保留 <code>data/</code>（录音与转写稿）。</p>
                <p style={{ margin: '0 0 6px' }}>· 选 <strong>2</strong>：彻底卸载——删整个文件夹、桌面/开机启动快捷方式，并打开浏览器清理本站 localStorage / IndexedDB。</p>
              </>
            ) : (
              <p style={{ margin: '0 0 6px' }}>运行 <code>bash uninstall.sh</code>（macOS 也可双击 <code>uninstall-mac.command</code>），同样可选保留或删除 <code>data/</code>。</p>
            )}
            <p style={{ margin: 0 }}>彻底卸载后，如果还下载过启动器压缩包，请自行删除 Downloads 里的那份。</p>
          </div>
        </details>

        <details style={{ marginTop: 10, fontSize: 12, color: 'var(--text-secondary)', background: 'var(--info-soft)', border: '1px solid var(--line)', borderRadius: 8, padding: '8px 10px' }}>
          <summary style={{ cursor: 'pointer', color: 'var(--primary)' }}>不想每次都去文件夹里找启动器？让它更好打开</summary>
          <div style={{ marginTop: 8, lineHeight: 1.7 }}>
            {isWindows() && (
              <>
                <p style={{ margin: '0 0 6px' }}><strong>Windows · 不需要手动建快捷方式：</strong></p>
                <p style={{ margin: '0 0 6px' }}>首次成功启动会创建带应用图标的桌面「Listen Writing」快捷方式（双击即启动后端并打开工作台页面），并加入开机启动「Listen Writing Backend」（同样带图标，后台静默起后端，不弹浏览器）。</p>
                <p style={{ margin: '0 0 6px' }}>以后双击桌面图标，或直接点工作台页面 / 浏览器书签，都会连上已经在后台运行的后端。若关掉了后端窗口，双击桌面图标会自动把它重新拉起。</p>
                <p style={{ margin: 0 }}>不想要开机启动：运行文件夹里的 <code>remove-shortcuts-windows.bat</code>（独立脚本，不依赖启动器参数），会删除桌面与启动项快捷方式。</p>
              </>
            )}
            {isMac() && (
              <>
                <p style={{ margin: '0 0 6px' }}><strong>macOS · 做个别名放桌面：</strong></p>
                <p style={{ margin: '0 0 6px' }}>1. 在 Finder 里找到 <code>start-mac.command</code>。</p>
                <p style={{ margin: '0 0 6px' }}>2. 右键 →「制作别名」，把别名拖到桌面，以后双击别名即可。</p>
                <p style={{ margin: 0 }}><strong>想开机自动启动：</strong>系统设置 →「通用」→「登录项与扩展」→ 把别名加进「登录时打开」。</p>
              </>
            )}
            {!isWindows() && !isMac() && (
              <>
                <p style={{ margin: '0 0 6px' }}><strong>Linux · 建一个桌面启动器：</strong></p>
                <p style={{ margin: '0 0 6px' }}>在桌面新建一个 <code>listen-writing.desktop</code> 文件，内容如下，然后右键设为「允许启动」：</p>
                <pre style={{ margin: '0 0 6px', padding: 8, background: 'var(--surface)', border: '1px solid var(--line)', borderRadius: 6, overflowX: 'auto', fontSize: 11 }}>
{`[Desktop Entry]
Type=Application
Name=Listen Writing
Exec=bash ${'启动器完整路径'}/start.sh
Terminal=true`}
                </pre>
              </>
            )}
          </div>
        </details>
        <p style={{ fontSize: 12, color: 'var(--text-muted)', margin: '8px 0 0' }}>不需要自己安装 Python：启动器会自动准备好所需的全部运行组件（主指令：{primaryCmd}）。</p>
      </section>

      {/* 第 3 步 */}
      <section style={cardStyle}>
        <h2 style={{ fontSize: 15, margin: '0 0 8px' }}>第 3 步 · 等窗口显示监听地址，然后回到这里</h2>
        <p style={{ fontSize: 13, color: 'var(--text-secondary)', margin: '0 0 10px' }}>
          启动窗口出现 <code>http://127.0.0.1:7850</code> 后，本页会在几秒内自动连上；也可以立刻点下面按钮。
        </p>
        <button onClick={onRetry} style={{ fontSize: 14, padding: '8px 16px' }}>
          重新连接
        </button>
      </section>
    </div>
  )
}
