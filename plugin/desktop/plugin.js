/**
 * Hermes移动伴侣 —— 桌面面板（统一包桌面半）。
 *
 * 加载方式：`$HERMES_HOME/plugins/hermes-mobile-partner/desktop/plugin.js`
 * 纯 ESM、不编译：UI 用 jsx() 调用，可 import 的只有
 * `@hermes/plugin-sdk` / `react` / `react/jsx-runtime`。
 *
 * 面板结构（v2）：
 *   品牌头（应用图标 + 名称 + 主机状态 + 停止连接）
 *   ├─ 局域网卡片：地址 / 开启连接 / 生成配对码 / 独立二维码
 *   ├─ 远程卡片：固定或临时地址 / 开启连接 / 生成配对码 / 独立二维码
 *   └─ 设备列表 + 诊断
 *
 * 两张配对码并存，由后端 bridge.pairings 按 mode 分别签发；切通道不再互相作废。
 * 二维码始终是后端生成的 data URI：载荷含连接地址与一次性码，
 * 不能外发给任何在线二维码服务。应用图标也内嵌为 data URI：
 * 桌面端只镜像 plugin.js 单文件，额外资源文件不会跟着进 desktop-plugins。
 */
import { haptic, host, PALETTE_AREA, ROUTES_AREA, SIDEBAR_NAV_AREA, usePluginI18n } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useRef, useState } from 'react'

const ID = 'hermes-mobile-partner'

/// 插件自己的页面地址。侧栏导航项与 openPanel 都用它，避免两处写死不同值。
const ROUTE_PATH = '/hermes-mobile-partner'

/// Hermes Mobile 应用图标（64×64 PNG，最终版红唇 wink 稿；来自设计仓库 design/icons/hermes-mobile/app）。
/// 内嵌而非相对路径：desktop-plugins 只同步 plugin.js，不同步 assets 目录。
const APP_ICON = 'data:image/png;base64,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'

let api = null
const getApi = () => api

/**
 * 把网关错误折叠成一句人话。
 *
 * Electron 的 IPC 会把整段响应拍进 message：
 * `Error invoking remote method 'hermes:api': Error: 422: {"detail":[...]}`
 * 直接显示给用户等于让他读 JSON。这里剥出 `detail`：
 * - 字符串 → 原样（TicketError 的 message 就在这）
 * - 对象 → 取 `message`（桥自有错误码带 code/message）
 * - 数组 → 取第一条校验错误，拼成「字段：原因」；loc 被 FastAPI 降级
 *   成只剩 query/body 时，用最后一段补回出处，别只留 "Field required"
 * 解析不了就退回原文，至少不吞信息。
 */
function describeError(exc) {
  const raw = String((exc && exc.message) || exc || '')
  // 宿主对「插件存在但没启用」一律回 404 Plugin not found，面板只看到这五个单词，
  // 用户完全不知道下一步该做什么。这条文案必须给出可执行的动作。
  if (/Plugin not found|plugin_not_found/i.test(raw)) {
    return '插件未启用：终端执行 hermes plugins enable hermes-mobile-partner 后，⌘K 搜 “Reload desktop plugins”'
  }
  const brace = raw.indexOf('{')
  if (brace < 0) return raw
  let payload
  try {
    payload = JSON.parse(raw.slice(brace))
  } catch {
    return raw
  }
  const detail = payload && payload.detail
  if (typeof detail === 'string') return detail
  if (detail && typeof detail.message === 'string') return detail.message
  if (Array.isArray(detail) && detail.length) {
    const first = detail[0] || {}
    const loc = Array.isArray(first.loc) ? first.loc : []
    const parts = loc.filter(part => part !== 'query' && part !== 'body' && part !== 'path')
    const where = parts.join('.') || String(loc[loc.length - 1] || '')
    const rawWhy = String(first.msg || '请求不合法')
    // FastAPI 的校验文案是英文，网关版本不一致时尤其常见；翻成一句中文。
    const why = rawWhy === 'Field required' ? '缺少必填字段' : rawWhy
    return where ? `${where}：${why}` : why
  }
  return raw
}

/**
 * 面板数据源：一次轮询同时取「状态 + 两张码 + 已配对设备 + 在线会话」。
 *
 * 三个接口的失效级别不同：`/status` 是主信息，它失败说明桥/网关这条链路断了，
 * 必须显示错误；`/devices`、`/sessions` 只是细节，旧后端上可能没有（404），
 * 这时静默保留上一次结果，不要用「设备列表取不到」掩盖真正的桥状态。
 */
function useBridgeSnapshot(pollMs = 3000) {
  const [status, setStatus] = useState(null)
  const [devices, setDevices] = useState([])
  const [limit, setLimit] = useState(0)
  const [sessions, setSessions] = useState([])
  const [update, setUpdate] = useState(null)
  const [error, setError] = useState('')
  // 轮询与操作后刷新共用：任一来源返回前递增，让在途的旧响应自动失效。
  const generationRef = useRef(0)
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    let alive = true
    const tick = async () => {
      const seq = ++generationRef.current
      try {
        const next = await getApi().rest('/status')
        // 慢响应不能盖掉后到的新码/新状态。
        if (!alive || seq !== generationRef.current) return
        setStatus(next)
        setError('')
      } catch (exc) {
        if (alive && seq === generationRef.current) setError(describeError(exc))
        return
      }
      try {
        const [roster, live] = await Promise.all([
          getApi().rest('/devices'),
          getApi().rest('/sessions')
        ])
        if (!alive || seq !== generationRef.current) return
        setDevices(Array.isArray(roster && roster.devices) ? roster.devices : [])
        setLimit(Number((roster && roster.limit) || 0))
        setSessions(Array.isArray(live && live.sessions) ? live.sessions : [])
      } catch {
        // 细节接口不可用：保留上一次已知结果，不覆盖主状态
      }
    }
    tick()
    const timer = window.setInterval(tick, pollMs)
    return () => {
      alive = false
      generationRef.current++
      window.clearInterval(timer)
    }
  }, [pollMs, reloadKey])

  // GitHub 仓库版本检查只做一次（后端自带缓存），不跟着 3s 轮询反复打外网。
  useEffect(() => {
    let alive = true
    getApi().rest('/update')
      .then(info => { if (alive) setUpdate(info) })
      .catch(() => { /* 离线/旧后端：版本提示静默降级，不影响面板 */ })
    return () => { alive = false }
  }, [])

  // 操作（启动/出码/移除设备）之后要立刻反映真实状态：作废在途 poll 并重跑一轮。
  const reload = () => {
    generationRef.current++
    setReloadKey(key => key + 1)
  }
  return { status, devices, limit, sessions, update, error, reload }
}

