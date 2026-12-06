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

function useStatus(pollMs = 3000) {
  const [status, setStatus] = useState(null)
  const [error, setError] = useState('')
  // 轮询与手动刷新共用：任一来源返回前递增，让在途的旧响应自动失效。
  const generationRef = useRef(0)

  useEffect(() => {
    let alive = true
    const tick = async () => {
      const seq = ++generationRef.current
      try {
        const next = await getApi().rest('/status')
        // 慢响应不能盖掉后到的新码/新状态。
        if (alive && seq === generationRef.current) {
          setStatus(next)
          setError('')
        }
      } catch (exc) {
        if (alive && seq === generationRef.current) setError(describeError(exc))
      }
    }
    tick()
    const timer = window.setInterval(tick, pollMs)
    return () => {
      alive = false
      generationRef.current++
      window.clearInterval(timer)
    }
  }, [pollMs])

  const applyStatus = next => {
    generationRef.current++ // 操作后的显式刷新也要作废在途 poll
    setStatus(next)
  }
  return { status, error, setStatus: applyStatus }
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
  const { status, error, setStatus } = useStatus()
  const [busy, setBusy] = useState(false)
  const busyRef = useRef(false) // state 更新是异步的，连点必须用 ref 守住
  const [notice, setNotice] = useState('')

  const act = async (fn, okText) => {
    if (busyRef.current) return
    busyRef.current = true
    setBusy(true)
    setNotice('')
    let opError = ''
    let statusError = ''
    try {
      await fn()
    } catch (exc) {
      opError = describeError(exc)
    } finally {
      // 无论操作成功还是报错，都刷新一次状态：否则失败后面板会停在旧状态上。
      try {
        setStatus(await getApi().rest('/status'))
      } catch (exc) {
        statusError = describeError(exc)
      } finally {
        // 操作本身的结果优先；状态刷新失败只作为次选提示，不覆盖成功信息。
        setNotice(opError || statusError || okText || '')
        setBusy(false)
        busyRef.current = false
      }
    }
  }

  const running = Boolean(status && status.running)
  const pairing = status && status.pairing
  const mode = (status && status.mode) || 'lan'
  const devices = (status && status.devices) || 0
  const online = (status && status.sessions) || 0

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
      // 头部状态
      jsxs('div', {
        className: 'flex items-center justify-between',
        children: [
          jsx('div', { className: 'font-medium', children: t('title') }),
          jsxs(Row, {
            children: [
              jsx(Dot, { tone: running ? 'ok' : 'idle' }),
              jsx('span', {
                className: 'text-[0.6875rem] text-(--ui-text-tertiary)',
                children: running ? t('bridgeUp', status && status.bridge_port) : t('bridgeDown')
              })
            ]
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
            subtitle:
              running && status.public_addr && mode === 'tunnel'
                ? status.public_addr
                : t('tunnelHint'),
            onClick: () => start('tunnel')
          })
        ]
      }),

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

      // 设备
      jsxs('div', {
        className: 'flex items-center justify-between text-[0.6875rem] text-(--ui-text-tertiary)',
        children: [
          jsxs('span', {
            children: [
              t('devices', devices),
              online > 0 ? ` · ${t('online', online)}` : ''
            ]
          }),
          jsx('button', {
            type: 'button',
            className: 'hover:text-foreground',
            onClick: () => act(() => getApi().rest('/diagnostic'), ''),
            children: t('diagnostic')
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
        devices: n => `已连接 ${n} 台`,
        online: n => `${n} 台在线`,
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
        devices: n => `${n} device(s) connected`,
        online: n => `${n} online`,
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
