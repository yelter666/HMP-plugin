/**
 * Hermes移动伴侣 —— 桌面面板（统一包桌面半）。
 *
 * 加载方式：`$HERMES_HOME/plugins/hermes-companion/desktop/plugin.js`
 * 纯 ESM、不编译：UI 用 jsx() 调用，可 import 的只有
 * `@hermes/plugin-sdk` / `react` / `react/jsx-runtime`。
 *
 * P1 范围：侧栏导航入口 + 右侧面板 + 二维码出码 + 设备管理。
 * 二维码由后端 `core/hermes_companion/qr.py` 生成 data URI，面板只显示，
 * 不引第三方图形库（载荷含局域网地址与一次性码，不能外发给在线二维码服务）。
 */
import { haptic, host, PALETTE_AREA, ROUTES_AREA, SIDEBAR_NAV_AREA, usePluginI18n } from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useRef, useState } from 'react'

const ID = 'hermes-companion'

/// 插件自己的页面地址。侧栏导航项与 openPanel 都用它，避免两处写死不同值。
const ROUTE_PATH = '/hermes-companion'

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
 * 面板数据源：一次轮询同时取「状态 + 已配对设备 + 在线会话」。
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
      width: '7px',
      height: '7px',
      borderRadius: '999px',
      background: color,
      display: 'inline-block',
      flex: '0 0 auto'
    }
  })
}

function Row({ children }) {
  return jsx('div', {
    className: 'flex items-center gap-2',
    children
  })
}

