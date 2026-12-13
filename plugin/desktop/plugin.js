/**
 * Hermes移动伴侣 —— 桌面面板（统一包桌面半）。
 *
 * 加载方式：`$HERMES_HOME/plugins/hermes-companion/desktop/plugin.js`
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

const ID = 'hermes-companion'

/// 插件自己的页面地址。侧栏导航项与 openPanel 都用它，避免两处写死不同值。
const ROUTE_PATH = '/hermes-companion'

/// Hermes Mobile 应用图标（64×64 PNG，来自设计仓库 design/icons/hermes-mobile）。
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
    return '插件未启用：终端执行 hermes plugins enable hermes-companion 后，⌘K 搜 “Reload desktop plugins”'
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

  // 操作（启动/出码/移除设备）之后要立刻反映真实状态：作废在途 poll 并重跑一轮。
  const reload = () => {
    generationRef.current++
    setReloadKey(key => key + 1)
  }
  return { status, devices, limit, sessions, error, reload }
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
  const { status, devices: paired, limit, sessions: live, error, reload } = useBridgeSnapshot()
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

      // 底部：说明 + 版本号。版本号单独起一行——贴在主机名后面会被省略号一起截掉，
      // 而排障时第一句要问的恰恰是「你装的是哪个版本」。
      jsxs('div', {
        className: 'mt-auto flex flex-col gap-1 text-[0.625rem] leading-relaxed text-(--ui-text-tertiary)',
        children: [
          jsx('div', { children: t('footnote') }),
          jsx('div', {
            style: { fontVariantNumeric: 'tabular-nums' },
            children: status && status.version ? `v${status.version}` : ''
          })
        ]
      })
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
      console.warn('[hermes-companion] navigate failed', exc)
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
      console.warn('[hermes-companion] openWorkspace failed', exc)
    }
  }

  // 旧桌面端：若面板曾被布局树采纳，直接揭示它
  if (sd && typeof sd.revealPane === 'function') {
    try {
      sd.revealPane(`${ID}:pane`)
      return
    } catch (exc) {
      console.warn('[hermes-companion] revealPane failed', exc)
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
        tunnelDownHint: 'cloudflared 未在运行，扫码会失败',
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
        footnote: '配对码点「生成配对码」才签发，3 分钟有效、一次一用。两条通道各自独立，手机不会拿到任何 Hermes 票据。'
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
        tunnelDownHint: 'cloudflared is not running — scanning will fail',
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
        footnote: 'Codes last 5 minutes and work once. LAN and remote codes are independent; the phone never receives a Hermes ticket.'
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
        id: 'hermes-companion.open',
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