/// 安装 id 只用于人眼区分「这台机器的桥」，取前 8 位足够，不要整串糊满一行。
function shortId(value) {
  const raw = String(value || '')
  return raw.length > 8 ? raw.slice(0, 8) : raw
}

// ---- 小组件（原生元素，避免依赖 UI kit 的 props 细节） ----
function Dot({ tone }) {
  const color = {
    ok: 'var(--ui-success, #2E8B57)',
    idle: 'var(--ui-text-tertiary, #8b8b8b)',
    warn: 'var(--ui-warning, #d99a2b)',
    bad: 'var(--ui-danger, #d94f3d)'
  }[tone] || 'var(--ui-text-tertiary, #8b8b8b)'
  return jsx('span', {
    style: {
      width: '7px', height: '7px', borderRadius: '999px',
      background: color, display: 'inline-block', flex: '0 0 auto'
    }
  })
}

function ModeIcon({ mode }) {
  const common = {
    width: 15, height: 15, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round',
    strokeLinejoin: 'round', 'aria-hidden': 'true', style: { flex: '0 0 auto' }
  }
  if (mode === 'lan') {
    return jsxs('svg', {
      ...common,
      children: [
        jsx('path', { d: 'M2 8.8a15 15 0 0 1 20 0' }),
        jsx('path', { d: 'M5.5 12.3a10 10 0 0 1 13 0' }),
        jsx('path', { d: 'M9 15.7a5 5 0 0 1 6 0' }),
        jsx('circle', { cx: 12, cy: 19, r: 1, fill: 'currentColor', stroke: 'none' })
      ]
    })
  }
  return jsxs('svg', {
    ...common,
    children: [
      jsx('circle', { cx: 12, cy: 12, r: 9 }),
      jsx('path', { d: 'M3 12h18M12 3c2.5 2.5 3.8 5.6 3.8 9S14.5 18.5 12 21M12 3C9.5 5.5 8.2 8.6 8.2 12S9.5 18.5 12 21' })
    ]
  })
}

function ActionButton({ children, onClick, disabled, variant = 'secondary', title }) {
  const palette = {
    primary: {
      border: 'var(--ui-border-strong, #b9b9b9)',
      background: 'var(--chrome-action-hover, rgba(127,127,127,0.14))',
      color: 'var(--ui-text, #e6e6e6)'
    },
    secondary: {
      border: 'var(--ui-border, #4a4a4a)',
      background: 'transparent',
      color: 'var(--ui-text-secondary, #b9b9b9)'
    },
    danger: {
      border: 'var(--ui-border, #4a4a4a)',
      background: 'transparent',
      color: 'var(--ui-danger, #d94f3d)'
    }
  }[variant]
  return jsx('button', {
    type: 'button',
    title,
    'aria-label': title || (typeof children === 'string' ? children : ''),
    disabled,
    onClick,
    style: {
      border: `1px solid ${palette.border}`,
      borderRadius: 4,
      background: palette.background,
      color: palette.color,
      padding: '3px 8px',
      fontSize: '0.6875rem',
      lineHeight: 1.4,
      cursor: disabled ? 'not-allowed' : 'pointer',
      opacity: disabled ? 0.45 : 1,
      flex: '0 0 auto',
      transition: 'background 150ms ease'
    },
    onFocus: event => { event.currentTarget.style.outline = '1px solid var(--ui-border-strong, #b9b9b9)' },
    onBlur: event => { event.currentTarget.style.outline = 'none' },
    children
  })
}

/**
 * 版本更新弹窗：只提供「复制给 Hermes 的更新提示词」与仓库/命令入口，
 * 不自行联网安装、不静默升级——插件更新必须由用户在 Hermes 会话里确认执行。
 */