function Card({ active, title, subtitle, onClick }) {
  return jsxs('button', {
    type: 'button',
    onClick,
    className: [
      'w-full rounded-md border px-2.5 py-2 text-left transition-colors',
      active
        ? 'border-(--ui-border-strong, #b9b9b9) bg-(--chrome-action-hover)'
        : 'border-(--ui-border, #dcdcdc) hover:bg-(--chrome-action-hover)'
    ].join(' '),
    children: [
      jsx('div', { className: 'text-[0.8125rem] font-medium', children: title }),
      jsx('div', {
        className: 'truncate text-[0.6875rem] text-(--ui-text-tertiary)',
        children: subtitle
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
  const pairing = status && status.pairing
  const mode = (status && status.mode) || 'lan'
  const tunnel = (status && status.tunnel) || null
  // 隧道是否真的可用：桥在跑 ≠ 隧道在跑。cloudflared 被外部杀掉后，
  // 以前这里只看桥状态，于是面板显示地址、用户扫码却拿到 HTTP 530。
  const tunnelUp = Boolean(tunnel && tunnel.running)
  const remoteAddr =
    status && status.public_addr && mode === 'tunnel' ? status.public_addr : ''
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

  const start = async nextMode =>
    act(async () => {
      // 远程：先把固定地址分配好（幂等，重复点不会重建隧道），再起命名隧道。
      // 没配开通凭据的机器后端会退回 quick tunnel：照旧能连，只是地址会漂移。
      if (nextMode === 'tunnel' && status && status.tunnel && status.tunnel.can_provision
          && !status.tunnel.hostname) {
        await getApi().rest('/tunnel/provision', { method: 'POST', body: {} })
      }
      const started = await getApi().rest('/start', { method: 'POST', body: { mode: nextMode } })
      // 新后端 start() 自动出码；旧进程没有这一步时显式补一次，别让用户对着
      // 「先选一种连接方式」干等。只补一次，且已有有效码就不覆盖。
      const current = started && started.pairing
        ? started
        : await getApi().rest('/status')
      if (!current || !current.pairing) {
        await getApi().rest('/pairing', { method: 'POST', body: { mode: nextMode } })
      }
    }, t('started'))

  const issue = nextMode =>
    act(() => getApi().rest('/pairing', { method: 'POST', body: { mode: nextMode } }), '')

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
    className: 'flex h-full flex-col gap-3 overflow-y-auto p-3 text-sm',
    children: [
      // 主机卡：解决「我现在连的是哪台机器、跑的是哪版」——多机开发者最常问的两句。
      jsxs('div', {
        className: 'rounded-md border border-(--ui-border, #dcdcdc) px-2.5 py-2',
        children: [
          jsxs('div', {
            className: 'flex items-center justify-between gap-2',
            children: [
              jsxs(Row, {
                children: [
                  jsx(Dot, { tone: running ? 'ok' : 'idle' }),
                  jsx('div', {
                    className: 'truncate text-[0.8125rem] font-medium',
                    children: (status && status.host_name) || t('hostFallback')
                  })
                ]
              }),
              status && status.version
                ? jsx('span', {
                    style: {
                      flex: '0 0 auto',
                      border: '1px solid var(--ui-border, #dcdcdc)',
                      borderRadius: 4,
                      padding: '1px 5px',
                      fontSize: '0.625rem',
                      color: 'var(--ui-text-tertiary)',
                      fontVariantNumeric: 'tabular-nums'
                    },
                    children: `v${status.version}`
                  })
                : null
            ]
          }),
          jsx('div', {
            className: 'mt-1 text-[0.6875rem] text-(--ui-text-tertiary)',
            children: running ? t('bridgeUp', status.bridge_port) : t('bridgeDown')
          }),
          jsx('div', {
            className: 'mt-0.5 text-[0.625rem] text-(--ui-text-tertiary)',
            children: status
              ? t('hostMeta', {
                  protocol: status.protocol || '-',
                  kind: status.host_kind || '-',
                  install: shortId(status.install_id)
                })
              : t('hostUnknown')
          })
        ]
      }),

      // 两个连接模式
      jsxs('div', {
        className: 'flex flex-col gap-1.5',
        children: [
          jsx(Card, {
            active: mode === 'lan',
            title: t('lan'),
            subtitle: running && status.lan_addr ? status.lan_addr : t('lanHint'),
            onClick: () => start('lan')
          }),
          jsx(Card, {
            active: mode === 'tunnel',
            title: t('tunnel'),
            // 隧道断了就明说：只显示地址会让人以为一切正常，然后扫码拿到 530。
            subtitle: remoteAddr
              ? (tunnelUp ? remoteAddr : `${remoteAddr} · ${t('tunnelDown')}`)
              : t('tunnelHint'),
            onClick: () => start('tunnel')
          })
        ]
      }),

      // 隧道断了：给一条明确提示 + 一键重连。
      // 只显示地址等于骗人——扫码会直接拿到 Cloudflare 530 / 1033。
      remoteAddr && !tunnelUp
        ? jsxs('div', {
            style: {
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              gap: 8,
              border: '1px solid var(--ui-warning, #d99a2b)',
              borderRadius: 4,
              padding: '6px 10px',
              fontSize: '0.6875rem',
              color: 'var(--ui-warning, #d99a2b)'
            },
            children: [
              jsx('span', {
                children: (tunnel && tunnel.error) || t('tunnelDownHint')
              }),
              jsx('button', {
                type: 'button',
                style: { flex: '0 0 auto', textDecoration: 'underline' },
                onClick: () => start('tunnel'),
                children: t('tunnelRetry')
              })
            ]
          })
        : null,

      // 固定地址：只在已分配时出现，避免给没配开通凭据的用户一个死入口。
      status && status.tunnel && status.tunnel.hostname
        ? jsxs('div', {
            className: 'flex items-center justify-between px-1 text-[0.6875rem] text-(--ui-text-tertiary)',
            children: [
              jsx('span', { children: `${t('fixedAddr')} · ${status.tunnel.hostname}` }),
              jsx('button', {
                type: 'button',
                className: 'hover:text-foreground',
                onClick: () => copy(status.tunnel.url || `https://${status.tunnel.hostname}`),
                children: t('copyAddr')
              })
            ]
          })
        : null,

      // 配对：左边二维码，右边码与链接。
      // 二维码由后端生成（data URI），面板只负责显示——插件 SDK 没有画图能力，
      // 而载荷里带局域网地址与一次性码，不能外发到任何在线二维码服务。
      jsxs('div', {
        className: 'rounded-md border border-(--ui-border, #dcdcdc) px-2.5 py-2.5',
        children: [
          jsxs('div', {
            className: 'flex items-center justify-between',
            children: [
              jsx('div', { className: 'text-[0.6875rem] text-(--ui-text-tertiary)', children: t('pairCode') }),
              jsx('button', {
                type: 'button',
                className: 'text-[0.6875rem] text-(--ui-text-tertiary) hover:text-foreground',
                onClick: () => issue(mode),
                children: t('refresh')
              })
            ]
          }),
          jsxs('div', {
            // 布局尺寸一律走内联样式：插件样式产物不含新加的任意值类名，
            // 用 h-[116px] 会被忽略，二维码按原尺寸铺满面板。
            style: { display: 'flex', alignItems: 'flex-start', gap: 12, marginTop: 8 },
            children: [
              pairing && pairing.qr
                ? jsx('img', {
                    src: pairing.qr,
                    alt: t('pairCode'),
                    title: t('scanHint'),
                    style: {
                      width: 116,
                      height: 116,
                      flex: '0 0 auto',
                      borderRadius: 4,
                      background: '#ffffff',
                      padding: 4,
                      imageRendering: 'pixelated'
                    }
                  })
                : jsx('div', {
                    style: {
                      width: 116,
                      height: 116,
                      flex: '0 0 auto',
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      borderRadius: 4,
                      border: '1px dashed var(--ui-border, #dcdcdc)',
                      fontSize: '0.6875rem',
                      color: 'var(--ui-text-tertiary)'
                    },
                    children: 'QR'
                  }),
              jsxs('div', {
                style: { minWidth: 0, flex: '1 1 auto' },
                children: [
                  jsx('div', {
                    style: {
                      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                      fontSize: 22,
                      letterSpacing: '0.18em',
                      lineHeight: 1.1
                    },
                    children: pairing ? pairing.code : '· · · · · ·'
                  }),
                  jsx('div', {
                    style: { marginTop: 6, fontSize: '0.6875rem', color: 'var(--ui-text-tertiary)' },
                    children: pairing ? t('codeLeft', pairing.expires_in) : t('codeHint')
                  }),
                  jsx('div', {
                    style: { marginTop: 4, fontSize: '0.6875rem', color: 'var(--ui-text-tertiary)' },
                    children: pairing ? t('scanHint') : ''
                  }),
                  pairing
                    ? jsx('button', {
                        type: 'button',
                        className: 'mt-1.5 text-[0.6875rem] text-(--ui-text-tertiary) underline underline-offset-2 hover:text-foreground',
                        onClick: () => copy(pairing.payload),
                        children: t('copyLink')
                      })
                    : null
                ]
              })
            ]
          })
        ]
      }),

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
                className: 'hover:text-foreground',
                onClick: () => act(() => getApi().rest('/diagnostic'), ''),
                children: t('diagnostic')
              })
            ]
          }),

          pairedCount === 0
            ? jsx('div', {
                style: {
                  border: '1px dashed var(--ui-border, #dcdcdc)',
                  borderRadius: 4,
                  padding: '8px 10px',
                  fontSize: '0.6875rem',
                  color: 'var(--ui-text-tertiary)'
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
                  border: '1px solid var(--ui-border, #dcdcdc)',
                  borderRadius: 4,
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
                          jsx('div', {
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
                                          flex: '0 0 auto',
                                          borderRadius: 3,
                                          padding: '0 3px',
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
                                style: { fontSize: '0.625rem', color: 'var(--ui-danger, #d94f3d)' },
                                onClick: () => {
                                  setConfirmId('')
                                  revoke(deviceId)
                                },
                                children: t('confirmRemove')
                              }),
                              jsx('button', {
                                type: 'button',
                                style: { fontSize: '0.625rem', color: 'var(--ui-text-tertiary)' },
                                onClick: () => setConfirmId(''),
                                children: t('cancel')
                              })
                            ]
                          })
                        : jsx('button', {
                            type: 'button',
                            style: {
                              flex: '0 0 auto',
                              fontSize: '0.625rem',
                              color: 'var(--ui-text-tertiary)'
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
        ? jsxs(Row, {
            children: [
              jsx(Dot, { tone: 'bad' }),
              jsx('span', { className: 'text-[0.6875rem] text-(--ui-text-tertiary)', children: error })
            ]
          })
        : null,

      jsx('div', {
        className: 'mt-auto text-[0.625rem] leading-relaxed text-(--ui-text-tertiary)',
        children: t('footnote')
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
        bridgeUp: port => `桥已就绪 · :${port}`,
        bridgeDown: '桥未启动',
        lan: '局域网',
        lanHint: '同一 Wi-Fi，手机直连',
        tunnel: '远程',
        tunnelHint: '外网访问，需要隧道',
        tunnelDown: '隧道未连接',
        tunnelDownHint: 'cloudflared 未在运行，扫码会失败',
        tunnelRetry: '重新连接',
        fixedAddr: '固定地址',
        copyAddr: '复制地址',
        pairCode: '配对码',
        refresh: '重新生成',
        codeLeft: sec => `${sec}s 后失效`,
        codeHint: '点击上方连接方式即可出码',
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
        started: '已启动',
        openPanel: '打开移动伴侣面板',
        footnote: '配对码 5 分钟有效，一次一用。手机不会拿到任何 Hermes 票据。'
      },
      en: {
        title: 'Hermes Mobile Partner',
        navLabel: 'Hermes Mobile Partner',
        bridgeUp: port => `bridge up · :${port}`,
        bridgeDown: 'bridge stopped',
        lan: 'LAN',
        lanHint: 'Same Wi-Fi, direct',
        tunnel: 'Remote',
        tunnelHint: 'WAN, needs a tunnel',
        tunnelDown: 'tunnel down',
        tunnelDownHint: 'cloudflared is not running — scanning will fail',
        tunnelRetry: 'Reconnect',
        fixedAddr: 'Fixed address',
        copyAddr: 'Copy address',
        pairCode: 'Pairing code',
        refresh: 'Regenerate',
        codeLeft: sec => `expires in ${sec}s`,
        codeHint: 'Pick a connection above to get a code',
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
        started: 'Started',
        openPanel: 'Open Hermes Mobile Partner panel',
        footnote: 'Codes last 5 minutes and work once. The phone never receives a Hermes ticket.'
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
