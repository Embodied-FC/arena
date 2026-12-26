'use strict';

// The composer is also hosted in Studio. This transport only knows local Arena APIs.
(() => {
  const channel = crypto.randomUUID()
  const token = location.hash.slice(1)
  const validToken = /^[A-Za-z0-9_-]{43}$/.test(token)
  const active = new Set(['starting', 'waiting', 'running', 'stopping'])
  const storageKey = 'arena-composer-draft'
  const input = document.createElement('input')
  input.type = 'file'
  input.accept = '.efcmatch,.yaml,.yml'
  input.hidden = true
  document.body.append(input)

  let plan, mode = 'docker', revision = 0, dirty = false, fileName, error, notice, transportError
  let assets = { bodies: [], analysisAssets: [] }, docker = { state: 'checking' }, run = { state: 'idle' }
  let action, requestGeneration = 0, knownRun, timer

  function restore() {
    try {
      const saved = JSON.parse(sessionStorage.getItem(storageKey))
      if (saved?.plan?.version !== 2) return
      ;({ plan, mode, dirty, fileName } = saved)
    } catch { /* Storage is optional. */ }
  }
  function persist() {
    try { sessionStorage.setItem(storageKey, JSON.stringify({ plan, mode, dirty, fileName })) }
    catch { /* The editor remains usable when storage is disabled. */ }
  }
  function newPlan() {
    const body = assets.bodies.find(row => row.key === assets.defaultBody)?.key ?? assets.bodies[0]?.key
    return { version: 2, name: '训练赛', field: 'beijing2026', duration_s: 180, referee_balance: true,
      controllers: {}, robots: ['blue_1', 'red_1'].map(id => ({ id, controller: '', ...(body && { body }) })) }
  }
  function notify(message) { window.postMessage({ ...message, channel }, location.origin) }
  function publish(replace = false, interim = false) {
    const validating = action === 'validate'
    notify({ type: 'state', plan: plan ?? null, fileName, dirty, trusted: true,
      revision, replace, interim, error: error || transportError || run.error || run.replay_error, notice, mode, docker, ...assets,
      progress: { state: validating ? 'validating' : run.state, seats: run.robots ?? [] },
      runActive: active.has(run.state), watchAvailable: Boolean(watchUrl(run.url)), hasReplay: Boolean(run.replay),
      hasOutput: !!run.hasOutput, endpoints: run.endpoints, externalReady: run.externalReady, gcTargets: run.gc_targets })
  }
  async function api(action, body, result = 'json') {
    if (!validToken) throw Error('请通过 Arena 桌面入口重新打开启动器。')
    const response = await fetch(`/api/launcher/${action}`, {
      cache: 'no-store', mode: 'same-origin', signal: AbortSignal.timeout(60000),
      headers: { 'X-Arena-Launcher': token, ...(body && { 'Content-Type': 'application/json' }) },
      ...(body && { method: 'POST', body: JSON.stringify(body) }),
    })
    if (!response.ok) {
      const payload = await response.json().catch(() => null)
      throw Error(payload?.error || `Arena 请求失败（${response.status}）`)
    }
    return response[result]()
  }
  function watchUrl(raw) {
    if (!raw) return null
    try {
      const url = new URL(raw)
      if (url.protocol === 'http:' && url.hostname === '127.0.0.1' && url.port &&
          !url.username && !url.password && url.pathname !== '/') return url.href
    } catch { /* Ignore invalid local spectator URLs. */ }
    return null
  }
  function adoptRun(data, own = false) {
    run = data
    const launch = data.launch
    if (launch && active.has(data.state) && knownRun !== launch.id) {
      knownRun = launch.id
      if (!own) {
        plan = launch.plan
        mode = launch.mode
        fileName = undefined
        dirty = true
        persist()
        return true
      }
    }
    return false
  }
  async function poll() {
    clearTimeout(timer)
    const generation = requestGeneration
    try {
      if (action) return
      const data = await api('state')
      if (action || generation !== requestGeneration) return
      const replaced = adoptRun(data)
      transportError = undefined
      publish(replaced)
    } catch (cause) {
      if (!action && generation === requestGeneration) {
        transportError = validToken ? '无法读取比赛状态，正在重连启动器。' : cause.message
        publish()
      }
    } finally {
      if (validToken) timer = setTimeout(poll, active.has(run.state) ? 500 : 1600)
    }
  }
  async function loadAssets() {
    assets = await api('assets')
  }
  async function checkDocker(refreshAssets = true) {
    docker = { state: 'checking' }
    publish(false, true)
    try { docker = await api('docker') }
    catch { docker = { state: 'error' } }
    // A recheck after setup also reloads installed Workshop assets.
    if (refreshAssets) {
      try { await loadAssets() }
      catch (cause) { error = cause.message }
    }
  }
  function download(name, blob) {
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = name
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 3000)
  }
  function filename(extension) {
    return `${plan.name.trim().replace(/[<>:"/\\|?*\u0000-\u001f]/g, '-').slice(0, 120) || 'match'}.${extension}`
  }
  async function perform(type, fn) {
    if (action) return
    requestGeneration++
    action = type
    error = notice = undefined
    let replace = false
    try { replace = !!await fn() }
    catch (cause) { error = cause.message }
    finally { action = undefined; publish(replace) }
  }
  async function onImport(file) {
    if (!file) return publish()
    await perform('import', async () => {
      if (file.size > 65536) throw Error('比赛文件不能超过 64 KiB。')
      const imported = await api('import', { text: await file.text(), filename: file.name })
      ;({ plan, mode, notice } = imported)
      fileName = file.name
      dirty = false
      persist()
      return true
    })
  }
  input.addEventListener('change', () => {
    const [file] = input.files
    input.value = ''
    void onImport(file)
  })
  input.addEventListener('cancel', () => publish())

  async function onInspect({ requestId, robotId }) {
    if (!robotId) return
    let hardware, error
    try { hardware = await api('inspect', { plan, seat: robotId }) }
    catch (cause) { error = cause.message }
    notify({ type: 'device', requestId, robotId, hardware, error })
  }
  async function showOutput() {
    const tab = window.open('about:blank', '_blank')
    if (!tab) { error = '浏览器拦截了输出窗口，请允许此页面打开新标签。'; publish(); return }
    tab.opener = null
    tab.document.title = 'Arena · 比赛输出'
    const output = tab.document.createElement('pre')
    output.textContent = '正在读取比赛输出…'
    tab.document.body.replaceChildren(output)
    try { output.textContent = await api('output', undefined, 'text') }
    catch (cause) { output.textContent = cause.message }
  }
  async function dispatch(message) {
    if (message.type === 'ready') {
      if (!validToken) { error = '请通过 Arena 桌面入口重新打开启动器。'; publish(); return }
      restore()
      const [inventory, state] = await Promise.allSettled([loadAssets(), api('state')])
      if (inventory.status === 'rejected') error = inventory.reason.message
      plan ??= newPlan()
      if (state.status === 'fulfilled') adoptRun(state.value)
      publish(true)
      // Docker can be slow to respond while its daemon starts; the draft stays editable.
      void checkDocker(false).finally(() => publish(false, true))
      void poll()
      return
    }
    if (message.type === 'inspect') return onInspect(message)
    if (message.type === 'showOutput') return showOutput()
    if (message.type === 'update') {
      revision = message.revision
      plan = message.plan
      dirty = true
      error = notice = undefined
      persist()
      publish()
      return
    }
    if (!plan) return
    if (message.type === 'watch') {
      const url = watchUrl(run.url)
      if (url) window.open(url, '_blank', 'noopener,noreferrer')
      return publish()
    }
    if (message.type === 'replay') {
      if (/^\/replay\/[A-Za-z0-9_-]{32}$/.test(run.replay ?? '')) window.open(run.replay, '_blank', 'noopener,noreferrer')
      return publish()
    }
    if (message.type === 'open') { input.click(); return }
    if (action) return publish()
    return perform(message.type, async () => {
      switch (message.type) {
        case 'new':
          plan = newPlan()
          revision = 0
          dirty = false
          fileName = undefined
          persist()
          return true
        case 'mode':
          mode = message.value === 'external' ? 'external' : 'docker'
          persist()
          return
        case 'checkDocker': return checkDocker()
        case 'refreshAssets': return loadAssets()
        case 'exportYaml': {
          const { text } = await api('yaml', { plan })
          download(filename('yaml'), new Blob([text], { type: 'application/yaml;charset=utf-8' }))
          notice = '已导出 Arena 主机配置。'
          return
        }
        case 'save': {
          const { text } = await api('file', { plan })
          fileName = filename('efcmatch')
          download(fileName, new Blob([text], { type: 'application/json;charset=utf-8' }))
          dirty = false
          notice = '已导出比赛编排。'
          persist()
          return
        }
        case 'validate': {
          ;({ notice } = await api('validate', { plan, mode }))
          return
        }
        case 'run':
          adoptRun(await api('start', { plan, mode }), true)
          return
        case 'stop':
          adoptRun(await api('stop', {}), true)
          return
        case 'credentials': {
          const bundle = await api('credentials', { seat: message.robotId }, 'blob')
          download(`${message.robotId}-identity.zip`, bundle)
          notice = `已下载 ${message.robotId} 的本场凭据。`
          return
        }
      }
    })
  }

  initComposer({ channel, defaultBodyName: 'Booster T2（历史）', arena: true,
    postMessage: message => void dispatch(message).catch(cause => { error = cause.message; publish() }) })
})()