function UpdateDialog({ t, status, update, onCopy, onClose }) {
  const current = (status && status.version) || (update && update.current) || ''
  const latest = update && update.latest ? update.latest : ''
  const repo = (update && update.repo) || 'https://github.com/yelter666/HMP-plugin'
  const installUrl = (update && update.install_url) || `${repo}#plugin`
  const command = (update && update.update_command) || 'hermes plugins update hermes-mobile-partner'
  const prompt = t('updatePrompt', { current, latest, repo: installUrl, command })
  const card = {
    width: 'min(520px, calc(100vw - 32px))',
    maxHeight: 'calc(100vh - 64px)',
    overflowY: 'auto',
    border: '1px solid var(--ui-border-strong, #5a5a5a)',
    borderRadius: 8,
    background: 'var(--ui-surface, #171922)',
    color: 'var(--ui-text, #e6e6e6)',
    padding: '16px 18px',
    boxShadow: '0 18px 48px rgba(0,0,0,0.5)'
  }
  const muted = { color: 'var(--ui-text-tertiary, #8b8b8b)', fontSize: '0.6875rem' }
  return jsxs('div', {
    onClick: onClose,
    style: {
      position: 'fixed', inset: 0, zIndex: 9999,
      background: 'rgba(5,8,16,0.68)',
      display: 'flex', alignItems: 'center', justifyContent: 'center',
      padding: 16
    },
    children: [
      jsxs('div', {
        onClick: event => event.stopPropagation(),
        style: card,
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: 8 },
            children: [
              jsx('div', {
                style: { fontSize: '0.875rem', fontWeight: 600 },
                children: t('updateTitle')
              }),
              jsx('button', {
                type: 'button', onClick: onClose, 'aria-label': t('cancel'),
                style: {
                  marginLeft: 'auto', border: 'none', background: 'transparent',
                  color: 'var(--ui-text-tertiary, #8b8b8b)', fontSize: '1rem',
                  lineHeight: 1, cursor: 'pointer', padding: '2px 6px'
                },
                children: '×'
              })
            ]
          }),
          jsxs('div', {
            style: { ...muted, marginTop: 8, lineHeight: 1.6 },
            children: [
              jsx('div', { children: t('updateCurrent', { current: current || '-' }) }),
              latest ? jsx('div', { children: t('updateLatest', { latest }) }) : null,
              jsxs('div', {
                style: { marginTop: 6 },
                children: [
                  t('updateRepoLabel') + '：',
                  jsx('a', {
                    href: repo, target: '_blank', rel: 'noreferrer',
                    style: { color: 'var(--ui-link, #58a6ff)', wordBreak: 'break-all' },
                    children: repo
                  })
                ]
              })
            ]
          }),
          jsx('pre', {
            style: {
              margin: '12px 0', padding: '10px 12px',
              border: '1px solid var(--ui-border, #3a3a3a)', borderRadius: 6,
              background: 'rgba(127,127,127,0.06)', color: 'var(--ui-text-secondary, #c9cdd6)',
              fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
              fontSize: '0.6875rem', lineHeight: 1.65,
              whiteSpace: 'pre-wrap', wordBreak: 'break-word', userSelect: 'text'
            },
            children: prompt
          }),
          jsxs('div', {
            style: { display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' },
            children: [
              jsx(ActionButton, {
                variant: 'primary', onClick: () => onCopy(prompt),
                children: t('updateCopyPrompt')
              }),
              jsx(ActionButton, {
                onClick: () => onCopy(command),
                children: t('updateCopyCommand')
              }),
              jsx(ActionButton, {
                onClick: onClose,
                children: t('cancel')
              })
            ]
          })
        ]
      })
    ]
  })
}

/**
 * 单条连接通道：状态 + 地址 + 开启/生成按钮 + 专属二维码。
 *
 * 两卡结构刻意并列而不是选中卡切换：用户要能同时看到「家里的码」和
 * 「出门用的码」，扫码时不需要先在面板上切来切去。
 */
function ConnectionCard({
  mode, title, hint, address, statusText, tone, offer, ready, busy,
  needProvision, provisionTitle, provisionBlocked,
  onStart, onIssue, onProvision, onCopy, t
}) {
  return jsxs('div', {
    style: {
      border: '1px solid var(--ui-border, #3a3a3a)',
      borderRadius: 6,
      padding: '10px 12px',
      background: 'rgba(127,127,127,0.04)'
    },
    children: [
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 },
        children: [
          jsx('span', {
            style: { color: 'var(--ui-text-secondary, #b9b9b9)', display: 'inline-flex' },
            children: jsx(ModeIcon, { mode })
          }),
          jsx('span', {
            style: { fontSize: '0.8125rem', fontWeight: 600, color: 'var(--ui-text, #e6e6e6)' },
            children: title
          }),
          jsx('span', {
            style: {
              display: 'inline-flex', alignItems: 'center', gap: 4,
              marginLeft: 'auto', fontSize: '0.625rem',
              color: 'var(--ui-text-tertiary, #8b8b8b)'
            },
            children: [jsx(Dot, { tone }), statusText]
          })
        ]
      }),
      jsx('div', {
        style: {
          marginTop: 5, fontSize: '0.6875rem',
          color: 'var(--ui-text-tertiary, #8b8b8b)',
          overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap'
        },
        title: address || hint,
        children: address || hint
      }),
      jsxs('div', {
        style: { display: 'flex', alignItems: 'center', gap: 6, marginTop: 8, flexWrap: 'wrap' },
        children: [
          jsx(ActionButton, {
            variant: 'primary', disabled: busy, onClick: onStart,
            title: t('startConnection'), children: ready ? t('reconnect') : t('startConnection')
          }),
          jsx(ActionButton, {
            disabled: busy || !ready, onClick: onIssue,
            title: t('generateCode'), children: t('generateCode')
          }),
          needProvision
            ? jsx(ActionButton, {
                disabled: busy, onClick: onProvision,
                title: provisionTitle || t('provision'),
                children: provisionBlocked ? t('provisionMissing') : t('provision')
              })
            : null
        ]
      }),
      jsxs('div', {
        style: {
          display: 'flex', alignItems: 'flex-start', gap: 10, marginTop: 9,
          borderTop: '1px solid var(--ui-border, #3a3a3a)', paddingTop: 9
        },
        children: [
          offer && offer.qr
            ? jsx('img', {
                src: offer.qr,
                alt: t('pairCode'),
                title: t('scanHint'),
                style: {
                  width: 88, height: 88, flex: '0 0 auto', borderRadius: 4,
                  background: '#ffffff', padding: 3, imageRendering: 'pixelated'
                }
              })
            : jsx('div', {
                style: {
                  width: 88, height: 88, flex: '0 0 auto', borderRadius: 4,
                  border: '1px dashed var(--ui-border, #3a3a3a)',
                  display: 'flex', alignItems: 'center', justifyContent: 'center',
                  fontSize: '0.625rem', color: 'var(--ui-text-tertiary, #8b8b8b)'
                },
                children: 'QR'
              }),
          jsxs('div', {
            style: { minWidth: 0, flex: '1 1 auto' },
            children: [
              jsx('div', {
                style: {
                  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                  fontSize: 21, letterSpacing: '0.16em', lineHeight: 1.1,
                  color: 'var(--ui-text, #e6e6e6)'
                },
                children: offer ? offer.code : '· · · · · ·'
              }),
              jsx('div', {
                style: {
                  marginTop: 5, fontSize: '0.625rem',
                  color: 'var(--ui-text-tertiary, #8b8b8b)'
                },
                children: offer ? t('codeLeft', offer.expires_in) : t('codeHint')
              }),
              offer
                ? jsx('button', {
                    type: 'button',
                    style: {
                      marginTop: 6, padding: 0, border: 0, background: 'transparent',
                      fontSize: '0.625rem', color: 'var(--ui-text-tertiary, #8b8b8b)',
                      textDecoration: 'underline', cursor: 'pointer'
                    },
                    onClick: () => onCopy(offer.payload),
                    children: t('copyLink')
                  })
                : null
            ]
          })
        ]
      })
    ]
  })
}

