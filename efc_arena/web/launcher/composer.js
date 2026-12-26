function initComposer({ channel, defaultBody, defaultBodyName, postMessage, arena = false }) {
  const $ = id => document.getElementById(id)
  const node = (tag, className, text) => {
    const element = document.createElement(tag)
    if (className) element.className = className
    if (text !== undefined) element.textContent = text
    return element
  }
  const option = (value, text) => {
    const element = node('option', '', text)
    element.value = value
    return element
  }
  const send = (type, rest = {}) => postMessage({ channel, type, ...rest })
  const teams = ['blue', 'red']
  const teamName = { blue: '蓝队', red: '红队' }
  const ruleFields = { 'opening-team': ['opening_team', 'blue'], halves: ['halves', 1], perception: ['perception', 'geometric'] }
  const typeName = { project: 'Studio 项目', image: '容器镜像', endpoint: 'League 端点', reference: '旧版控制器' }
  const phaseInfo = {
    idle: ['尚未启动', '配置完成后，可以校验或直接开始比赛。'],
    validating: ['正在校验', '检查比赛配置、Arena 环境、机体和控制程序声明。'],
    starting: ['正在启动', '正在准备 Arena 和席位控制器。'],
    waiting: ['等待就绪', '所有席位通过 TCP 认证并就绪后将自动开球。'],
    connecting: ['等待就绪', '所有席位通过 TCP 认证并就绪后将自动开球。'],
    running: ['比赛进行中', '打开 Arena 观战，跟随比赛进程。'],
    stopping: ['正在停止', '等待 Arena 和控制器退出。'],
    finished: ['比赛结束', '如已生成回放，可打开回看。'],
    completed: ['比赛结束', '如已生成回放，可打开回看。'],
    stopped: ['已停止', '可调整配置并重新开始。'],
    cancelled: ['已取消', '可调整配置并重新开始。'],
    failed: ['执行失败', '查看详细输出，修正后可重试。'],
    error: ['执行失败', '查看详细输出，修正后可重试。'],
  }
  const leagueHelp = { idle: '可校验比赛配置并预览机器人机体。', validating: '检查比赛配置和控制器绑定。' }
  const fieldNames = { beijing2026: '北京 2026', stadium: '标准球场' }
  const controlFor = robot => Object.hasOwn(plan.controllers, robot.controller) ? plan.controllers[robot.controller] : undefined
  const external = () => arena && snapshot?.mode === 'external'
  const assigned = robot => external() || (arena ? controlFor(robot)?.type === 'image'
    : !!controlFor(robot) && controlFor(robot).type !== 'reference')
  const record = (robot, connected) => seatActivity.get(robot.id)?.[connected] === true
  const roster = side => plan.robots.filter(robot => robot.id.startsWith(side + '_')).sort((a, b) => a.id.localeCompare(b.id))
  const availableBodies = () => snapshot?.bodies ?? []
  const availableAnalysisAssets = () => snapshot?.analysisAssets ?? []
  const fallbackBody = () => snapshot?.defaultBody ?? defaultBody
  const bodyName = key => availableBodies().find(body => body.key === key)?.name ??
    (key === fallbackBody() ? defaultBodyName : key)
  const leaf = path => String(path ?? '').split(/[\\/]/).filter(Boolean).at(-1) ?? ''
  const label = (id, control) => control.label || (control.type === 'project' ? (leaf(control.path) || id) : control.image ?? control.endpoint ?? id)
  const controlDetail = control => arena && control.type === 'project' ? `由 Studio 运行 · ${control.path}`
    : control.type === 'reference' ? '已移除的内置控制器。请选择项目或镜像重新绑定。'
    : control.type === 'endpoint' ? `由 League 运行 · ${control.endpoint}`
    : control.type === 'project' ? control.path : control.image
  const isLocalControl = control => (!arena && control?.type === 'project') || control?.type === 'image'
  const selectableControls = () => Object.entries(plan.controllers).filter(([, control]) => isLocalControl(control))
  const bySeat = new Map()
  let plan, snapshot, revision = 0, renderKey = '', seatActivity = new Map(), pending = '', imageSeat
  let pendingRevision, imageRevision
  let lastError = '', lastNotice = ''
  let inspection, deviceRequest = 0
  const sensorInputs = ['state_hz', 'observation_hz', 'rgbd_hz'].map(key => [key, $('sensor-' + key)])
  const parameterForm = $('analysis-parameter-form')
  const parameterName = $('analysis-parameter-name')
  const parameterChoice = $('analysis-parameter-choice')
  const parameterValue = $('analysis-parameter-value')
  let sensorPlan, analysisShape, parameterFormShape
  if (arena) {
    for (const id of ['save-as', 'advanced', 'add-project', 'open-source']) $(id).hidden = true
    $('local-image-note').hidden = false
  }

  for (const [key, input] of sensorInputs) {
    const validate = () => {
      const hz = input.valueAsNumber
      const valid = !input.validity.badInput && (!input.value ||
        (Number.isFinite(hz) && (key === 'rgbd_hz' ? hz >= 0.25 : hz > 0)))
      input.setCustomValidity(valid ? '' : key === 'rgbd_hz' ? 'RGB-D 频率应至少为 0.25 Hz。' : '频率应大于 0 Hz。')
      return valid
    }
    input.addEventListener('input', () => { validate(); render() })
    input.addEventListener('change', () => {
      if (!validate()) return input.reportValidity()
      update(() => {
        const sensors = { ...plan.sensors }
        if (input.value) sensors[key] = input.valueAsNumber
        else delete sensors[key]
        if (Object.keys(sensors).length) plan.sensors = sensors
        else delete plan.sensors
      })
    })
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter') { event.preventDefault(); input.blur() }
    })
  }

  function analysisOptions(select, kind, selected, empty) {
    const available = availableAnalysisAssets().filter(asset => asset.kind === kind)
    select.replaceChildren(option('', empty))
    for (const { id, name } of available) select.append(option(id, name))
    if (selected && !available.some(({ id }) => id === selected))
      select.append(option(selected, `未列出 · ${selected}`))
    select.value = selected
  }

  function updateAnalysisField(field, key, value) {
    update(() => {
      const values = { ...plan.analysis[field] }
      if (value === undefined) delete values[key]
      else values[key] = value
      if (Object.keys(values).length) plan.analysis[field] = values
      else delete plan.analysis[field]
    })
  }

  const analysisParameters = () => availableAnalysisAssets().find(asset =>
    asset.kind === 'analysis' && asset.id === plan?.analysis?.asset)?.parameters
  const parameterRange = definition => `范围 ${definition.min} 至 ${definition.max} · 默认 ${definition.default}`

  function setParameterBounds(input, definition) {
    input.min = definition?.min ?? ''
    input.max = definition?.max ?? ''
  }

  function selectParameter() {
    const definition = analysisParameters()?.find(({ name }) => name === parameterChoice.value)
    setParameterBounds(parameterValue, definition)
    parameterValue.value = definition?.default ?? ''
    text('analysis-parameter-hint', definition ? parameterRange(definition) : '选择需要覆盖的参数。')
  }

  function renderParameterForm(analysis, definitions) {
    const choices = definitions?.filter(({ name }) => !Object.hasOwn(analysis?.parameters ?? {}, name))
    const shape = JSON.stringify([analysis?.asset, choices])
    if (shape === parameterFormShape) return
    parameterFormShape = shape
    parameterName.setCustomValidity('')
    parameterForm.reset()
    parameterName.hidden = !!choices
    parameterName.required = !choices
    parameterChoice.hidden = !choices
    parameterChoice.required = !!choices
    parameterForm.hidden = choices?.length === 0
    parameterChoice.replaceChildren(option('', '选择参数'))
    for (const { name, label } of choices ?? []) parameterChoice.append(option(name, `${label} · ${name}`))
    selectParameter()
    if (!choices) text('analysis-parameter-hint', '参数名见分析项目说明；只填写需要覆盖的参数。')
    else if (!choices.length) text('analysis-parameter-hint',
      definitions.length ? '已添加所有可用的参数覆盖。' : '此分析项目没有可覆盖的参数。')
  }

  function renderAnalysis() {
    const { analysis } = plan
    const shape = JSON.stringify([analysis, availableAnalysisAssets(), plan.robots.map(robot => robot.id)])
    if (shape === analysisShape) return
    analysisShape = shape
    analysisOptions($('analysis-asset'), 'analysis', analysis?.asset ?? '', '不挂载')
    $('analysis-config').hidden = !analysis
    const definitions = analysisParameters()
    renderParameterForm(analysis, definitions)
    const parameters = $('analysis-parameters')
    parameters.replaceChildren()
    for (const [key, value] of Object.entries(analysis?.parameters ?? {})) {
      const definition = definitions?.find(({ name }) => name === key)
      const row = node('div', 'analysis-parameter-row')
      const label = node('label', 'mono', definition?.label ?? key)
      const input = node('input')
      input.id = `analysis-parameter-${key}-input`
      label.htmlFor = input.id
      input.type = 'number'
      input.step = 'any'
      input.required = true
      input.value = value
      setParameterBounds(input, definition)
      const hint = definition ? parameterRange(definition) : definitions ? '当前项目未声明此参数。可移除这项覆盖。' : ''
      if (definitions && !definition) input.setCustomValidity(hint)
      input.addEventListener('input', render)
      input.addEventListener('change', () => {
        if (input.validity.valid && Number.isFinite(input.valueAsNumber))
          updateAnalysisField('parameters', key, input.valueAsNumber)
        else input.reportValidity()
      })
      input.addEventListener('keydown', event => {
        if (event.key === 'Enter') { event.preventDefault(); input.blur() }
      })
      const remove = node('button', 'button quiet', '移除')
      remove.type = 'button'
      remove.setAttribute('aria-label', `移除参数 ${key}`)
      remove.addEventListener('click', () => updateAnalysisField('parameters', key, undefined))
      row.append(label, input, remove)
      if (hint) {
        const help = node('p', 'analysis-parameter-hint', hint)
        help.id = `analysis-parameter-${key}-hint`
        input.setAttribute('aria-describedby', help.id)
        row.append(help)
      }
      parameters.append(row)
    }
    const profiles = $('analysis-profiles')
    profiles.replaceChildren()
    if (analysis) for (const { id } of plan.robots) {
      const select = node('select', 'select')
      select.id = `analysis-profile-${id}`
      analysisOptions(select, 'profile', analysis.profiles?.[id] ?? '', '使用默认配置')
      select.addEventListener('change', () => updateAnalysisField('profiles', id, select.value || undefined))
      const [side, number] = id.split('_')
      profiles.append(seatField(`${teamName[side]} ${number} 号`, select))
    }
  }

  function inspect(robotId, scroll = false) {
    const robot = plan?.robots.find(seat => seat.id === robotId)
    const requestId = ++deviceRequest
    inspection = robot ? { robotId, requestId, shape: deviceShape() } : undefined
    $('device-panel').hidden = !inspection
    for (const [id, item] of bySeat)
      item.inspect.setAttribute('aria-expanded', String(id === robot?.id))
    if (!robot) return send('inspect', { requestId })
    text('device-title', `${robot.id} · ${bodyName(robot.body ?? fallbackBody())}`)
    $('reload-device').disabled = true
    renderDevice($('device-body'))
    send('inspect', { requestId, robotId })
    if (scroll) $('device-panel').scrollIntoView({ block: 'nearest' })
  }
  const deviceShape = () => JSON.stringify([plan.field, plan.referee_balance, plan.sensors,
    plan.perception, plan.robots.map(({ id, body }) => [id, body])])

  function update(change) {
    if (!plan || locked()) return
    change()
    revision++
    send('update', { plan, revision })
    render()
  }
  function locked() {
    return snapshot?.runActive || snapshot?.progress?.state === 'validating' || ['run', 'validate', 'stop'].includes(pending)
  }
  function request(type, rest = {}) {
    if (pending) return
    pending = type
    pendingRevision = revision
    render()
    send(type, rest)
  }
  const trusted = () => snapshot?.trusted !== false

  function count(side, delta) {
    const current = roster(side)
    if (delta > 0 && current.length < 5) {
      const id = side + '_' + (current.length + 1)
      const previous = current.at(-1)
      update(() => plan.robots.push({ id, controller: previous && isLocalControl(controlFor(previous)) ? previous.controller : '',
        ...(previous?.body && { body: previous.body }) }))
      bySeat.get(id)?.select.focus()
    } else if (delta < 0 && current.length) {
      update(() => {
        const { id } = current.at(-1)
        plan.robots = plan.robots.filter(robot => robot.id !== id)
        const profiles = plan.analysis?.profiles
        if (profiles && Object.hasOwn(profiles, id)) {
          delete profiles[id]
          if (!Object.keys(profiles).length) delete plan.analysis.profiles
        }
      })
    }
  }

  function bodyOptions(robot, select) {
    const available = availableBodies()
    const selected = robot.body ?? ''
    select.append(option('', `默认 · ${bodyName(fallbackBody())}`))
    for (const { key, name } of available) select.append(option(key, arena ? `${name} · ${key}` : name))
    if (selected && !available.some(({ key }) => key === selected))
      select.append(option(selected, `未列出 · ${bodyName(selected)}`))
    if (snapshot?.canInstallAssets) select.append(option('+workshop', '去 Workshop 安装机体…'))
    select.value = selected
    select.title = robot.body ? `${bodyName(robot.body)} · ${robot.body}` : `默认 · ${bodyName(fallbackBody())}`
    select.addEventListener('change', () => {
      const current = plan.robots.find(seat => seat.id === robot.id)
      if (!current) return
      const value = select.value
      if (value === '+workshop') {
        select.value = selected
        request('browseBodies')
      } else update(() => {
        if (value) current.body = value
        else delete current.body
      })
    })
  }

  function controlOptions({ batch = false, side, robot, select }) {
    select.append(option('', batch ? '整队应用…' : '选择控制器…'))
    const choices = selectableControls()
    if (batch) {
      const empty = option('+clear', '清除本队绑定')
      const group = node('optgroup')
      group.label = '控制器'
      for (const [id, control] of choices) group.append(option(id, label(id, control)))
      select.append(group, empty)
      select.addEventListener('change', () => {
        const value = select.value
        if (!value) return
        select.value = ''
        update(() => {
          const controller = value === '+clear' ? '' : value
          for (const seat of roster(side)) seat.controller = controller
        })
      })
    } else {
      const control = controlFor(robot)
      if (control && !isLocalControl(control)) {
        const previous = option(robot.controller, control.type === 'endpoint'
          ? `League 端点 · ${control.endpoint}` : control.type === 'project'
            ? `Studio 项目 · ${label(robot.controller, control)}` : `待改绑 · ${robot.controller}`)
        previous.disabled = true
        select.append(previous)
      }
      for (const [id, control] of choices) select.append(option(id, label(id, control)))
      const project = option('+project', '导入 Studio 项目…')
      const image = option('+image', '添加容器镜像…')
      if (!arena) select.append(project)
      select.append(image)
      project.disabled = !trusted()
      select.value = control ? robot.controller : ''
      select.title = control ? controlDetail(control) : '选择席位的控制器'
      select.addEventListener('change', () => {
        const current = plan.robots.find(seat => seat.id === robot.id)
        if (!current) return
        const value = select.value
        if (value === '+project' || value === '+image') {
          select.value = controlFor(current) ? current.controller : ''
          if (value === '+project') request('addProject', { robotId: robot.id })
          else openImage(robot.id)
        } else update(() => { current.controller = value })
      })
    }
  }

  const pitchPositions = [
    [[122, 90]],
    [[118, 56], [118, 124]],
    [[144, 90], [94, 49], [94, 131]],
    [[143, 54], [143, 126], [82, 54], [82, 126]],
    [[152, 90], [122, 40], [122, 140], [64, 62], [64, 118]],
  ]
  function pitch(player, side, position, number) {
    const svgNS = 'http://www.w3.org/2000/svg'
    const element = (tag, attributes, text) => {
      const result = document.createElementNS(svgNS, tag)
      for (const [key, value] of Object.entries(attributes)) result.setAttribute(key, value)
      if (text) result.textContent = text
      return result
    }
    const [x, y] = position
    const group = element('g', { class: 'pitch-seat ' + side,
      transform: `translate(${side === 'blue' ? x : 480 - x}, ${y})` })
    group.append(element('title', {}, `${teamName[side]} ${number} 号 · ${bodyName(player.body ?? fallbackBody())}`),
      element('circle', { r: '13' }), element('text', { 'text-anchor': 'middle', dy: '.34em' }, number))
    group.addEventListener('click', () => bySeat.get(player.id)?.select.focus())
    $('pitch-players').append(group)
    return group
  }

  function seatField(label, select) {
    const field = node('label', 'seat-field')
    field.append(node('span', '', label), select)
    return field
  }

  function renderRoster() {
    const focus = document.activeElement?.id
    bySeat.clear()
    $('pitch-players').replaceChildren()
    for (const side of teams) {
      const players = roster(side)
      const list = $(side + '-seats')
      list.replaceChildren()
      $(side + '-count').textContent = String(players.length)
      $(side + '-pitch-count').textContent = String(players.length)
      const batch = $(side + '-batch')
      const selectAll = node('select', 'select')
      selectAll.id = side + '-apply'
      selectAll.setAttribute('aria-label', teamName[side] + '整队应用控制器')
      controlOptions({ batch: true, side, select: selectAll })
      batch.replaceChildren(selectAll)
      for (const [index, robot] of players.entries()) {
        const row = node('li', 'seat')
        const identity = node('div', 'seat-identity')
        const number = node('span', 'jersey ' + side, String(index + 1).padStart(2, '0'))
        const id = node('span', 'robot-id', robot.id)
        identity.append(number, id)
        const body = node('select', 'select seat-select')
        body.id = 'body-' + robot.id
        body.setAttribute('aria-label', robot.id + ' 机体')
        bodyOptions(robot, body)
        const select = node('select', 'select seat-select')
        select.id = 'control-' + robot.id
        select.setAttribute('aria-label', robot.id + ' 控制器')
        controlOptions({ robot, select })
        const status = node('span', 'seat-status')
        status.id = 'status-' + robot.id
        select.setAttribute('aria-describedby', status.id)
        const details = node('button', 'button quiet inspect-seat', '设备')
        details.type = 'button'
        details.id = 'inspect-' + robot.id
        details.title = '查看 Arena 为此席位编译的虚拟硬件'
        details.setAttribute('aria-label', '检查 ' + robot.id + ' 的设备')
        details.setAttribute('aria-controls', 'device-panel')
        details.setAttribute('aria-expanded', String(inspection?.robotId === robot.id))
        details.addEventListener('click', () => inspect(inspection?.robotId === robot.id ? undefined : robot.id, true))
        const tools = node('div', 'seat-tools')
        tools.append(status, details)
        const controllerField = seatField('控制器', select)
        const connection = node('div', 'external-seat')
        const address = node('code')
        const credentials = node('button', 'button quiet', '下载凭据')
        credentials.type = 'button'
        credentials.id = 'credentials-' + robot.id
        credentials.setAttribute('aria-label', `下载 ${robot.id} 凭据`)
        credentials.addEventListener('click', () => request('credentials', { robotId: robot.id }))
        connection.append(address, credentials)
        connection.hidden = true
        row.append(identity, tools, seatField('机体', body), controllerField, connection)
        list.append(row)
        bySeat.set(robot.id, { body, select, status, inspect: details, controllerField, connection, address, credentials,
          marker: pitch(robot, side, pitchPositions[players.length - 1][index], String(index + 1)) })
      }
      if (!players.length) list.append(node('li', 'empty-roster', `暂无${teamName[side]}席位。点击 + 添加机器人。`))
    }
    if (focus) $(focus)?.focus()
  }

  function renderControllers() {
    const library = $('controller-list')
    library.replaceChildren()
    for (const [id, control] of Object.entries(plan.controllers)) {
      const row = node('li', 'controller')
      const badge = node('span', 'type-badge', typeName[control.type] ?? '控制器')
      const info = node('span', 'controller-info')
      const name = node('strong', '', label(id, control))
      name.title = controlDetail(control)
      info.append(name, node('span', 'muted controller-detail', controlDetail(control)))
      const usage = node('span', 'usage', plan.robots.filter(robot => robot.controller === id).length + ' 席使用')
      const remove = node('button', 'button quiet remove-control', '移除')
      remove.type = 'button'
      remove.id = 'remove-' + id
      remove.setAttribute('aria-label', '移除 ' + label(id, control))
      remove.title = '移除此控制器将清空它所绑定的席位'
      remove.addEventListener('click', () => {
        update(() => {
          delete plan.controllers[id]
          for (const robot of plan.robots) if (robot.controller === id) robot.controller = ''
        })
        $(arena ? 'add-image' : 'add-project').focus()
      })
      row.append(badge, info, usage, remove)
      library.append(row)
    }
    if (!library.children.length) library.append(node('li', 'empty-roster', arena
      ? '添加本机 Docker 镜像，为参赛席位分配控制器。' : '添加 Studio 项目或容器镜像，为参赛席位分配控制器。'))
  }

  function endpointAddress(host, port) {
    if (typeof host !== 'string' || !host || !Number.isInteger(port) || port < 1 || port > 65535) return ''
    return `${host.includes(':') ? `[${host}]` : host}:${port}`
  }

  function renderHost(busy) {
    if (!arena) return
    $('host-settings').hidden = false
    $('asset-help').hidden = availableBodies().length > 0
    $('refresh-assets').disabled = busy || !!pending
    $('launch-mode').disabled = busy || !!pending
    value('launch-mode', external() ? 'external' : 'docker')
    const docker = snapshot?.docker?.state ?? 'checking'
    const platform = snapshot?.platform
    const linux = platform === 'linux'
    const install = {
      darwin: 'https://docs.docker.com/desktop/setup/install/mac-install/',
      win32: 'https://docs.docker.com/desktop/setup/install/windows-install/',
      linux: 'https://docs.docker.com/engine/install/',
    }[platform] ?? 'https://docs.docker.com/get-docker/desktop/'
    $('docker-guide').href = install
    $('docker-guide').hidden = external() || docker !== 'missing'
    $('check-docker').hidden = external()
    $('check-docker').disabled = busy || !!pending || docker === 'checking'
    const dockerHelp = {
      checking: '正在检测本机 Docker…',
      ready: 'Docker 已就绪。选择已在本机导入或构建的席位镜像。',
      offline: linux ? 'Docker 无法连接。启动 Docker 服务并确认当前用户有访问权限，然后重新检测。'
        : 'Docker 无法连接。请打开 Docker Desktop，等待引擎启动后重新检测。',
      missing: '未找到 Docker。安装并启动 Docker 后，点击重新检测。',
      unsupported: '请将 Docker Desktop 切换到 Linux 容器模式，然后重新检测。',
      remote: '当前 Docker 连接不是本机引擎。请在终端切换到本机 Docker 后重新检测。',
      error: '无法检测 Docker。请重试。',
    }
    text('host-help', external() ? 'Arena 启动比赛主机，控制程序通过逐席 TCP 和官方裁判 UDP 接入。' : dockerHelp[docker] ?? dockerHelp.error)
    $('host-help').classList.toggle('warning', !external() && !['ready', 'checking'].includes(docker))
    $('controller-library').hidden = external()
    $('external-tools').hidden = !external()
    $('external-export').disabled = busy || !!pending || !plan.robots.length || !Number.isInteger(plan.duration_s)
    const gcPort = Object.values(snapshot?.endpoints ?? {})[0]?.gc_port
    const targets = (snapshot?.gcTargets ?? []).map(host => endpointAddress(host, gcPort)).filter(Boolean)
    text('external-gc', targets.length ? `裁判 UDP 单播目标：${targets.join('、')}。` : '')
    $('external-gc').hidden = !targets.length
    $('show-output').disabled = !snapshot?.hasOutput
    $('recovery-output').disabled = !snapshot?.hasOutput
  }

  function text(id, value) {
    if ($(id).textContent !== value) $(id).textContent = value
  }
  function value(id, next) {
    if ($(id).value !== String(next)) $(id).value = next
  }
  function render() {
    $('workspace').hidden = !plan
    $('recovery').hidden = !!plan
    const phase = pending === 'run' ? 'starting' : pending === 'validate' ? 'validating' : snapshot?.progress?.state || 'idle'
    const activePhase = pending === 'stop' && snapshot?.runActive ? 'stopping' : phase
    const [phaseTitle, phaseHelp] = phaseInfo[activePhase] ?? ['正在处理', '可查看详细输出。']
    const active = !!snapshot?.runActive || ['run', 'stop'].includes(pending)
    const rail = $('monitor-title').closest('.rail')
    const monitor = $('monitor-title').closest('section')
    if (active || ['finished', 'failed', 'error'].includes(activePhase)) {
      if (rail.firstElementChild !== monitor) rail.prepend(monitor)
    } else if (rail.lastElementChild !== monitor) rail.append(monitor)
    const stopDisabled = pending === 'stop' || activePhase === 'stopping' || !snapshot?.runActive
    const stopLabel = activePhase === 'stopping' ? '正在停止' : activePhase === 'running' ? '停止比赛' : '取消启动'
    if (!plan) {
      text('recovery-error', snapshot?.error || '请选择有效的 .efcmatch 文件。')
      for (const id of ['new', 'open', 'advanced', 'open-source']) $(id).disabled = !!pending
      for (const id of ['save', 'save-as']) $(id).disabled = true
      $('open-source').hidden = arena || !snapshot?.fileName
      $('recovery-run-phase').hidden = !snapshot?.progress
      text('recovery-run-phase', `Arena：${phaseTitle}`)
      $('recovery-stop').hidden = !active
      $('recovery-stop').disabled = stopDisabled
      text('recovery-stop-label', stopLabel)
      if ($('image-dialog').open) $('image-dialog').close()
      if (inspection) inspect()
      return
    }
    const busy = locked()
    const isTrusted = trusted()
    renderHost(busy)
    const currentSensorPlan = plan.sensors ?? {}
    for (const [key, input] of sensorInputs) {
      if (sensorPlan && sensorPlan[key] === currentSensorPlan[key]) continue
      value(input.id, currentSensorPlan[key] ?? '')
      input.setCustomValidity('')
    }
    sensorPlan = currentSensorPlan
    renderAnalysis()
    const invalidSensor = sensorInputs.some(([, input]) => !input.validity.valid)
    const invalidAnalysis = [...$('analysis-parameters').querySelectorAll('input')].some(input => !input.validity.valid)
    seatActivity = new Map((snapshot?.progress?.seats ?? []).map(seat => [seat.robot_id, seat]))
    const players = plan.robots.length
    const bound = plan.robots.filter(assigned).length
    const leagueMatch = plan.robots.some(robot => controlFor(robot)?.type === 'endpoint')
    const studioProject = plan.robots.some(robot => controlFor(robot)?.type === 'project')
    const authenticated = active ? plan.robots.filter(robot => record(robot, 'connected')) : []
    const ready = authenticated.filter(robot => record(robot, 'ready')).length
    const trimmed = plan.name.trim()
    const seconds = Number(plan.duration_s)
    const validDuration = plan.duration_s !== '' && Number.isInteger(seconds) && seconds >= Number($('duration').min) && seconds <= Number($('duration').max)
    const sides = teams.filter(side => roster(side).length)
    const legacySeats = plan.robots.filter(robot => controlFor(robot)?.type === 'reference').length
    const legacy = Object.values(plan.controllers).some(control => control.type === 'reference')
    const missingBody = arena && plan.robots.find(robot => !availableBodies().some(({ key }) => key === (robot.body ?? fallbackBody())))
    const migration = legacySeats ? `旧版内置控制器已移除。请为 ${legacySeats} 个待改绑席位选择${arena ? '' : '项目或'}镜像。`
      : legacy ? '请在控制器列表移除旧版控制器。' : ''
    const visionNeedsRate = plan.perception === 'vision' && !plan.sensors?.rgbd_hz
    const visionHasGeometry = plan.perception === 'vision' && plan.sensors?.observation_hz !== undefined
    const controllerProblem = external() ? '' : arena && studioProject ? '编排引用 Studio 源码项目。请在 Studio 运行，或改绑本机镜像。'
      : arena && leagueMatch ? '编排引用 League 端点。请在 League 运行，或改绑本机镜像。'
        : migration || (bound < players ? `还需为 ${players - bound} 个席位选择${arena ? '本机镜像' : '控制器'}。` : '')
    const localProblem = !isTrusted ? '信任当前工作区后即可校验和启动。' : invalidSensor ? '请修正传感器频率。'
      : visionNeedsRate ? '视觉感知需要填写 RGB-D 频率。'
      : visionHasGeometry ? '请移除几何观测频率后使用视觉感知。'
      : invalidAnalysis ? '请填写有效的分析参数值。' : !trimmed ? '请填写比赛名称。'
      : !validDuration ? `比赛时长应为 ${$('duration').min}–${$('duration').max} 秒的整数。`
        : !players ? '至少添加一个机器人席位。'
          : missingBody ? `${missingBody.id}：请选择已安装的机体。`
          : plan.opening_team && !sides.includes(plan.opening_team) ? '首开球方至少需要一个席位。'
          : plan.halves === 2 && sides.length !== 2 ? '双半场需要双方均有参赛席位。'
          : controllerProblem
    value('match-name', plan.name)
    value('duration', plan.duration_s)
    value('field', plan.field)
    for (const [id, [key, fallback]] of Object.entries(ruleFields)) value(id, plan[key] ?? (key === 'opening_team' ? sides[0] ?? fallback : fallback))
    $('sensor-observation_hz').closest('label').hidden = plan.perception === 'vision' && !visionHasGeometry
    $('balance').checked = plan.referee_balance
    text('stadium-caption', `${fieldNames[plan.field] ?? plan.field} · 席位示意`)
    text('file-name', snapshot?.fileName || '未保存的比赛')
    const dirty = snapshot?.dirty || revision > (snapshot?.revision ?? 0)
    $('file-dirty').hidden = !dirty
    text('file-state', dirty ? '未保存修改' : snapshot?.fileName ? '已保存' : '新比赛')
    text('phase-label', phaseTitle)
    $('phase-pill').dataset.phase = activePhase
    text('phase-help', (!arena && leagueMatch && leagueHelp[activePhase]) || phaseHelp)
    text('assigned-count', `${bound} / ${players}`)
    text('assigned-label', external() ? '外接席位' : '席位已分配')
    text('connected-count', `${authenticated.length} / ${players}`)
    text('ready-count', `${ready} / ${players}`)
    text('roster-count', `${players} 台机器人`)
    text('bound-count', external() ? `${ready} / ${players} 外接席位就绪` : `${bound} / ${players} 席已分配`)
    const dockerBlocked = arena && !external() && snapshot?.docker?.state !== 'ready' ? '检测到本机 Docker 后即可启动。' : ''
    const blocked = localProblem || dockerBlocked || (snapshot?.runBusy && !active ? '另一个比赛正在运行。' : '')
    const runBlocked = blocked || (!arena && leagueMatch ? '请在 League 运行，或改绑项目或镜像后在本地试跑。' : '')
    text('launch-hint', busy ? phaseTitle : (runBlocked || (pending ? '等待操作完成…' : '配置完成，随时可以开球。')))
    $('launch-hint').classList.toggle('warning', !!runBlocked && !busy)
    const error = snapshot?.error || snapshot?.progress?.error || ''
    const notice = snapshot?.notice || ''
    if (error !== lastError) { text('error', error); lastError = error }
    if (notice !== lastNotice) { text('notice', notice); lastNotice = notice }
    $('error').hidden = !error
    $('notice').hidden = !notice || !!error
    const shape = JSON.stringify([plan.controllers, plan.robots, availableBodies(), fallbackBody(), snapshot?.canInstallAssets, isTrusted])
    if (shape !== renderKey) {
      renderKey = shape
      renderRoster()
      renderControllers()
    }
    if (inspection) {
      if (!isTrusted || !bySeat.has(inspection.robotId)) inspect()
      else if (inspection.shape !== deviceShape()) inspect(inspection.robotId)
      else {
        const robot = plan.robots.find(seat => seat.id === inspection.robotId)
        text('device-title', `${robot.id} · ${bodyName(robot.body ?? fallbackBody())}`)
      }
    }
    for (const side of teams) {
      const n = roster(side).length
      $(side + '-apply').disabled = busy || !!pending || n === 0
      $(side + '-inc').disabled = busy || !!pending || n >= 5
      $(side + '-dec').disabled = busy || !!pending || n === 0
    }
    for (const robot of plan.robots) {
      const item = bySeat.get(robot.id)
      const activity = seatActivity.get(robot.id)
      const isBound = assigned(robot)
      const statusName = { active: '执行中', connecting: '等待认证', hold: '已认证 · 等待有效指令', disconnected: '连接已断开',
        unbound: '未分配', ready: '已就绪', connected: 'TCP 已认证', waiting: '等待认证', bound: external() ? '外接' : '已分配' }
      const observedStatus = Object.hasOwn(statusName, activity?.status) ? activity.status : undefined
      const seatState = !isBound ? 'unbound' : active
        ? observedStatus ?? (activity?.connected ? (activity.ready ? 'ready' : 'connected') : 'waiting') : 'bound'
      const seatLabel = !external() && controlFor(robot)?.type === 'reference' ? '待改绑'
        : arena && !external() && controlFor(robot)?.type === 'project' ? '仅 Studio'
        : !external() && controlFor(robot)?.type === 'endpoint' ? 'League 端点'
        : statusName[seatState]
      item.controllerField.hidden = external()
      const endpoint = snapshot?.endpoints?.[robot.id]
      const address = endpointAddress(endpoint?.host, endpoint?.port)
      item.connection.hidden = !external() || !snapshot?.externalReady || !address
      item.address.textContent = address
      item.credentials.disabled = !!pending
      item.body.disabled = item.select.disabled = busy || !!pending
      item.inspect.disabled = !isTrusted
      item.status.dataset.state = seatState
      if (item.status.textContent !== seatLabel) item.status.textContent = seatLabel
      item.marker.dataset.state = seatState
    }
    for (const button of $('controller-list').querySelectorAll('button')) button.disabled = busy || !!pending
    for (const side of teams) $(side + '-batch').hidden = external()
    for (const id of ['match-name', 'duration', 'field', 'balance', ...Object.keys(ruleFields)]) $(id).disabled = busy || !!pending
    for (const id of ['new', 'open', 'save', 'save-as', 'advanced', 'add-image']) $(id).disabled = busy || !!pending
    for (const [, input] of sensorInputs) input.disabled = busy || !!pending
    for (const input of $('analysis-settings').querySelectorAll('input, select, button')) input.disabled = busy || !!pending
    $('browse-analysis').hidden = !snapshot?.canInstallAssets
    $('install-local-analysis').hidden = !snapshot?.canInstallAssets
    if (invalidSensor || invalidAnalysis) $('save').disabled = $('save-as').disabled = true
    $('add-project').disabled = busy || !!pending || !isTrusted
    $('validate').disabled = !!blocked || busy || !!pending
    $('run').disabled = !!runBlocked || busy || !!pending
    $('run').hidden = active
    $('stop').hidden = !active
    $('stop').disabled = stopDisabled
    text('stop-label', stopLabel)
    $('watch').disabled = !snapshot?.watchAvailable || !!pending
    $('replay').disabled = !snapshot?.hasReplay || !!pending
    if (busy && $('image-dialog').open) $('image-dialog').close()
  }

  function openImage(robotId) {
    if (!plan || locked()) return
    imageSeat = robotId
    $('image-name').value = ''
    $('image-name').setCustomValidity('')
    $('image-dialog').showModal()
    $('image-name').focus()
  }
  $('image-name').addEventListener('input', () => $('image-name').setCustomValidity(''))
  $('image-form').addEventListener('submit', event => {
    event.preventDefault()
    if (imageRevision !== undefined) return
    const entry = $('image-name')
    const image = entry.value.trim()
    if (!image || /\s/.test(image) || image.startsWith('-')) {
      entry.setCustomValidity('请输入一个完整的容器镜像名，镜像名不能含有空格。')
      entry.reportValidity()
      return
    }
    if (locked() || !plan) return
    const existing = Object.keys(plan.controllers).find(id => plan.controllers[id].type === 'image' && plan.controllers[id].image === image)
    let id = existing || 'image'
    for (let i = 2; !existing && Object.hasOwn(plan.controllers, id); i++) id = 'image_' + i
    imageRevision = revision + 1
    $('confirm-image').disabled = true
    update(() => {
      if (!existing) plan.controllers[id] = { type: 'image', image }
      const target = plan.robots.find(robot => robot.id === imageSeat)
      if (target) target.controller = id
    })
  })
  $('cancel-image').addEventListener('click', () => $('image-dialog').close())
  for (const side of teams) {
    $(side + '-inc').addEventListener('click', () => count(side, 1))
    $(side + '-dec').addEventListener('click', () => count(side, -1))
  }
  $('match-name').addEventListener('input', () => update(() => { plan.name = $('match-name').value }))
  $('duration').addEventListener('input', () => {
    const entry = $('duration')
    update(() => { plan.duration_s = Number.isFinite(entry.valueAsNumber) ? entry.valueAsNumber : '' })
  })
  $('field').addEventListener('change', () => update(() => { plan.field = $('field').value }))
  $('balance').addEventListener('change', () => update(() => { plan.referee_balance = $('balance').checked }))
  for (const [id, [key, fallback]] of Object.entries(ruleFields)) $(id).addEventListener('change', () => {
    const selection = typeof fallback === 'number' ? Number($(id).value) : $(id).value
    update(() => {
      plan[key] = selection
      if (key === 'perception' && selection === 'vision' && plan.sensors?.observation_hz !== undefined) {
        const { observation_hz, ...sensors } = plan.sensors
        if (Object.keys(sensors).length) plan.sensors = sensors
        else delete plan.sensors
      }
    })
    if (id === 'perception' && selection === 'vision' && !plan?.sensors?.rgbd_hz)
      $('sensor-settings').open = true
  })
  if (arena) {
    $('launch-mode').addEventListener('change', event => request('mode', { value: event.target.value }))
    $('check-docker').addEventListener('click', () => request('checkDocker'))
    $('refresh-assets').addEventListener('click', () => request('refreshAssets'))
    $('external-export').addEventListener('click', () => request('exportYaml'))
  }
  $('analysis-asset').addEventListener('change', () => update(() => {
    const asset = $('analysis-asset').value
    if (asset) plan.analysis = { ...plan.analysis, asset }
    else delete plan.analysis
  }))
  parameterChoice.addEventListener('change', selectParameter)
  parameterName.addEventListener('input', () => parameterName.setCustomValidity(''))
  parameterForm.addEventListener('submit', event => {
    event.preventDefault()
    if (!plan?.analysis || !parameterForm.reportValidity() || !Number.isFinite(parameterValue.valueAsNumber)) return
    const definitions = analysisParameters()
    const name = definitions ? parameterChoice.value : parameterName.value
    if (Object.hasOwn(plan.analysis.parameters ?? {}, name)) {
      parameterName.setCustomValidity('该参数已存在，可以直接修改上面的数值。')
      return parameterName.reportValidity()
    }
    updateAnalysisField('parameters', name, parameterValue.valueAsNumber)
    if (!definitions) parameterForm.reset()
  })
  for (const [id, type] of Object.entries({ new: 'new', open: 'open', save: 'save', 'save-as': 'saveAs', advanced: 'advanced',
    'add-project': 'addProject', 'browse-analysis': 'browseAnalysis', 'install-local-analysis': 'installLocalAnalysis',
    validate: 'validate', run: 'run', watch: 'watch',
    replay: 'replay', 'open-source': 'openSource' })) {
    $(id).addEventListener('click', () => request(type))
  }
  const stopMatch = () => {
    if (!snapshot?.runActive || pending === 'stop' || snapshot.progress?.state === 'stopping') return
    pending = 'stop'
    render()
    send('stop')
  }
  for (const id of ['stop', 'recovery-stop']) $(id).addEventListener('click', stopMatch)
  for (const id of ['show-output', 'recovery-output']) $(id).addEventListener('click', () => send('showOutput'))
  $('add-image').addEventListener('click', () => openImage())
  $('reload-device').addEventListener('click', () => { if (inspection) inspect(inspection.robotId) })
  $('close-device').addEventListener('click', () => {
    const selected = inspection?.robotId
    inspect()
    bySeat.get(selected)?.inspect.focus()
  })

  window.addEventListener('message', event => {
    const message = event.data
    if (arena && (event.source !== window || event.origin !== location.origin)) return
    if (!message || message.channel !== channel) return
    if (message.type === 'device') {
      if (!inspection || inspection.requestId !== message.requestId || inspection.robotId !== message.robotId) return
      renderDevice($('device-body'), message)
      $('reload-device').disabled = false
      return
    }
    if (message.type !== 'state' || !Object.hasOwn(message, 'plan')) return
    if (message.assetsRefresh) {
      snapshot = { ...snapshot, bodies: message.bodies, analysisAssets: message.analysisAssets, canInstallAssets: message.canInstallAssets }
      render()
      return
    }
    const ack = message.revision ?? 0
    if (message.replace || !plan || ack >= revision) {
      if (message.replace) {
        sensorPlan = analysisShape = parameterFormShape = undefined
      }
      plan = message.plan
      revision = ack
    }
    snapshot = message
    if (!message.interim && (pending === 'stop' ? !message.runActive || message.progress?.state === 'stopping'
      : ack >= (pendingRevision ?? 0) || message.replace || message.error)) pending = ''
    $('loading').hidden = true
    render()
    if (imageRevision !== undefined && ack >= imageRevision) {
      imageRevision = undefined
      $('confirm-image').disabled = false
      if (message.error && $('image-dialog').open) {
        $('image-name').setCustomValidity(message.error)
        $('image-name').reportValidity()
      } else {
        $('image-dialog').close()
        if (imageSeat) bySeat.get(imageSeat)?.select.focus()
      }
    }
  })
  send('ready')
}