function CompanionPane() {
  const t = usePluginI18n(ID)
  const { status, devices: paired, limit, sessions: live, update, error, reload } = useBridgeSnapshot()
  const [updateOpen, setUpdateOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false) // state 更新是异步的，连点必须用 ref 守住
  const [notice, setNotice] = useState('')
  // 移除设备是「踢掉一台已经能连上来的手机」，不能单击即生效：行内两段式确认。
  const [confirmId, setConfirmId] = useState('')
  // 停止连接会断掉在线手机，也做两段式确认。
  const [confirmStop, setConfirmStop] = useState(false)

  const act = async (fn, okText) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    setNotice('')
    let opError = ''
    try {
      await fn()
    } catch (exc) {
      opError = describeError(exc)
    } finally {
      // 无论成功还是报错都重取一轮状态：否则失败后面板会停在旧状态上。
      reload()
      setNotice(opError || okText || '')
      setBusy(false)
      busyRef.current = false
    }
  }

  const running = Boolean(status && status.running)
  const tunnel = (status && status.tunnel) || null
  const tunnelUp = Boolean(tunnel && tunnel.running)
  const mode = (status && status.mode) || 'lan'
  const lanAddr = running && status.lan_addr ? status.lan_addr : ''
  const tunnelAddr = tunnel && (tunnel.url || tunnel.hostname)
    ? (tunnel.url || `https://${tunnel.hostname}`)
    : ''
  // 新后端返回 pairings 双码；旧后端只有当前通道的 pairing，兼容显示。
  const fallback = status && status.pairing ? { [status.pairing.mode]: status.pairing } : {}
  const pairings = (status && status.pairings) || fallback
  const lanOffer = pairings.lan || null
  const tunnelOffer = pairings.tunnel || null
  const onlineCount = Array.isArray(live) ? live.length : 0
  const pairedCount = Array.isArray(paired) ? paired.length : 0

  /// 相对时间：设备列表里「3 分钟前活跃」比一串绝对时间戳有用得多。
  const lastSeen = stamp => {
    const seconds = Math.max(0, Date.now() / 1000 - Number(stamp || 0))
    if (!Number.isFinite(seconds) || Number(stamp) <= 0) return ''
    if (seconds < 60) return t('justNow')
    if (seconds < 3600) return t('minutesAgo', Math.floor(seconds / 60))
    if (seconds < 86400) return t('hoursAgo', Math.floor(seconds / 3600))
    return t('daysAgo', Math.floor(seconds / 86400))
  }

  const start = nextMode =>
    act(async () => {
      // 远程：先把固定地址分配好（幂等，重复点不会重建隧道），再起命名隧道。
      // 没配开通凭据的机器后端会退回 quick tunnel：照旧能连，只是地址会漂移。
      if (nextMode === 'tunnel' && tunnel && tunnel.can_provision && !tunnel.hostname) {
        await getApi().rest('/tunnel/provision', { method: 'POST', body: {} })
      }
      // 只开连接，不出码：配对码必须手动点「生成配对码」才签发（3 分钟有效）。
      // 码常驻等于持续敞开的兑换窗口；手动出码把暴露面收窄到确实要配对的几分钟。
      await getApi().rest('/start', { method: 'POST', body: { mode: nextMode } })
    }, t('started'))

  const issue = nextMode =>
    act(() => getApi().rest('/pairing', { method: 'POST', body: { mode: nextMode } }), t('codeIssued'))

  const provision = () =>
    act(() => getApi().rest('/tunnel/provision', { method: 'POST', body: {} }), t('provisioned'))

  const stop = () => {
    setConfirmStop(false)
    return act(() => getApi().rest('/stop', { method: 'POST', body: {} }), t('stopped'))
  }

  const revoke = deviceId =>
    act(() => getApi().rest(`/devices/${deviceId}`, { method: 'DELETE' }), t('revoked'))

  const copy = async text => {
    try {
      await navigator.clipboard.writeText(text)
      haptic('tap')
      setNotice(t('copied'))
    } catch {
      setNotice(t('copyFailed'))
    }
  }

  return jsxs('div', {
    className: 'flex h-full flex-col gap-2.5 overflow-y-auto p-3 text-sm',
    children: [
      // 品牌头：应用图标 + 名称 + 主机状态 + 停止连接。
      // 多机开发者第一眼要回答「我现在连的是哪台机器」。
      jsxs('div', {
        style: {
          border: '1px solid var(--ui-border, #3a3a3a)', borderRadius: 6,
          padding: '10px 12px', background: 'rgba(127,127,127,0.06)'
        },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: 9, minWidth: 0 },
            children: [
              jsx('img', {
                src: APP_ICON,
                alt: t('productName'),
                style: {
                  width: 34, height: 34, flex: '0 0 auto', borderRadius: 7,
                  background: '#ffffff', objectFit: 'contain'
                }
              }),
              jsxs('div', { style: { minWidth: 0, flex: '1 1 auto' }, children: [
                jsx('div', {
                  style: {
                    fontSize: '0.875rem', fontWeight: 600,
                    color: 'var(--ui-text, #e6e6e6)', lineHeight: 1.2
                  },
                  children: t('productName')
                }),
                jsxs('div', {
                  style: {
                    display: 'flex', alignItems: 'center', gap: 5, marginTop: 3,
                    fontSize: '0.6875rem', color: 'var(--ui-text-tertiary, #8b8b8b)'
                  },
                  children: [
                    jsx(Dot, { tone: running ? 'ok' : 'idle' }),
                    jsx('span', {
                      style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
                      children: (status && status.host_name) || t('hostFallback')
                    }),
                  ]
                })
              ] }),
              confirmStop
                ? jsxs('div', {
                    style: { display: 'flex', gap: 4, flex: '0 0 auto' },
                    children: [
                      jsx(ActionButton, { variant: 'danger', disabled: busy, onClick: stop, children: t('confirmStop') }),
                      jsx(ActionButton, { disabled: busy, onClick: () => setConfirmStop(false), children: t('cancel') })
                    ]
                  })
                : jsx(ActionButton, {
                    variant: 'danger', disabled: busy || !running,
                    onClick: () => setConfirmStop(true),
                    title: t('stopConnection'), children: t('stopConnection')
                  })
            ]
          }),
          jsx('div', {
            style: {
              marginTop: 8, fontSize: '0.625rem',
              color: 'var(--ui-text-tertiary, #8b8b8b)',
              fontVariantNumeric: 'tabular-nums'
            },
            children: running
              ? t('bridgeUp', status.bridge_port)
              : t('bridgeDown')
          })
        ]
      }),

      // 两条通道并列：各自出码、各自启停，切换不再把对方的码作废。
      jsx(ConnectionCard, {
        mode: 'lan',
        title: t('lan'),
        hint: t('lanHint'),
        address: lanAddr,
        statusText: lanAddr ? t('lanReady') : t('lanDown'),
        tone: lanAddr ? 'ok' : 'idle',
        offer: lanOffer,
        ready: Boolean(lanAddr),
        busy,
        needProvision: false,
        provisionTitle: '',
        provisionBlocked: false,
        onStart: () => start('lan'),
        onIssue: () => issue('lan'),
        onProvision: () => {},
        onCopy: copy,
        t
      }),
      jsx(ConnectionCard, {
        mode: 'tunnel',
        title: t('tunnel'),
        hint: t('tunnelHint'),
        address: tunnelAddr
          ? (tunnelUp ? `${tunnel.kind === 'named' ? t('fixedTag') : t('quickTag')} · ${tunnelAddr}` : `${tunnelAddr} · ${t('tunnelDown')}`)
          : t('tunnelHint'),
        statusText: tunnelUp ? (tunnel.kind === 'named' ? t('fixedTag') : t('quickTag')) : t('tunnelDown'),
        tone: tunnelUp ? 'ok' : (tunnelAddr ? 'warn' : 'idle'),
        offer: tunnelOffer,
        ready: Boolean(tunnelAddr),
        busy,
        // 有凭据 → 真能开通；没凭据 → 也要把按钮摆出来，点一下才知道缺什么
        // （后端把缺的键写进 provision_blocked）。否则缺凭据的机器上看不到
        // 任何「开通」入口，只能一直用会漂移的临时地址。
        needProvision: Boolean(tunnel && !tunnel.hostname
          && (tunnel.can_provision || tunnel.provision_blocked)),
        provisionTitle: (tunnel && tunnel.provision_blocked) || '',
        provisionBlocked: Boolean(tunnel && tunnel.provision_blocked),
        onStart: () => start('tunnel'),
        onIssue: () => issue('tunnel'),
        onProvision: provision,
        onCopy: copy,
        t
      }),

      // 隧道断了：给一条明确提示 + 一键重连。
      // 只显示地址等于骗人——扫码会直接拿到 Cloudflare 530 / 1033。
      tunnelAddr && !tunnelUp
        ? jsxs('div', {
            style: {
              display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8,
              border: '1px solid var(--ui-warning, #d99a2b)', borderRadius: 4,
              padding: '6px 10px', fontSize: '0.6875rem',
              color: 'var(--ui-warning, #d99a2b)'
            },
            children: [
              jsx('span', { children: (tunnel && tunnel.error) || t('tunnelDownHint') }),
              jsx('button', {
                type: 'button', disabled: busy,
                style: {
                  flex: '0 0 auto', textDecoration: 'underline', cursor: 'pointer',
                  opacity: busy ? 0.45 : 1
                },
                onClick: () => start('tunnel'),
                children: t('tunnelRetry')
              })
            ]
          })
        : null,

      // 已配对设备：逐条渲染，而不是只给一个数字——名字认得出是哪台手机才有用。
      jsxs('div', {
        className: 'flex flex-col gap-1.5',
        children: [
          jsxs('div', {
            className: 'flex items-center justify-between text-[0.6875rem] text-(--ui-text-tertiary)',
            children: [
              jsx('span', {
                children: [
                  t('devices', limit ? `${pairedCount} / ${limit}` : pairedCount),
                  onlineCount > 0 ? ` · ${t('online', onlineCount)}` : ''
                ].join('')
              }),
              jsx('button', {
                type: 'button',
                style: {
                  padding: 0, border: 0, background: 'transparent', cursor: 'pointer',
                  fontSize: '0.6875rem', color: 'var(--ui-text-tertiary, #8b8b8b)'
                },
                onClick: () => act(() => getApi().rest('/diagnostic'), ''),
                children: t('diagnostic')
              })
            ]
          }),

          pairedCount === 0
            ? jsx('div', {
                style: {
                  border: '1px dashed var(--ui-border, #3a3a3a)', borderRadius: 4,
                  padding: '8px 10px', fontSize: '0.6875rem',
                  color: 'var(--ui-text-tertiary, #8b8b8b)'
                },
                children: t('noDevices')
              })
            : null,

          ...(paired || []).map(device => {
            const deviceId = device.device_id || ''
            const session = (live || []).find(item => item.device_id === deviceId)
            const seen = lastSeen(device.last_seen_at)
            const meta = [device.platform, device.app_version ? `App ${device.app_version}` : '', seen]
              .filter(Boolean)
              .join(' · ')
            return jsxs(
              'div',
              {
                style: {
                  border: '1px solid var(--ui-border, #3a3a3a)', borderRadius: 4,
                  padding: '7px 10px'
                },
                children: [
                  jsxs('div', {
                    style: { display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 },
                    children: [
                      jsxs('div', {
                        style: { display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 },
                        children: [
                          jsx(Dot, { tone: session ? 'ok' : 'idle' }),
                          jsxs('div', {
                            style: { minWidth: 0 },
                            children: [
                              jsxs('div', {
                                style: { display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 },
                                children: [
                                  jsx('span', {
                                    className: 'truncate text-[0.8125rem]',
                                    children: device.name || t('unnamedDevice')
                                  }),
                                  session
                                    ? jsx('span', {
                                        style: {
                                          flex: '0 0 auto', borderRadius: 3, padding: '0 3px',
                                          fontSize: '0.5625rem',
                                          background: 'rgba(46, 139, 87, 0.14)',
                                          color: 'var(--ui-success, #2E8B57)'
                                        },
                                        children: t('onlineNow')
                                      })
                                    : null
                                ]
                              }),
                              jsx('div', {
                                className: 'truncate text-[0.625rem] text-(--ui-text-tertiary)',
                                children: meta || t('neverSeen')
                              })
                            ]
                          })
                        ]
                      }),
                      // 两段式移除：先点「移除」变确认，再点才真踢掉，避免误触断掉在用的手机。
                      confirmId === deviceId
                        ? jsxs('div', {
                            style: { display: 'flex', alignItems: 'center', gap: 6, flex: '0 0 auto' },
                            children: [
                              jsx('button', {
                                type: 'button',
                                style: { fontSize: '0.625rem', color: 'var(--ui-danger, #d94f3d)', cursor: 'pointer' },
                                onClick: () => { setConfirmId(''); revoke(deviceId) },
                                children: t('confirmRemove')
                              }),
                              jsx('button', {
                                type: 'button',
                                style: { fontSize: '0.625rem', color: 'var(--ui-text-tertiary)', cursor: 'pointer' },
                                onClick: () => setConfirmId(''),
                                children: t('cancel')
                              })
                            ]
                          })
                        : jsx('button', {
                            type: 'button',
                            style: {
                              flex: '0 0 auto', fontSize: '0.625rem',
                              color: 'var(--ui-text-tertiary)', cursor: 'pointer'
                            },
                            onClick: () => setConfirmId(deviceId),
                            children: t('remove')
                          })
                    ]
                  }),
                  session
                    ? jsx('div', {
                        className: 'mt-1 text-[0.625rem] text-(--ui-text-tertiary)',
                        children: t('sessionMeta', {
                          peer: session.peer || '-',
                          frames: (session.frames_in || 0) + (session.frames_out || 0),
                          since: lastSeen(session.connected_at) || '-'
                        })
                      })
                    : null
                ]
              },
              deviceId
            )
          })
        ]
      }),

      // 提示
      notice
        ? jsx('div', { className: 'text-[0.6875rem] text-(--ui-text-tertiary)', children: notice })
        : null,
      error
        ? jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: 6 },
            children: [
              jsx(Dot, { tone: 'bad' }),
              jsx('span', { className: 'text-[0.6875rem] text-(--ui-text-tertiary)', children: error })
            ]
          })
        : null,

      // 底部：说明 + 版本号/更新提示。版本号单独起一行——贴在主机名后面会被省略号一起截掉，
      // 而排障时第一句要问的恰恰是「你装的是哪个版本」。点版本号弹出仓库更新提示词。
      jsxs('div', {
        className: 'mt-auto flex flex-col gap-1 text-[0.625rem] leading-relaxed text-(--ui-text-tertiary)',
        children: [
          jsx('div', { children: t('footnote') }),
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' },
            children: [
              jsx('button', {
                type: 'button',
                onClick: () => setUpdateOpen(true),
                title: t('updateHintTitle'),
                style: {
                  border: 'none', background: 'transparent', padding: 0,
                  color: (update && update.has_update)
                    ? 'var(--ui-warning, #d99a2b)'
                    : 'var(--ui-text-tertiary, #8b8b8b)',
                  font: 'inherit', fontVariantNumeric: 'tabular-nums',
                  cursor: 'pointer', textDecoration: 'underline',
                  textUnderlineOffset: 2, textDecorationStyle: 'dotted'
                },
                children: status && status.version ? `v${status.version}` : t('updateHintTitle')
              }),
              update && update.has_update
                ? jsx('button', {
                    type: 'button',
                    onClick: () => setUpdateOpen(true),
                    style: {
                      border: '1px solid var(--ui-warning, #d99a2b)',
                      borderRadius: 4, background: 'rgba(217,154,43,0.10)',
                      color: 'var(--ui-warning, #d99a2b)',
                      fontSize: '0.625rem', lineHeight: 1.4, padding: '0 5px',
                      cursor: 'pointer'
                    },
                    children: t('updateAvailable', { latest: update.latest })
                  })
                : null
            ]
          })
        ]
      }),
      updateOpen
        ? jsx(UpdateDialog, {
            t, status, update,
            onCopy: copy,
            onClose: () => setUpdateOpen(false)
          })
        : null
    ]
  })
}

/**
 * 打开面板。
 *
 * 唯一的内置入口是侧栏导航（`SIDEBAR_NAV_AREA` + `ROUTES_AREA`）：它在
 * 「新建会话 / 技能与工具 / …」那一排里、搜索框正上方，点击即切到本插件
 * 自己的页面。命令面板提供键盘入口；旧桌面端若没有路由区，退回
 * `openWorkspace`（主区磁贴）/ `revealPane`。
 */
function openPanel() {
  haptic('tap')

  const sd = host

  // 首选：直接切到插件自己的路由页（与侧栏导航项同一个目的地）
  if (sd && typeof sd.navigate === 'function') {
    try {
      sd.navigate(ROUTE_PATH)
      return
    } catch (exc) {
      console.warn('[hermes-mobile-partner] navigate failed', exc)
    }
  }

  if (sd && typeof sd.openWorkspace === 'function') {
    try {
      sd.openWorkspace(ID, {
        dock: { pane: 'workspace', pos: 'right' },
        minWidth: '20rem',
        render: () => jsx(CompanionPane, {}),
        title: 'Hermes移动伴侣'
      })
      return
    } catch (exc) {
      console.warn('[hermes-mobile-partner] openWorkspace failed', exc)
    }
  }

  // 旧桌面端：若面板曾被布局树采纳，直接揭示它
  if (sd && typeof sd.revealPane === 'function') {
    try {
      sd.revealPane(`${ID}:pane`)
      return
    } catch (exc) {
      console.warn('[hermes-mobile-partner] revealPane failed', exc)
    }
  }

  sd.notify({ kind: 'info', message: '此版本桌面端不支持打开面板，请升级 Hermes Desktop' })
}

export default {
  id: ID,
  name: 'Hermes移动伴侣',
  defaultEnabled: true,
  register(ctx) {
    api = ctx

    ctx.i18n.register({
      zh: {
        title: 'Hermes移动伴侣',
        navLabel: 'Hermes移动伴侣',
        productName: 'Hermes Mobile · 移动伴侣',
        bridgeUp: port => `桥已就绪 · :${port}`,
        bridgeDown: '桥未启动',
        lan: '局域网',
        lanHint: '同一 Wi-Fi，手机直连',
        lanReady: '已就绪',
        lanDown: '未开启',
        tunnel: '远程',
        tunnelHint: '外网访问，需要隧道',
        tunnelDown: '隧道未连接',
        tunnelDownHint: '远程隧道未就绪，请点「重新连接」后再生成远程配对码',
        tunnelRetry: '重新连接',
        fixedTag: '固定地址',
        quickTag: '临时地址',
        fixedAddr: '固定地址',
        copyAddr: '复制地址',
        pairCode: '配对码',
        generateCode: '生成配对码',
        startConnection: '开启连接',
        reconnect: '重新连接',
        stopConnection: '停止连接',
        confirmStop: '确认停止',
        codeIssued: '配对码已生成',
        started: '已启动',
        stopped: '连接已停止',
        provision: '开通固定地址',
        provisionMissing: '配置开通凭据',
        provisioned: '固定地址已就绪',
        refresh: '重新生成',
        codeLeft: sec => `${sec}s 后失效`,
        codeHint: '点上方「生成配对码」出码，3 分钟有效',
        scanHint: '手机扫码直接连，或复制链接粘贴',
        copyLink: '复制连接链接',
        copied: '已复制',
        copyFailed: '复制失败，请手动选择',
        devices: n => `已配对 ${n} 台`,
        online: n => `${n} 台在线`,
        hostFallback: 'Hermes 主机',
        hostUnknown: '主机信息读取中…',
        hostMeta: ({ protocol, kind, install }) => `协议 v${protocol} · ${kind} · 安装 ${install}`,
        noDevices: '还没有手机连上来，扫码配对后会出现在这里',
        unnamedDevice: '未命名设备',
        neverSeen: '从未连接',
        onlineNow: '在线',
        remove: '移除',
        confirmRemove: '确认移除',
        cancel: '取消',
        sessionMeta: ({ peer, frames, since }) => `通道 ${peer} · ${frames} 帧 · ${since}接入`,
        justNow: '刚刚',
        minutesAgo: n => `${n} 分钟前`,
        hoursAgo: n => `${n} 小时前`,
        daysAgo: n => `${n} 天前`,
        diagnostic: '诊断信息',
        revoked: '已移除',
        openPanel: '打开移动伴侣面板',
        footnote: '配对码点「生成配对码」才签发，3 分钟有效、一次一用。两条通道各自独立，手机不会拿到任何 Hermes 票据。',
        updateHintTitle: '查看 GitHub 仓库 hermes-mobile-partner插件版本更新',
        updateAvailable: ({ latest }) => `有新版本 v${latest}`,
        updateTitle: 'hermes-mobile-partner插件版本更新',
        updateCurrent: ({ current }) => `当前已安装：v${current}`,
        updateLatest: ({ latest }) => `GitHub 仓库最新版：v${latest}`,
        updateRepoLabel: 'GitHub 仓库',
        updateCopyPrompt: '复制更新提示词',
        updateCopyCommand: '复制更新命令',
        updatePrompt: ({ current, latest, repo, command }) =>
          `请帮我把 Hermes 的 hermes-mobile-partner插件更新到 GitHub 仓库最新版（当前 v${current || '?'}，仓库最新 v${latest || '?'}）。\n` +
          `仓库地址：${repo}\n` +
          `请执行：${command}\n` +
          `若子目录安装失败，请用 hermes plugins install ${repo} --ref <最新提交SHA> 重装，完成后运行 hermes plugins validate plugin/ 并重启网关，确认面板左下角版本号已更新。`
      },
      en: {
        title: 'Hermes Mobile Partner',
        navLabel: 'Hermes Mobile Partner',
        productName: 'Hermes Mobile · Partner',
        bridgeUp: port => `bridge up · :${port}`,
        bridgeDown: 'bridge stopped',
        lan: 'LAN',
        lanHint: 'Same Wi-Fi, direct',
        lanReady: 'ready',
        lanDown: 'stopped',
        tunnel: 'Remote',
        tunnelHint: 'WAN, needs a tunnel',
        tunnelDown: 'tunnel down',
        tunnelDownHint: 'Remote tunnel not ready — reconnect before scanning the remote code',
        tunnelRetry: 'Reconnect',
        fixedTag: 'fixed address',
        quickTag: 'temporary address',
        fixedAddr: 'Fixed address',
        copyAddr: 'Copy address',
        pairCode: 'Pairing code',
        generateCode: 'Generate code',
        startConnection: 'Start connection',
        reconnect: 'Reconnect',
        stopConnection: 'Stop connection',
        confirmStop: 'Confirm stop',
        codeIssued: 'Pairing code generated',
        started: 'Started',
        stopped: 'Connection stopped',
        provision: 'Provision fixed address',
        provisionMissing: 'Configure credentials',
        provisioned: 'Fixed address ready',
        refresh: 'Regenerate',
        codeLeft: sec => `expires in ${sec}s`,
        codeHint: 'Tap "Generate pairing code" to issue one (valid for 3 min)',
        scanHint: 'Scan with the phone, or paste the link',
        copyLink: 'Copy pairing link',
        copied: 'Copied',
        copyFailed: 'Copy failed — select manually',
        devices: n => `${n} paired`,
        online: n => `${n} online`,
        hostFallback: 'Hermes host',
        hostUnknown: 'Reading host info…',
        hostMeta: ({ protocol, kind, install }) => `protocol v${protocol} · ${kind} · install ${install}`,
        noDevices: 'No phone yet — scan the code and it shows up here',
        unnamedDevice: 'Unnamed device',
        neverSeen: 'never connected',
        onlineNow: 'live',
        remove: 'Remove',
        confirmRemove: 'Confirm',
        cancel: 'Cancel',
        sessionMeta: ({ peer, frames, since }) => `${peer} · ${frames} frames · connected ${since}`,
        justNow: 'just now',
        minutesAgo: n => `${n} min ago`,
        hoursAgo: n => `${n} h ago`,
        daysAgo: n => `${n} d ago`,
        diagnostic: 'Diagnostics',
        revoked: 'Removed',
        openPanel: 'Open Hermes Mobile Partner panel',
        footnote: 'Codes last 5 minutes and work once. LAN and remote codes are independent; the phone never receives a Hermes ticket.',
        updateHintTitle: 'Check GitHub updates for the hermes-mobile-partner plugin',
        updateAvailable: ({ latest }) => `Update v${latest} available`,
        updateTitle: 'hermes-mobile-partner plugin update',
        updateCurrent: ({ current }) => `Installed: v${current}`,
        updateLatest: ({ latest }) => `Latest on GitHub: v${latest}`,
        updateRepoLabel: 'GitHub repository',
        updateCopyPrompt: 'Copy update prompt',
        updateCopyCommand: 'Copy update command',
        updatePrompt: ({ current, latest, repo, command }) =>
          `Please update the hermes-mobile-partner plugin to the latest GitHub version (installed v${current || '?'}, latest v${latest || '?'}).\n` +
          `Repository: ${repo}\n` +
          `Run: ${command}\n` +
          `If subdirectory install fails, reinstall with hermes plugins install ${repo} --ref <latest-SHA>, then run hermes plugins validate plugin/ and restart the gateway so the version in the panel footer updates.`
      }
    })

    ctx.register({
      id: 'pane',
      area: 'panes',
      title: ctx.i18n.t('title'),
      // 保留一个可被布局树采纳/被 revealPane 揭示的面板定义。
      // 主入口是侧栏导航 + 路由页；旧桌面端才走 revealPane 降级。
      data: { placement: 'right', width: '20rem', collapsible: true },
      render: () => jsx(CompanionPane, {})
    })

    // 主入口：插件自己的页面。侧栏导航项指向它，点击即切过来。
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: ROUTE_PATH },
      render: () => jsx('div', { className: 'h-full overflow-y-auto', children: jsx(CompanionPane, {}) })
    })

    // 侧栏导航项 —— 落在「新建会话 / 技能与工具 / …」那一排，搜索框正上方。
    // order 让「看板」之后、搜索框之前，和核心内置行同一套外观。
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      order: 60,
      data: {
        codicon: 'device-mobile',
        label: ctx.i18n.t('navLabel'),
        path: ROUTE_PATH
      }
    })

    // 命令面板入口：⌘K 输入"移动/配对"即可打开
    ctx.register({
      id: 'open',
      area: PALETTE_AREA,
      data: {
        id: 'hermes-mobile-partner.open',
        label: ctx.i18n.t('openPanel'),
        keywords: ['companion', 'mobile', 'pair', 'qr', '移动', '配对', '二维码'],
        run: openPanel
      }
    })

    ctx.onDispose(() => {
      api = null
    })
  }
}
